"""Bank history for reporting and reconciliation, one day at a time.

Each fully fetched day is recorded (`BankDay`), so a restart or a later load continues where
it stopped and never fetches a day twice. Old transfers are stored for the record only: they
are marked processed without matching, rules or notifications, so loading a year of history
never drafts invoices or pings anyone; afterwards payments that quote one of our invoice
numbers are reconciled. Days inside the normal polling window are left to the poller.

`history_forever` keeps the history covering the oldest issued invoice automatically.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select

from app.audit import audit
from app.bank.base import BankProvider
from app.bank.paynetics import PayneticsProvider
from app.config import Settings
from app.db.models import BankDay, Invoice, InvoiceStatus
from app.db.session import Database
from app.payments import sync as psync

log = logging.getLogger(__name__)
MAX_DAYS = 366


@dataclass
class HistoryState:
    running: bool = False
    since: date | None = None
    started: datetime | None = None
    finished: datetime | None = None
    days_total: int = 0
    days_done: int = 0
    seen: int = 0
    added: int = 0
    reconciled: int = 0
    error: str | None = None
    automatic: bool = False


def _cutoff(settings: Settings) -> datetime:
    return datetime.now(UTC) - timedelta(hours=settings.poll_lookback_hours)


def history_companies(bank: BankProvider) -> list[str]:
    """Whose history is tracked: each Paynetics company separately; the mock bank as one."""
    return sorted(getattr(bank, "clients", {}) or {}) or [""]


async def missing(
    db: Database, bank: BankProvider, since: date, until: date
) -> dict[date, list[str]]:
    """Day -> the companies whose transfers for that day have not been fetched yet."""
    companies = history_companies(bank)
    async with db.session() as s:
        done = set(
            (
                await s.execute(
                    select(BankDay.day, BankDay.company).where(
                        BankDay.provider == bank.name, BankDay.day >= since, BankDay.day <= until
                    )
                )
            ).all()
        )
    out: dict[date, list[str]] = {}
    d = since
    while d <= until:
        todo = [c for c in companies if (d, c) not in done]
        if todo:
            out[d] = todo
        d += timedelta(days=1)
    return out


async def load_history(
    db: Database,
    bank: BankProvider,
    settings: Settings,
    since: date,
    state: HistoryState,
    automatic: bool = False,
) -> None:
    state.running, state.since, state.error, state.automatic = True, since, None, automatic
    state.started, state.finished = datetime.now(UTC), None
    state.days_done = state.seen = state.added = state.reconciled = 0
    cutoff = _cutoff(settings)
    last_full_day = (cutoff - timedelta(days=1)).date()  # later days may still change
    try:
        todo = await missing(db, bank, since, last_full_day)
        state.days_total = len(todo)
        for day, companies in todo.items():
            async with psync._sync_lock:  # one day at a time: the poller is never held long
                if isinstance(bank, PayneticsProvider):
                    async with db.session() as s:
                        bank.accounts_by_code = await psync._accounts_by_code(s)
                if getattr(bank, "clients", None):  # one connection per company
                    transfers = await bank.transfers_on_day(day, companies)
                else:
                    transfers = await bank.transfers_on_day(day)
                async with db.session() as s:
                    for t in transfers:
                        existed = await psync.find_transfer(s, bank.name, t.external_id)
                        bt = await psync.upsert_transfer(s, bank.name, t)
                        booked = bt.booked_at
                        if booked is not None and booked.tzinfo is None:
                            booked = booked.replace(tzinfo=UTC)
                        if bt.processed_at is None and (booked is None or booked < cutoff):
                            bt.processed_at = datetime.now(UTC)  # recorded, not acted on
                        state.added += existed is None
                    for code in companies:
                        s.add(
                            BankDay(
                                provider=bank.name,
                                company=code,
                                day=day,
                                transfers=sum(1 for t in transfers if (t.owner_code or "") == code)
                                if code
                                else len(transfers),
                            )
                        )
                    await s.commit()
            state.days_done += 1
            state.seen += len(transfers)
        async with db.session() as s:
            from app.payments.reconcile import auto_reconcile, dismiss_ignored

            await dismiss_ignored(s)
            state.reconciled = len(await auto_reconcile(s))
            audit(
                s,
                "system" if automatic else "admin:web",
                "bank.history_loaded",
                None,
                {
                    "since": since.isoformat(),
                    "days": state.days_done,
                    "seen": state.seen,
                    "added": state.added,
                    "reconciled": state.reconciled,
                },
            )
            await s.commit()
    except Exception as e:  # shown on the Finance page
        log.exception("loading bank history failed")
        state.error = f"{type(e).__name__}: {e}"
    finally:
        state.running, state.finished = False, datetime.now(UTC)


async def needed_since(db: Database) -> date | None:
    """A week before the oldest issued invoice (payments can come early), at most a year."""
    async with db.session() as s:
        oldest = await s.scalar(
            select(func.min(Invoice.issue_date)).where(
                Invoice.kind == "invoice",
                Invoice.number.is_not(None),
                Invoice.status.not_in((InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)),
            )
        )
    if oldest is None:
        return None
    return max(oldest - timedelta(days=7), date.today() - timedelta(days=MAX_DAYS))


async def history_forever(
    settings: Settings, db: Database, bank: BankProvider, state: HistoryState
) -> None:
    await asyncio.sleep(60)  # let the app and the first poll settle
    while True:
        try:
            since = await needed_since(db)
            if since and not state.running:
                last = (_cutoff(settings) - timedelta(days=1)).date()
                if await missing(db, bank, since, last):
                    log.info("loading bank history since %s", since)
                    await load_history(db, bank, settings, since, state, automatic=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("automatic history loading failed")
        await asyncio.sleep(settings.history_check_seconds)
