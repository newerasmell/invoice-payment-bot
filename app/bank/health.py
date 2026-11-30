"""Is the bank connection working? Per company, in memory.

The poller records every attempt. After `FAIL_THRESHOLD` failures in a row a company is
"down" and approvers get one Telegram alarm; when it works again they get one "back" message.
Admin Home and Settings read the same state.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select

log = logging.getLogger(__name__)

FAIL_THRESHOLD = 3


@dataclass
class Health:
    ok: bool = True
    failures: int = 0
    error: str | None = None
    last_ok: datetime | None = None
    last_error_at: datetime | None = None
    alarmed: bool = False  # an alarm went out and no "back" message yet


@dataclass
class BankHealth:
    companies: dict[str, Health] = field(default_factory=dict)

    def _get(self, code: str) -> Health:
        return self.companies.setdefault(code, Health())

    def record_ok(self, code: str) -> str | None:
        """Returns "recovered" when an alarmed company works again."""
        h = self._get(code)
        h.ok, h.failures, h.error, h.last_ok = True, 0, None, datetime.now(UTC)
        if h.alarmed:
            h.alarmed = False
            return "recovered"
        return None

    def record_error(self, code: str, error: str) -> str | None:
        """Returns "down" the first time a company reaches the failure threshold."""
        h = self._get(code)
        h.ok, h.failures, h.error = False, h.failures + 1, error[:300]
        h.last_error_at = datetime.now(UTC)
        if h.failures >= FAIL_THRESHOLD and not h.alarmed:
            h.alarmed = True
            return "down"
        return None

    @property
    def down(self) -> dict[str, Health]:
        return {c: h for c, h in self.companies.items() if h.alarmed}


STATE = BankHealth()


def alarm_text(code: str, change: str, h: Health) -> str:
    who = "the bank" if code == "*" else code
    if change == "down":
        return (
            f"⚠️ Bank connection for {who} is failing ({h.failures} attempts in a row).\n"
            f"Error: {h.error}\n\n"
            "Payments are not being detected for this company until it works again. Check the "
            "keys in Admin → Settings → Bank and the IP allow-list at the bank."
        )
    return f"✅ Bank connection for {who} works again. Payments are being detected."


async def notify(bot, db, changes: list[tuple[str, str]]) -> int:  # noqa: ANN001
    """Send alarm / recovery messages to all approvers. Returns how many were sent."""
    if not changes or bot is None:
        return 0
    from app.db.models import AllowedUser, UserRole

    async with db.session() as s:
        users = (
            await s.scalars(select(AllowedUser).where(AllowedUser.role == UserRole.APPROVER))
        ).all()
    sent = 0
    for code, change in changes:
        text = alarm_text(code, change, STATE.companies[code])
        for u in users:
            if code != "*" and u.companies and code.upper() not in {c.upper() for c in u.companies}:
                continue
            try:
                await bot.send_message(u.telegram_id, text)
                sent += 1
            except Exception:  # noqa: BLE001 - a user who never started the bot
                log.warning("bank alarm to %s failed", u.telegram_id, exc_info=True)
    return sent
