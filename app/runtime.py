"""Everything that runs in the background: the Telegram bot, the bank connection, polling,
history, mailboxes and reminders. Kept in one object so settings changed in the browser
(bot token, bank keys...) take effect at once with `restart()`, without restarting the server.
"""

import asyncio
import logging
from contextlib import suppress
from typing import Any

from app import settings_store
from app.bank.factory import make_bank_provider
from app.bot.setup import BOT_COMMANDS, make_bot, make_dispatcher
from app.config import Settings
from app.db.session import Database
from app.llm.parser import make_parser

log = logging.getLogger(__name__)


class Runtime:
    def __init__(self, app: Any, settings: Settings, db: Database) -> None:  # noqa: ANN401
        self.app, self.settings, self.db = app, settings, db
        self.tasks: list[asyncio.Task] = []
        self.bot = None
        self.bot_username: str | None = None
        self.bot_error: str | None = None
        self._lock = asyncio.Lock()

    async def reload_settings(self) -> None:
        async with self.db.session() as s:
            settings_store.apply(self.settings, await settings_store.load(s))

    async def start(self) -> None:
        from app.payments.history import HistoryState, history_forever
        from app.payments.poller import poll_forever
        from app.reminders import remind_forever

        settings, db, app = self.settings, self.db, self.app
        bank = make_bank_provider(settings, db)
        app.state.bank = bank
        injected = getattr(app.state, "parser_injected", None)  # tests
        app.state.parser = injected or make_parser(settings)
        if getattr(app.state, "history", None) is None:
            app.state.history = HistoryState()
        self.bot, self.bot_username, self.bot_error = None, None, None
        app.state.bot = None
        if settings.telegram_bot_token:
            bot = make_bot(settings.telegram_bot_token.get_secret_value())
            try:
                me = await bot.get_me()
                self.bot_username = me.username
            except Exception as e:  # wrong token: the rest of the app still runs
                self.bot_error = f"Telegram refused the token ({type(e).__name__})"
                log.warning("telegram bot not started: %s", e)
                await bot.session.close()
            else:
                dp = make_dispatcher(settings, db, bank, parser=app.state.parser)
                with suppress(Exception):  # the command menu is cosmetic
                    await bot.set_my_commands(BOT_COMMANDS)
                self.tasks.append(asyncio.create_task(dp.start_polling(bot, handle_signals=False)))
                self.bot = app.state.bot = bot
                log.info("telegram bot @%s polling", self.bot_username)
        if settings.poll_enabled:
            self.tasks.append(asyncio.create_task(poll_forever(settings, db, bank, self.bot)))
            if settings.history_auto:
                self.tasks.append(
                    asyncio.create_task(history_forever(settings, db, bank, app.state.history))
                )
        if settings.imap_enabled and settings.imap_mailboxes():
            from app.inbox.service import inbox_forever

            self.tasks.append(asyncio.create_task(inbox_forever(settings, db, self.bot)))
        if settings.reminders_enabled:
            from app.invoices.recurring import recurring_forever

            self.tasks.append(asyncio.create_task(recurring_forever(settings, db, self.bot)))
        if settings.backups_enabled:
            from app.backups import backup_forever

            self.tasks.append(asyncio.create_task(backup_forever(settings)))
        if settings.reminders_enabled:
            self.tasks.append(asyncio.create_task(remind_forever(settings, db, self.bot)))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        self.tasks = []
        bank = getattr(self.app.state, "bank", None)
        if bank is not None and hasattr(bank, "aclose"):
            with suppress(Exception):
                await bank.aclose()
        if self.bot is not None:
            with suppress(Exception):
                await self.bot.session.close()
        self.bot = None

    async def restart(self) -> None:
        """Re-read saved settings and restart the bot and background work."""
        async with self._lock:
            await self.stop()
            await self.reload_settings()
            await self.start()
