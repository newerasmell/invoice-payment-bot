"""Settings managed in the browser (Admin → Settings), layered over the server environment.

A value saved here wins over the environment variable of the same setting; the environment
stays as a fallback (and for SESSION_SECRET / SECRETS_KEY / DATABASE_URL, which must live
outside the database). Secret values are encrypted and never sent back to the browser.
Per-company settings use keys like ``paynetics.TPL.access_token`` and ``imap.TPL.host``.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import secrets as sec
from app.audit import audit
from app.config import BankProviderName, Settings
from app.db.models import AppSetting


@dataclass(frozen=True)
class Spec:
    key: str
    label: str
    kind: str = "text"  # text | secret | bool | decimal | choice
    help: str = ""
    restart: bool = False  # the bot / bank connection is restarted when it changes
    choices: tuple[str, ...] = ()


GLOBAL: tuple[Spec, ...] = (
    Spec(
        "telegram_bot_token",
        "Telegram bot token",
        "secret",
        "From @BotFather → /newbot (or /token for an existing bot).",
        restart=True,
    ),
    Spec(
        "anthropic_api_key",
        "Claude API key",
        "secret",
        "Reads invoices and messages. From console.anthropic.com → API keys.",
        restart=True,
    ),
    Spec(
        "bank_provider",
        "Bank connection",
        "choice",
        "paynetics: the real, read-only bank API. mock: a simulated bank for trying things out.",
        restart=True,
        choices=("paynetics", "mock"),
    ),
    Spec(
        "dry_run",
        "Dry run",
        "bool",
        "While on, nothing is sent to real clients: emails go to the test address only.",
    ),
    Spec("dry_run_email", "Test address for dry run"),
    Spec("max_invoice_amount", "Second approver above (invoices)", "decimal"),
    Spec("max_payment_instruction_amount", "Second approver above (payments)", "decimal"),
    Spec(
        "public_base_url",
        "Public address of this app",
        "Used in client links, e.g. https://app.example.com",
    ),
    Spec("timezone", "Time zone", help="e.g. Europe/Sofia"),
    Spec("weekly_digest_enabled", "Weekly summary to approvers", "bool"),
)
_SETTINGS_FIELD = {s.key: s.key for s in GLOBAL}

PAYNETICS = (("access_token", "Access token", "secret"), ("secret_key", "Secret key", "secret"))
SMTP = (
    ("host", "SMTP server", "text"),
    ("port", "Port", "text"),
    ("security", "Security", "text"),
    ("user", "Login", "text"),
    ("password", "Password / app password", "secret"),
    ("from", "From address", "text"),
    ("bcc", "Copy to (BCC)", "text"),
)
EMAIL_TEXT = (("subject", "Subject"), ("body", "Message"))

IMAP = (
    ("host", "IMAP server", "text"),
    ("user", "Mailbox (login)", "text"),
    ("password", "Password / app password", "secret"),
    ("port", "Port", "text"),
    ("folder", "Folder", "text"),
)


def env_code(code: str) -> str:
    return code.upper().replace("-", "_")


async def load(session: AsyncSession) -> dict[str, str]:
    """All saved values, decrypted (server-side use only)."""
    out = {}
    for row in (await session.scalars(select(AppSetting))).all():
        try:
            out[row.key] = sec.decrypt(row.value) if row.secret else row.value
        except sec.SecretError:
            continue  # unreadable with the current key: treated as not set
    return out


def apply(settings: Settings, values: dict[str, str]) -> None:
    """Overlay saved values onto the live Settings object."""
    for spec in GLOBAL:
        if spec.key not in values:
            continue
        raw = values[spec.key]
        if spec.kind == "secret":
            setattr(settings, spec.key, SecretStr(raw) if raw else None)
        elif spec.kind == "bool":
            setattr(settings, spec.key, raw == "1")
        elif spec.kind == "decimal":
            try:
                setattr(settings, spec.key, Decimal(raw))
            except InvalidOperation:
                continue
        elif spec.key == "bank_provider":
            setattr(settings, spec.key, BankProviderName(raw))
        else:
            setattr(settings, spec.key, raw or None if spec.key == "public_base_url" else raw)
    settings.set_ui_values({k: v for k, v in values.items() if "." in k})


async def save(
    session: AsyncSession, key: str, value: str | None, *, secret: bool, actor: str
) -> None:
    """Store (or clear, with None/"") one value; the caller commits and re-applies."""
    row = await session.get(AppSetting, key)
    if value in (None, ""):
        if row is not None:
            await session.delete(row)
            audit(session, actor, "setting.cleared", key)
        return
    stored = sec.encrypt(value) if secret else value
    if row is None:
        session.add(AppSetting(key=key, value=stored, secret=secret, updated_by=actor))
    else:
        row.value, row.secret, row.updated_by = stored, secret, actor
        row.updated_at = datetime.now(UTC)
    audit(session, actor, "setting.changed", key, {} if secret else {"value": value})


async def clear_prefix(session: AsyncSession, prefix: str, actor: str) -> None:
    await session.execute(delete(AppSetting).where(AppSetting.key.like(prefix + "%")))
    audit(session, actor, "setting.cleared", prefix + "*")


def describe(settings: Settings, values: dict[str, str]) -> list[dict[str, Any]]:
    """What the settings page shows: current value (masked for secrets) and where it comes
    from (saved here, server environment, default)."""
    out = []
    for spec in GLOBAL:
        current = getattr(settings, _SETTINGS_FIELD[spec.key])
        if isinstance(current, SecretStr):
            current = current.get_secret_value()
        if hasattr(current, "value"):
            current = current.value
        source = "saved here" if spec.key in values else ("server" if current else "not set")
        shown = sec.mask(str(current)) if spec.kind == "secret" else current
        out.append({"spec": spec, "value": shown, "is_set": bool(current), "source": source})
    return out
