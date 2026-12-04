import os
import re
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from dotenv import dotenv_values
from pydantic import AliasChoices, Field, PrivateAttr, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_PAYNETICS_KEY = re.compile(r"^PAYNETICS_([A-Z0-9_]+)_ACCESS_TOKEN$")
_IMAP_HOST = re.compile(r"^IMAP_([A-Z0-9_]+)_HOST$")
_SMTP_HOST = re.compile(r"^SMTP_([A-Z0-9_]+)_HOST$")

# Mail providers whose sending server follows from the IMAP server (same login).
KNOWN_SMTP: dict[str, tuple[str, int]] = {
    "imap.gmail.com": ("smtp.gmail.com", 465),
    "imap.hostinger.com": ("smtp.hostinger.com", 465),
    "outlook.office365.com": ("smtp.office365.com", 587),
    "imap-mail.outlook.com": ("smtp-mail.outlook.com", 587),
    "imap.zoho.eu": ("smtp.zoho.eu", 465),
    "imap.zoho.com": ("smtp.zoho.com", 465),
    "imap.mail.yahoo.com": ("smtp.mail.yahoo.com", 465),
    "imap.mail.me.com": ("smtp.mail.me.com", 587),
}


@dataclass(frozen=True)
class SmtpAccount:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    security: str = "ssl"  # ssl (465) | starttls (587) | none
    sender: str | None = None  # From address; default: the login
    bcc: str | None = None  # a copy of every invoice email, e.g. the company's own address
    source: str = "here"  # here | server | mailbox | global

    @property
    def from_address(self) -> str:
        return self.sender or self.user


def security_for(port: int, raw: str | None = None) -> str:
    raw = (raw or "").strip().lower()
    if raw in ("ssl", "starttls", "none"):
        return raw
    return "ssl" if port == 465 else "starttls"


@dataclass(frozen=True)
class ImapMailbox:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    folder: str = "INBOX"

    @property
    def key(self) -> str:
        return f"{self.user}@{self.host}/{self.folder}"


class BankProviderName(StrEnum):
    MOCK = "mock"
    PAYNETICS = "paynetics"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram
    telegram_bot_token: SecretStr | None = None
    # Telegram user ids seeded into AllowedUser on startup as approvers, e.g. "123,456".
    bootstrap_approver_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

    # Storage
    database_url: str = "sqlite+aiosqlite:///./data/app.db"
    companies_file: Path = Path("config/companies.yaml")
    # Daily database backups (kept next to the database, i.e. on the persistent disk).
    backups_enabled: bool = True
    backup_dir: Path | None = None  # default: "backups" next to the database file
    backup_keep: int = 14
    # Our control console (create customer instances on Render). Customer instances are
    # created with CONSOLE_ENABLED=false.
    console_enabled: bool = True

    # Bank
    bank_provider: BankProviderName = BankProviderName.MOCK
    paynetics_base_url: str = "https://api.paynetics.online/v1"
    # Credentials are per company (each has its own Paynetics account), read from
    # PAYNETICS_<CODE>_ACCESS_TOKEN / PAYNETICS_<CODE>_SECRET_KEY; see paynetics_credentials().
    poll_interval_seconds: int = 120
    poll_lookback_hours: int = 48
    poll_enabled: bool = True

    # Web admin panel (/admin). Disabled while ADMIN_PASSWORD is empty.
    admin_password: SecretStr | None = None
    # Signs the admin session cookie. If empty, a random one is generated per process.
    session_secret: SecretStr | None = None
    uploads_dir: Path = Path("data/uploads")
    # Set true when served over HTTPS (production) so the session cookie is Secure.
    https_only_cookies: bool = False

    # Public URL of this app, used in invoice links. Render sets RENDER_EXTERNAL_URL itself.
    public_base_url: str | None = Field(
        default=None, validation_alias=AliasChoices("PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL")
    )

    # Claude API (free-text invoice parsing only; it never triggers actions)
    anthropic_api_key: SecretStr | None = None
    claude_model: str = "claude-sonnet-5-5"

    # Outgoing email (SMTP). Without SMTP_HOST, email deliveries are recorded as skipped.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = True
    smtp_from: str | None = None  # fallback sender when a company has no email_from

    # Safety
    dry_run: bool = True
    dry_run_email: str | None = None
    max_invoice_amount: Decimal = Decimal("50000.00")
    max_payment_instruction_amount: Decimal = Decimal("50000.00")

    # Reminders (M6): overdue invoices and approved payments the bank hasn't shown yet.
    reminders_enabled: bool = True
    reminder_check_seconds: int = 3600
    reminder_repeat_hours: int = 24
    instruction_timeout_hours: int = 48
    # Bank history: fetched automatically back to the oldest issued invoice (≤ 1 year).
    history_auto: bool = True
    history_check_seconds: int = 6 * 3600

    # Supplier invoices by email (Flow D): per-company IMAP_<CODE>_* variables.
    imap_enabled: bool = True
    imap_poll_seconds: int = 300
    imap_lookback_days: int = 3  # first run of a mailbox: only this many days back

    # Weekly summary to approvers (Monday 08:00 local time by default).
    weekly_digest_enabled: bool = True
    digest_weekday: int = 0  # 0 = Monday
    digest_hour: int = 8
    timezone: str = "Europe/Sofia"

    default_currency: str = "EUR"

    @field_validator("bootstrap_approver_ids", mode="before")
    @classmethod
    def _split_ids(cls, v: object) -> object:
        if isinstance(v, str):
            return [int(x) for x in v.replace(" ", "").split(",") if x]
        if isinstance(v, int):
            return [v]
        return v

    def paynetics_credentials(self) -> dict[str, tuple[str, str]]:
        """{COMPANY_CODE: (access_token, secret_key)} from the environment and .env.

        Codes are upper-case; a "-" in a company code is written as "_" in the variable name.
        """
        env = self._env()
        for key, value in self._ui.items():  # paynetics.<CODE>.access_token / .secret_key
            if key.startswith("paynetics."):
                _, code, field_name = key.split(".", 2)
                env[f"PAYNETICS_{code}_{field_name.upper()}"] = value
        creds: dict[str, tuple[str, str]] = {}
        for key, token in env.items():
            m = _PAYNETICS_KEY.match(key)
            if not m or not token:
                continue
            secret = env.get(f"PAYNETICS_{m[1]}_SECRET_KEY")
            if secret:
                creds[m[1]] = (token.strip(), secret.strip())
        return creds

    _ui: dict[str, str] = PrivateAttr(default_factory=dict)

    def set_ui_values(self, values: dict[str, str]) -> None:
        """Per-company values saved in Admin → Settings (they win over the environment)."""
        self._ui = dict(values)

    def imap_mailboxes(self) -> dict[str, "ImapMailbox"]:
        """{COMPANY_CODE: mailbox} from IMAP_<CODE>_HOST / _USER / _PASSWORD (+ optional _PORT,
        _FOLDER). The mailbox belongs to that company: invoices in it are invoices it pays."""
        env = self._env()
        for key, value in self._ui.items():  # imap.<CODE>.<field> -> IMAP_<CODE>_<FIELD>
            if key.startswith("imap."):
                _, code, field_name = key.split(".", 2)
                env[f"IMAP_{code}_{field_name.upper()}"] = value
        out: dict[str, ImapMailbox] = {}
        for key, host in env.items():
            m = _IMAP_HOST.match(key)
            if not m or not host:
                continue
            code = m[1]
            user, password = env.get(f"IMAP_{code}_USER"), env.get(f"IMAP_{code}_PASSWORD")
            if not user or not password:
                continue
            port = env.get(f"IMAP_{code}_PORT", "993")
            out[code] = ImapMailbox(
                host=host.strip(),
                port=int(port) if port.strip().isdigit() else 993,
                user=user.strip(),
                password=password,
                folder=(env.get(f"IMAP_{code}_FOLDER") or "INBOX").strip(),
            )
        return out

    def ui_value(self, key: str) -> str | None:
        """A value saved in the browser under a dotted key (e.g. email.TPL.subject)."""
        return self._ui.get(key) or None

    def smtp_accounts(self) -> dict[str, SmtpAccount]:
        """{COMPANY_CODE: account} for sending invoices. From the browser (smtp.<CODE>.*), the
        environment (SMTP_<CODE>_HOST / _PORT / _USER / _PASSWORD / _FROM / _SECURITY / _BCC),
        or, for well-known providers, the company's IMAP mailbox login."""
        env = self._env()
        here: set[str] = set()
        for key, value in self._ui.items():  # smtp.<CODE>.<field> -> SMTP_<CODE>_<FIELD>
            if key.startswith("smtp."):
                _, code, field_name = key.split(".", 2)
                env[f"SMTP_{code}_{field_name.upper()}"] = value
                here.add(code)
        out: dict[str, SmtpAccount] = {}
        for key, host in env.items():
            m = _SMTP_HOST.match(key)
            if not m or not host:
                continue
            code = m[1]
            user, password = env.get(f"SMTP_{code}_USER"), env.get(f"SMTP_{code}_PASSWORD")
            if not user or not password:
                continue
            raw_port = (env.get(f"SMTP_{code}_PORT") or "").strip()
            port = int(raw_port) if raw_port.isdigit() else 465
            out[code] = SmtpAccount(
                host=host.strip(),
                port=port,
                user=user.strip(),
                password=password,
                security=security_for(port, env.get(f"SMTP_{code}_SECURITY")),
                sender=(env.get(f"SMTP_{code}_FROM") or "").strip() or None,
                bcc=(env.get(f"SMTP_{code}_BCC") or "").strip() or None,
                source="here" if code in here else "server",
            )
        for code, box in self.imap_mailboxes().items():
            if code in out or box.host.lower() not in KNOWN_SMTP:
                continue
            host, port = KNOWN_SMTP[box.host.lower()]
            out[code] = SmtpAccount(
                host, port, box.user, box.password, security_for(port), source="mailbox"
            )
        return out

    def smtp_for(self, code: str) -> SmtpAccount | None:
        """The company's sending account, else the server-wide SMTP_HOST one."""
        account = self.smtp_accounts().get(code)
        if account is not None:
            return account
        if self.smtp_host and self.smtp_username and self.smtp_password:
            return SmtpAccount(
                self.smtp_host,
                self.smtp_port,
                self.smtp_username,
                self.smtp_password.get_secret_value(),
                "ssl" if self.smtp_port == 465 else ("starttls" if self.smtp_starttls else "none"),
                sender=self.smtp_from,
                source="global",
            )
        return None

    def _env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        env_file = self.model_config.get("env_file")
        if env_file and Path(str(env_file)).is_file():
            env.update({k: v for k, v in dotenv_values(str(env_file)).items() if v})
        env.update(os.environ)
        return env

    @property
    def dev_commands_enabled(self) -> bool:
        return self.bank_provider == BankProviderName.MOCK


@lru_cache
def get_settings() -> Settings:
    return Settings()
