"""Admin → Console (owners of our own instance only): customers and their instances."""

from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select

from app import settings_store as store
from app.admin import forms as f
from app.admin.auth import actor, require_owner
from app.admin.routes import DB, posted, redirect, render, router
from app.console import provision as pv
from app.console.render_api import RenderClient, RenderError
from app.db.models import Tenant, TenantStatus


def console_on(request: Request) -> None:
    if not request.app.state.settings.console_enabled:
        raise HTTPException(404)


GUARD = [Depends(require_owner), Depends(console_on)]


def _transport(request: Request) -> Any:  # noqa: ANN401 - tests inject a mock transport
    return getattr(request.app.state, "render_transport", None)


async def _tenant(session: DB, tenant_id: int) -> Tenant:
    t = await session.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404)
    return t


@router.get("/console", dependencies=GUARD)
async def console_index(request: Request, session: DB) -> Response:
    tenants = (await session.scalars(select(Tenant).order_by(Tenant.created_at.desc()))).all()
    counts = {s.value: sum(t.status == s for t in tenants) for s in TenantStatus}
    return render(
        request,
        "console.html",
        section="console",
        tenants=tenants,
        counts=counts,
        cfg=await pv.load_config(session),
    )


@router.get("/console/settings", dependencies=GUARD)
async def console_settings(request: Request, session: DB) -> Response:
    return render(
        request,
        "console_settings.html",
        section="console",
        cfg=await pv.load_config(session),
        fields=pv.CONFIG,
        defaults=pv.DEFAULTS,
        owners=None,
        error=None,
    )


@router.post("/console/settings", dependencies=GUARD)
async def console_settings_save(request: Request, session: DB) -> Response:
    form = await posted(request)
    for key, _, kind, _ in pv.CONFIG:
        value = f.text(form, key)
        if kind == "secret" and not value:
            continue  # empty: keep the saved key
        if kind != "secret" and value == pv.DEFAULTS.get(key):
            value = None  # store only what differs from the default
        await store.save(session, f"console.{key}", value, secret=kind == "secret", actor=actor())
    await session.commit()
    owners, error = None, None
    cfg = await pv.load_config(session)
    if cfg.api_key:
        try:
            async with RenderClient(cfg.api_key, transport=_transport(request)) as api:
                owners = await api.owners()
            if len(owners) == 1 and not cfg.owner_id:
                await store.save(
                    session, "console.owner_id", owners[0]["id"], secret=False, actor=actor()
                )
                await session.commit()
                cfg = await pv.load_config(session)
        except RenderError as e:
            error = str(e)
    return render(
        request,
        "console_settings.html",
        section="console",
        cfg=cfg,
        fields=pv.CONFIG,
        defaults=pv.DEFAULTS,
        owners=owners,
        error=error,
        flash="Saved",
    )


@router.get("/console/new", dependencies=GUARD)
async def console_new(request: Request, session: DB) -> Response:
    return render(
        request,
        "console_new.html",
        section="console",
        values={},
        errors={},
        cfg=await pv.load_config(session),
    )


@router.post("/console/new", dependencies=GUARD)
async def console_create(request: Request, session: DB) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    name = f.text(form, "name")
    slug = (f.text(form, "slug") or "").lower()
    email = f.text(form, "contact_email")
    if not name:
        errors["name"] = "Required"
    problem = pv.check_slug(slug)
    if problem:
        errors["slug"] = problem
    if email and not f.EMAIL.match(email):
        errors["contact_email"] = "Not a valid email address"
    if not errors:
        try:
            tenant, _ = await pv.create_tenant(
                session,
                name=name,
                slug=slug,
                contact_email=email,
                plan=f.text(form, "plan"),
                actor=actor(),
                transport=_transport(request),
            )
        except pv.ProvisionError as e:
            await session.rollback()
            errors["_"] = str(e)
        else:
            await session.commit()
            return redirect(
                f"/admin/console/{tenant.id}",
                "Instance created. Render is building it now (about 5 minutes).",
                request,
            )
    return render(
        request,
        "console_new.html",
        422,
        section="console",
        values=dict(form),
        errors=errors,
        cfg=await pv.load_config(session),
    )


@router.get("/console/{tenant_id:int}", dependencies=GUARD)
async def console_tenant(request: Request, tenant_id: int, session: DB) -> Response:
    t = await _tenant(session, tenant_id)
    return render(
        request,
        "console_tenant.html",
        section="console",
        t=t,
        code=pv.setup_code(t),
        cname=pv.cname_target(t),
        cfg=await pv.load_config(session),
    )


@router.post("/console/{tenant_id:int}/{action}", dependencies=GUARD)
async def console_action(request: Request, tenant_id: int, action: str, session: DB) -> Response:
    form = await posted(request)
    t = await _tenant(session, tenant_id)
    msg = "Saved"
    try:
        if action == "refresh":
            info = await pv.refresh(
                session, t, transport=_transport(request), health_transport=_transport(request)
            )
            msg = (
                "Running and healthy."
                if info.get("healthy")
                else info.get("error") or "Not reachable yet (still building, or DNS not set)."
            )
        elif action in ("suspend", "resume"):
            await pv.set_suspended(
                session, t, action == "suspend", actor(), transport=_transport(request)
            )
            msg = "Suspended" if action == "suspend" else "Resuming…"
        elif action == "forget-code":
            t.setup_code = None
            msg = "Setup code removed from the console"
        elif action == "notes":
            t.notes = f.text(form, "notes")
            t.contact_email = f.text(form, "contact_email") or t.contact_email
            t.plan = f.text(form, "plan")
        else:
            raise HTTPException(404)
    except pv.ProvisionError as e:
        msg = str(e)
    await session.commit()
    return redirect(f"/admin/console/{t.id}", msg, request)
