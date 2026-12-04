"""Admin → Settings (owners): integrations and general settings, stored in the database
(encrypted where secret) instead of server environment variables, applied without a restart."""

from typing import Any

from fastapi import Depends, Request
from fastapi.responses import Response
from sqlalchemy import select

from app import settings_store as store
from app.admin import forms as f
from app.admin.auth import actor, require_owner
from app.admin.routes import DB, posted, redirect, render, router
from app.db.models import Company

OWNER = [Depends(require_owner)]


async def _context(request: Request, session: DB) -> dict[str, Any]:
    settings = request.app.state.settings
    values = await store.load(session)
    runtime = request.app.state.runtime
    companies = (await session.scalars(select(Company).order_by(Company.code))).all()
    creds = settings.paynetics_credentials()
    boxes = settings.imap_mailboxes()
    per_company = []
    for c in companies:
        code = store.env_code(c.code)
        per_company.append(
            {
                "company": c,
                "code": code,
                "paynetics": code in creds,
                "paynetics_saved": f"paynetics.{code}.access_token" in values,
                "imap": boxes.get(code),
                "smtp": settings.smtp_for(code),
                "imap_values": {
                    k: values.get(f"imap.{code}.{k}", "")
                    for k, _, kind in store.IMAP
                    if kind != "secret"
                },
                "imap_password_saved": f"imap.{code}.password" in values,
            }
        )
    return {
        "fields": store.describe(settings, values),
        "companies": per_company,
        "bot_username": runtime.bot_username,
        "bot_error": runtime.bot_error,
        "imap_fields": store.IMAP,
        "settings_dry_run": settings.dry_run,
    }


@router.get("/settings", dependencies=OWNER)
async def settings_page(request: Request, session: DB) -> Response:
    return render(request, "settings.html", **await _context(request, session))


async def _check_bot_token(token: str) -> str | None:
    """None if Telegram accepts the token, else a reason."""
    from aiogram import Bot

    bot = Bot(token)
    try:
        me = await bot.get_me()
        return None if me.is_bot else "That is not a bot token"
    except Exception as e:  # TelegramUnauthorizedError, network...
        return f"Telegram refused this token ({type(e).__name__})"
    finally:
        await bot.session.close()


@router.post("/settings", dependencies=OWNER)
async def settings_save(request: Request, session: DB) -> Response:
    form = await posted(request)
    section = f.text(form, "section") or ""
    who = actor()
    restart = False
    if section == "general":
        for spec in store.GLOBAL:
            if spec.kind == "secret" or spec.key not in form and spec.kind != "bool":
                continue
            if spec.kind == "bool":
                value = "1" if f.checkbox(form, spec.key) else "0"
            else:
                value = f.text(form, spec.key) or ""
                if spec.kind == "decimal" and value:
                    try:
                        from decimal import Decimal

                        value = str(Decimal(value.replace(",", ".")))
                    except ArithmeticError:
                        return redirect("/admin/settings", f"{spec.label}: not a number", request)
                if spec.kind == "choice" and value not in spec.choices:
                    continue
            await store.save(session, spec.key, value, secret=False, actor=who)
            restart = restart or spec.restart
    elif section in ("telegram", "claude"):
        key = "telegram_bot_token" if section == "telegram" else "anthropic_api_key"
        if f.checkbox(form, "remove"):
            await store.save(session, key, None, secret=True, actor=who)
        else:
            value = f.text(form, key) or ""
            if not value:
                return redirect("/admin/settings", "Paste the new value first", request)
            if section == "telegram":
                problem = await _check_bot_token(value)
                if problem:
                    return redirect("/admin/settings#telegram", problem, request)
            await store.save(session, key, value, secret=True, actor=who)
        if section == "claude" and f.text(form, "claude_model"):
            await store.save(
                session, "claude_model", f.text(form, "claude_model"), secret=False, actor=who
            )
        restart = True
    elif section in ("paynetics", "imap"):
        code = store.env_code(f.text(form, "code") or "")
        if not code:
            return redirect("/admin/settings", "Unknown company", request)
        prefix = f"{section}.{code}."
        if f.checkbox(form, "remove"):
            await store.clear_prefix(session, prefix, who)
        else:
            fields = store.PAYNETICS if section == "paynetics" else store.IMAP
            for name, _, kind in fields:
                value = f.text(form, name) or ""
                if kind == "secret" and not value:
                    continue  # blank = keep the saved one
                await store.save(session, prefix + name, value, secret=kind == "secret", actor=who)
        restart = True
    else:
        return redirect("/admin/settings", "Nothing to save", request)
    await session.commit()
    if restart:
        await request.app.state.runtime.restart()
    else:
        await request.app.state.runtime.reload_settings()
    return redirect(f"/admin/settings#{section}", "Saved and applied", request)
