"""Create and watch customer instances. Each customer gets their own Render web service (own
disk, database, secrets) at <slug>.<base domain>; we hand them a one-time setup code to
create their owner account. Customer data never passes through this console."""

import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import secrets as sec
from app import settings_store as store
from app.audit import audit
from app.console.render_api import RenderClient, RenderError
from app.db.models import Tenant, TenantStatus

SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,28}[a-z0-9])?$")
RESERVED = {"app", "www", "api", "admin", "console", "mail", "status", "docs", "help"}
BUILD = "pip install --upgrade pip && pip install ."
START = "uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'"

# Console configuration, stored in app_settings (the API key encrypted).
CONFIG = (
    ("api_key", "Render API key", "secret", "Render dashboard → Account settings → API keys."),
    ("owner_id", "Workspace id", "text", "Filled in automatically when the key has one workspace."),
    ("repo", "Repository", "text", "The app's GitHub repository Render deploys."),
    ("branch", "Branch", "text", ""),
    ("region", "Region", "text", "frankfurt, oregon, ohio, singapore or virginia"),
    ("plan", "Instance type", "text", "starter or above (a disk needs a paid plan)"),
    ("base_domain", "Customer domain", "text", "Customers get <name>.<this domain>."),
)
DEFAULTS = {
    "repo": "https://github.com/newerasmell/invoice-payment-bot",
    "branch": "main",
    "region": "frankfurt",
    "plan": "starter",
    "base_domain": "ledgerhand.si",
}


class ProvisionError(Exception):
    pass


@dataclass
class ConsoleConfig:
    api_key: str | None
    owner_id: str | None
    repo: str
    branch: str
    region: str
    plan: str
    base_domain: str | None

    @property
    def ready(self) -> bool:
        return bool(self.api_key)


async def load_config(session: AsyncSession) -> ConsoleConfig:
    values = await store.load(session)
    get = lambda k: values.get(f"console.{k}") or DEFAULTS.get(k)  # noqa: E731
    return ConsoleConfig(
        api_key=values.get("console.api_key"),
        owner_id=get("owner_id"),
        repo=get("repo"),
        branch=get("branch"),
        region=get("region"),
        plan=get("plan"),
        base_domain=get("base_domain"),
    )


def check_slug(slug: str) -> str | None:
    if not SLUG.match(slug):
        return "2–30 lowercase letters, digits or hyphens (no hyphen at the ends)"
    if slug in RESERVED:
        return "This name is reserved"
    return None


def tenant_env(cfg: ConsoleConfig, slug: str, setup_code: str) -> dict[str, str]:
    env = {
        "PYTHON_VERSION": "3.12.7",
        "DATABASE_URL": "sqlite+aiosqlite:////var/data/app.db",
        "UPLOADS_DIR": "/var/data/uploads",
        "COMPANIES_FILE": "/var/data/companies.yaml",
        "HTTPS_ONLY_COOKIES": "true",
        "SETUP_TOKEN": setup_code,
        "DRY_RUN": "true",
        "BANK_PROVIDER": "mock",
        "CONSOLE_ENABLED": "false",
    }
    if cfg.base_domain:
        env["PUBLIC_BASE_URL"] = f"https://{slug}.{cfg.base_domain}"
    return env


async def _client(cfg: ConsoleConfig, transport: httpx.AsyncBaseTransport | None) -> RenderClient:
    if not cfg.api_key:
        raise ProvisionError("Add the Render API key first (Console → Settings).")
    return RenderClient(cfg.api_key, transport=transport)


async def create_tenant(
    session: AsyncSession,
    *,
    name: str,
    slug: str,
    contact_email: str | None,
    plan: str | None,
    actor: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[Tenant, str]:
    """Create the Render service (+ domain) and the Tenant row. Returns it and the setup code.
    The caller commits."""
    problem = check_slug(slug)
    if problem:
        raise ProvisionError(problem)
    if await session.scalar(select(Tenant).where(Tenant.slug == slug)):
        raise ProvisionError(f"“{slug}” is already used by another customer")
    cfg = await load_config(session)
    setup_code = secrets.token_urlsafe(18)
    async with await _client(cfg, transport) as api:
        owner_id = cfg.owner_id
        if not owner_id:
            owners = await api.owners()
            if len(owners) != 1:
                raise ProvisionError(
                    "Your Render key sees several workspaces: set the workspace id in Settings."
                )
            owner_id = owners[0]["id"]
            await store.save(session, "console.owner_id", owner_id, secret=False, actor=actor)
        try:
            service = await api.create_web_service(
                owner_id=owner_id,
                name=f"ledgerhand-{slug}",
                repo=cfg.repo,
                branch=cfg.branch,
                region=cfg.region,
                plan=cfg.plan,
                env=tenant_env(cfg, slug, setup_code),
                generated=["SESSION_SECRET", "SECRETS_KEY"],
                build_command=BUILD,
                start_command=START,
            )
        except RenderError as e:
            raise ProvisionError(str(e)) from e
        details = service.get("serviceDetails") or {}
        tenant = Tenant(
            name=name,
            slug=slug,
            contact_email=contact_email,
            plan=plan,
            status=TenantStatus.DEPLOYING,
            render_service_id=service.get("id"),
            service_url=details.get("url"),
            dashboard_url=service.get("dashboardUrl"),
            setup_code=sec.encrypt(setup_code),
            created_by=actor,
        )
        if cfg.base_domain and tenant.render_service_id:
            domain = f"{slug}.{cfg.base_domain}"
            try:
                rows = await api.add_custom_domain(tenant.render_service_id, domain)
                tenant.domain = domain
                tenant.domain_verified = any(
                    r.get("verificationStatus") == "verified" for r in rows
                )
            except RenderError as e:
                tenant.last_error = f"Custom domain not added: {e}"
    session.add(tenant)
    await session.flush()
    audit(
        session,
        actor,
        "tenant.created",
        f"tenant:{tenant.id}",
        {"slug": slug, "service": tenant.render_service_id, "domain": tenant.domain},
    )
    return tenant, setup_code


def setup_code(tenant: Tenant) -> str | None:
    if not tenant.setup_code:
        return None
    try:
        return sec.decrypt(tenant.setup_code)
    except sec.SecretError:
        return None


def cname_target(tenant: Tenant) -> str | None:
    if not tenant.service_url:
        return None
    return re.sub(r"^https?://", "", tenant.service_url).rstrip("/")


async def refresh(
    session: AsyncSession,
    tenant: Tenant,
    transport: httpx.AsyncBaseTransport | None = None,
    health_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Ask Render for the service state and the instance for /health. The caller commits."""
    cfg = await load_config(session)
    info: dict[str, Any] = {}
    tenant.last_checked_at = datetime.now(UTC)
    if tenant.render_service_id and cfg.api_key:
        async with await _client(cfg, transport) as api:
            try:
                svc = await api.service(tenant.render_service_id)
            except RenderError as e:
                tenant.last_error = str(e)
                return {"error": str(e)}
        info["suspended"] = svc.get("suspended") == "suspended"
        url = (svc.get("serviceDetails") or {}).get("url")
        if url:
            tenant.service_url = url
    healthy = False
    for base in filter(
        None, (f"https://{tenant.domain}" if tenant.domain else None, tenant.service_url)
    ):
        try:
            async with httpx.AsyncClient(timeout=10, transport=health_transport) as h:
                r = await h.get(base.rstrip("/") + "/health")
            if r.status_code == 200 and r.json().get("ok"):
                healthy = True
                info["health_url"] = base
                if tenant.domain and base.endswith(tenant.domain):
                    tenant.domain_verified = True
                break
        except (httpx.HTTPError, ValueError):
            continue
    info["healthy"] = healthy
    if info.get("suspended"):
        tenant.status = TenantStatus.SUSPENDED
    elif healthy:
        tenant.status, tenant.last_error = TenantStatus.ACTIVE, None
    return info


async def set_suspended(
    session: AsyncSession,
    tenant: Tenant,
    suspended: bool,
    actor: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    cfg = await load_config(session)
    if not tenant.render_service_id:
        raise ProvisionError("This customer has no Render service")
    async with await _client(cfg, transport) as api:
        try:
            await (api.suspend if suspended else api.resume)(tenant.render_service_id)
        except RenderError as e:
            raise ProvisionError(str(e)) from e
    tenant.status = TenantStatus.SUSPENDED if suspended else TenantStatus.DEPLOYING
    audit(
        session, actor, "tenant.suspended" if suspended else "tenant.resumed", f"tenant:{tenant.id}"
    )
