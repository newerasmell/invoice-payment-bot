"""Database backups: a consistent copy of the SQLite file (online backup API), gzipped, kept
next to the database on the persistent disk. One a day automatically, more on demand; owners
download them from Admin → Backups."""

import asyncio
import gzip
import logging
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.engine import make_url

from app.config import Settings

log = logging.getLogger(__name__)
PREFIX = "ledgerhand-"
SUFFIX = ".db.gz"


class BackupError(Exception):
    pass


@dataclass
class Backup:
    path: Path
    size: int
    created: datetime

    @property
    def name(self) -> str:
        return self.path.name


def database_path(settings: Settings) -> Path | None:
    url = make_url(settings.database_url)
    if not url.drivername.startswith("sqlite") or not url.database or url.database == ":memory:":
        return None
    return Path(url.database)


def backup_dir(settings: Settings) -> Path | None:
    if settings.backup_dir:
        return Path(settings.backup_dir)
    db = database_path(settings)
    return db.parent / "backups" if db else None


def _copy(src: Path, dest: Path) -> None:
    tmp = dest.with_suffix(".tmp")
    raw = dest.with_suffix(".raw")
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    target = sqlite3.connect(raw)
    try:
        source.backup(target)  # consistent even while the app writes
    finally:
        target.close()
        source.close()
    with raw.open("rb") as fin, gzip.open(tmp, "wb", compresslevel=6) as fout:
        shutil.copyfileobj(fin, fout)
    raw.unlink()
    tmp.replace(dest)


def make_backup_sync(settings: Settings, now: datetime | None = None) -> Backup:
    src, folder = database_path(settings), backup_dir(settings)
    if src is None or folder is None:
        raise BackupError("Backups work only with a SQLite database file.")
    if not src.exists():
        raise BackupError("The database file was not found.")
    folder.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(UTC)
    dest = folder / f"{PREFIX}{now:%Y%m%d-%H%M%S}{SUFFIX}"
    _copy(src, dest)
    prune(settings)
    st = dest.stat()
    return Backup(dest, st.st_size, now)


async def make_backup(settings: Settings) -> Backup:
    return await asyncio.to_thread(make_backup_sync, settings)


def list_backups(settings: Settings) -> list[Backup]:
    folder = backup_dir(settings)
    if folder is None or not folder.is_dir():
        return []
    out = []
    for p in folder.glob(f"{PREFIX}*{SUFFIX}"):
        try:
            created = datetime.strptime(
                p.name[len(PREFIX) : -len(SUFFIX)], "%Y%m%d-%H%M%S"
            ).replace(tzinfo=UTC)
        except ValueError:
            continue
        out.append(Backup(p, p.stat().st_size, created))
    return sorted(out, key=lambda b: b.created, reverse=True)


def prune(settings: Settings) -> int:
    old = list_backups(settings)[max(1, settings.backup_keep) :]
    for b in old:
        b.path.unlink(missing_ok=True)
    return len(old)


def find(settings: Settings, name: str) -> Backup | None:
    """Only names this module created; never a path from the request."""
    return next((b for b in list_backups(settings) if b.name == name), None)


async def backup_forever(settings: Settings) -> None:
    await asyncio.sleep(60)
    while True:
        try:
            latest = next(iter(list_backups(settings)), None)
            if latest is None or datetime.now(UTC) - latest.created > timedelta(hours=24):
                b = await make_backup(settings)
                log.info("backup written: %s (%d bytes)", b.name, b.size)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("backup failed")
        await asyncio.sleep(3600)
