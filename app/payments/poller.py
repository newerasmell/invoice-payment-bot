import asyncio
import logging
from datetime import UTC, datetime, timedelta

from aiogram import Bot

from app.bank import health
from app.bank.base import BankAuthError, BankProvider
from app.config import Settings
from app.db.session import Database
from app.payments import sync as psync

log = logging.getLogger(__name__)


async def poll_forever(
    settings: Settings, db: Database, bank: BankProvider, bot: Bot | None
) -> None:
    from app.bot.payments_flow import notify  # avoid an import cycle at module load

    await asyncio.sleep(10)  # let the app finish starting
    while True:
        try:
            since = datetime.now(UTC) - timedelta(hours=settings.poll_lookback_hours)
            events = await psync.sync(db, bank, since, settings)
            if events:
                log.info("poll: %d payment event(s)", len(events))
            await notify(bot, db, events)
            if not getattr(bank, "clients", None):  # mock / single connection
                change = health.STATE.record_ok("*")
                if change:
                    await health.notify(bot, db, [("*", change)])
        except asyncio.CancelledError:
            raise
        except BankAuthError as e:
            log.error("poll: %s", e)
            if not getattr(bank, "clients", None):
                change = health.STATE.record_error("*", str(e))
                if change:
                    await health.notify(bot, db, [("*", change)])
        except Exception as e:
            log.exception("poll failed")
            if not getattr(bank, "clients", None):
                change = health.STATE.record_error("*", f"{type(e).__name__}: {e}")
                if change:
                    await health.notify(bot, db, [("*", change)])
        changes = getattr(bank, "health_changes", None)
        if changes:
            try:
                await health.notify(bot, db, changes)
            except Exception:
                log.exception("bank alarm failed")
            bank.health_changes = []
        await asyncio.sleep(settings.poll_interval_seconds)
