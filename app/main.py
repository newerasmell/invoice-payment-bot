import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import public as public_routes
from app import webhooks
from app.admin import client_pages as _client_pages  # noqa: F401 - client page, merge, statement
from app.admin import console_pages as _console_pages  # noqa: F401 - our console
from app.admin import email_pages as _email_pages  # noqa: F401 - email setup
from app.admin import home as _home  # noqa: F401 - registers Home and search
from app.admin import people as _people  # noqa: F401 - registers sign-in and user routes
from app.admin import routes as admin
from app.admin import settings_page as _settings_page  # noqa: F401 - registers Settings
from app.admin import work_pages as _work_pages  # noqa: F401 - invoices, recurring, export...
from app.admin.auth import CsrfFailed, LoginRequired, OwnerRequired
from app.companies import load_companies_file, seed_approvers, seed_companies
from app.config import Settings, get_settings
from app.db.migrate import upgrade_to_head
from app.db.session import Database
from app.invoices.pdf import pdf_engine_status

log = logging.getLogger("app")


async def bootstrap(settings: Settings) -> Database:
    db = Database(settings.database_url)
    await upgrade_to_head(settings.database_url)
    async with db.session() as s:
        created = await seed_companies(s, load_companies_file(settings.companies_file))
        if created:
            log.info("seeded companies: %s", ", ".join(created))
        await seed_approvers(s, settings.bootstrap_approver_ids)
    return db


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        from app.runtime import Runtime

        db = await bootstrap(settings)
        app.state.db = db
        async with db.session() as s:
            from app.payments.accounts import ensure_initialized

            await ensure_initialized(s)
        runtime = app.state.runtime = Runtime(app, settings, db)
        await runtime.reload_settings()
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()
            await db.dispose()

    app = FastAPI(title="Invoice & Payment Bot", lifespan=lifespan)
    app.state.settings = settings

    if settings.session_secret:
        session_secret = settings.session_secret.get_secret_value()
    else:
        session_secret = secrets.token_urlsafe(32)
        log.warning("SESSION_SECRET not set; admin sessions will not survive a restart")
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie="admin_session",
        max_age=12 * 3600,
        same_site="lax",
        https_only=settings.https_only_cookies,
    )
    app.mount("/admin/static", StaticFiles(directory=admin.STATIC_DIR), name="admin-static")
    app.include_router(admin.public)
    app.include_router(admin.router)
    app.include_router(public_routes.router)
    app.include_router(webhooks.router)

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired) -> RedirectResponse:
        return RedirectResponse("/admin/login", status_code=303)

    @app.exception_handler(OwnerRequired)
    async def _owner_required(request: Request, exc: OwnerRequired) -> PlainTextResponse:
        return PlainTextResponse("Only owners can open this page.", status_code=403)

    @app.exception_handler(CsrfFailed)
    async def _csrf_failed(request: Request, exc: CsrfFailed) -> PlainTextResponse:
        return PlainTextResponse("Form expired, go back and reload the page.", status_code=400)

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/admin", status_code=307)

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(admin.STATIC_DIR / "brand" / "favicon-32.png", media_type="image/png")

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "ok": True,
            "dry_run": settings.dry_run,
            "bank": settings.bank_provider.value,
            "pdf": pdf_engine_status(),
            "llm": bool(settings.anthropic_api_key),
            "email": bool(settings.smtp_host),
            "bank_accounts": sorted(settings.paynetics_credentials())
            if settings.bank_provider.value == "paynetics"
            else [],
        }

    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
