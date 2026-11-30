"""Signing in (personal accounts, optional 2FA), the first account of a new installation,
"My account" and user management (owners only)."""

import asyncio
import logging
import secrets
from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, select

from app import secrets as sec
from app.admin import forms as f
from app.admin import users as u
from app.admin.auth import (
    actor,
    clear_failures,
    locked_out,
    password_matches,
    record_failure,
    require_owner,
)
from app.admin.routes import DB, posted, public, redirect, render, router
from app.audit import audit
from app.db.models import AdminRole, AdminUser

log = logging.getLogger(__name__)


async def user_count(session) -> int:  # noqa: ANN001
    return await session.scalar(select(func.count(AdminUser.id))) or 0


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _start_session(request: Request, user: AdminUser) -> None:
    request.session.clear()  # new session id: no fixation
    request.session["uid"] = user.id


# --- sign in -----------------------------------------------------------------------------


@public.get("/login")
async def login_form(request: Request, session: DB) -> Response:
    if await user_count(session) == 0:
        return redirect("/admin/setup")
    return render(request, "login.html", step="password", error=None)


@public.post("/login")
async def login(request: Request, session: DB) -> Response:
    form = await posted(request)
    ip = _ip(request)
    if locked_out(ip):
        return render(
            request,
            "login.html",
            429,
            step="password",
            error="Too many attempts. Try again in 15 minutes.",
        )
    email = (f.text(form, "email") or "").lower()
    password = f.text(form, "password") or ""
    user = await session.scalar(select(AdminUser).where(AdminUser.email == email))
    ok = user is not None and not user.disabled and u.check_password(password, user.password_hash)
    if not ok:
        record_failure(ip)
        await asyncio.sleep(0.5)
        log.warning("failed admin login for %r from %s", email, ip)
        return render(
            request,
            "login.html",
            401,
            step="password",
            error="Wrong email or password",
            email=email,
        )
    if user.totp_enabled:
        request.session.clear()
        request.session["pending_uid"] = user.id
        return redirect("/admin/login/2fa")
    clear_failures(ip)
    user.last_login_at = datetime.now(UTC)
    audit(session, f"admin:{user.email}", "admin.login", f"user:{user.id}")
    await session.commit()
    _start_session(request, user)
    return redirect("/admin")


@public.get("/login/2fa")
async def login_2fa_form(request: Request) -> Response:
    if not request.session.get("pending_uid"):
        return redirect("/admin/login")
    return render(request, "login.html", step="code", error=None)


@public.post("/login/2fa")
async def login_2fa(request: Request, session: DB) -> Response:
    form = await posted(request)
    ip = _ip(request)
    uid = request.session.get("pending_uid")
    user = await session.get(AdminUser, uid) if uid else None
    if user is None or user.disabled or not user.totp_secret:
        return redirect("/admin/login")
    if locked_out(ip) or not u.verify_totp(
        sec.decrypt(user.totp_secret), f.text(form, "code") or ""
    ):
        record_failure(ip)
        await asyncio.sleep(0.5)
        return render(request, "login.html", 401, step="code", error="Wrong or expired code")
    clear_failures(ip)
    user.last_login_at = datetime.now(UTC)
    audit(session, f"admin:{user.email}", "admin.login", f"user:{user.id}", {"2fa": True})
    await session.commit()
    _start_session(request, user)
    return redirect("/admin")


@public.post("/logout")
async def logout(request: Request) -> Response:
    await posted(request)
    request.session.clear()
    return redirect("/admin/login")


# --- first account of a new installation --------------------------------------------------


@public.get("/setup")
async def setup_form(request: Request, session: DB) -> Response:
    if await user_count(session) > 0:
        return redirect("/admin/login")
    return render(
        request,
        "setup.html",
        errors={},
        values={},
        token=request.query_params.get("token", ""),
        needs_secret=_setup_secret(request) is not None,
    )


def _setup_secret(request: Request) -> str | None:
    """What proves the right to create the first owner: SETUP_TOKEN (new installations,
    from the console) or the old shared ADMIN_PASSWORD (existing installations)."""
    import os

    settings = request.app.state.settings
    return os.environ.get("SETUP_TOKEN") or (
        settings.admin_password.get_secret_value() if settings.admin_password else None
    )


@public.post("/setup")
async def setup(request: Request, session: DB) -> Response:
    if await user_count(session) > 0:
        return redirect("/admin/login")
    form = await posted(request)
    errors: dict[str, str] = {}
    expected = _setup_secret(request)
    if expected is None:
        errors["token"] = "Set SETUP_TOKEN or ADMIN_PASSWORD on the server first"
    elif not password_matches(f.text(form, "token") or "", expected):
        record_failure(_ip(request))
        errors["token"] = "Wrong setup code"
    email = (f.text(form, "email") or "").lower()
    if not f.EMAIL.match(email):
        errors["email"] = "A valid email"
    name = f.text(form, "name") or ""
    if not name:
        errors["name"] = "Required"
    password = f.text(form, "password") or ""
    problem = u.password_problem(password)
    if problem:
        errors["password"] = problem
    elif password != (f.text(form, "password2") or ""):
        errors["password2"] = "The passwords don't match"
    if errors or locked_out(_ip(request)):
        return render(
            request,
            "setup.html",
            422,
            errors=errors,
            values=dict(form),
            token="",
            needs_secret=expected is not None,
        )
    user = AdminUser(
        email=email, name=name, password_hash=u.hash_password(password), role=AdminRole.OWNER
    )
    session.add(user)
    await session.flush()
    audit(
        session,
        f"admin:{email}",
        "admin.created",
        f"user:{user.id}",
        {"role": "owner", "first": True},
    )
    await session.commit()
    _start_session(request, user)
    return redirect("/admin/account", "Welcome! Turn on two-step sign-in below.", request)


# --- my account --------------------------------------------------------------------------


@router.get("/account")
async def account(request: Request, session: DB) -> Response:
    user = request.state.user
    if user is None:
        return redirect("/admin/setup")
    pending = request.session.get("totp_pending")
    qr = None
    if pending and not user.totp_enabled:
        qr = u.totp_qr_svg(u.totp_uri(pending, user.email))
    return render(request, "account.html", me=user, qr=qr, pending=pending, errors={})


@router.post("/account")
async def account_save(request: Request, session: DB) -> Response:
    form = await posted(request)
    user = await session.get(AdminUser, request.state.user.id)
    what = f.text(form, "do") or ""
    if what == "password":
        if not u.check_password(f.text(form, "current") or "", user.password_hash):
            return redirect("/admin/account", "Current password is wrong", request)
        new = f.text(form, "password") or ""
        problem = u.password_problem(new)
        if problem or new != (f.text(form, "password2") or ""):
            return redirect("/admin/account", problem or "The passwords don't match", request)
        user.password_hash = u.hash_password(new)
        audit(session, actor(), "admin.password_changed", f"user:{user.id}")
        msg = "Password changed"
    elif what == "2fa-start":
        request.session["totp_pending"] = u.new_totp_secret()
        return redirect("/admin/account#2fa")
    elif what == "2fa-confirm":
        pending = request.session.get("totp_pending")
        if not pending or not u.verify_totp(pending, f.text(form, "code") or ""):
            return redirect(
                "/admin/account#2fa", "That code didn't match, try the next one", request
            )
        user.totp_secret, user.totp_enabled = sec.encrypt(pending), True
        request.session.pop("totp_pending", None)
        audit(session, actor(), "admin.2fa_enabled", f"user:{user.id}")
        msg = "Two-step sign-in is on"
    elif what == "2fa-off":
        if not user.totp_secret or not u.verify_totp(
            sec.decrypt(user.totp_secret), f.text(form, "code") or ""
        ):
            return redirect("/admin/account#2fa", "Enter a current code to turn it off", request)
        user.totp_secret, user.totp_enabled = None, False
        audit(session, actor(), "admin.2fa_disabled", f"user:{user.id}")
        msg = "Two-step sign-in is off"
    else:
        raise HTTPException(400)
    await session.commit()
    return redirect("/admin/account", msg, request)


# --- users (owners) ---------------------------------------------------------------------------


@router.get("/users", dependencies=[Depends(require_owner)])
async def users_index(request: Request, session: DB) -> Response:
    rows = (await session.scalars(select(AdminUser).order_by(AdminUser.id))).all()
    new_password = request.session.pop("new_password", None)
    return render(
        request,
        "users.html",
        users=rows,
        roles=list(AdminRole),
        new_password=new_password,
        errors={},
    )


@router.post("/users", dependencies=[Depends(require_owner)])
async def users_save(request: Request, session: DB) -> Response:
    form = await posted(request)
    what = f.text(form, "do") or "add"
    me = request.state.user
    if what == "add":
        email = (f.text(form, "email") or "").lower()
        name = f.text(form, "name") or ""
        role = f.text(form, "role") or "admin"
        if not f.EMAIL.match(email) or not name or role not in {r.value for r in AdminRole}:
            return redirect("/admin/users", "Enter a name, a valid email and a role", request)
        if await session.scalar(select(AdminUser.id).where(AdminUser.email == email)):
            return redirect("/admin/users", f"{email} already has an account", request)
        temp = secrets.token_urlsafe(9) + "A1"
        user = AdminUser(
            email=email, name=name, role=AdminRole(role), password_hash=u.hash_password(temp)
        )
        session.add(user)
        await session.flush()
        audit(session, actor(), "admin.created", f"user:{user.id}", {"email": email, "role": role})
        await session.commit()
        request.session["new_password"] = {"email": email, "password": temp}
        return redirect("/admin/users")
    user = await session.get(AdminUser, int(f.text(form, "id") or 0))
    if user is None:
        raise HTTPException(404)
    if me is not None and user.id == me.id and what in ("disable", "delete", "role"):
        return redirect("/admin/users", "You can't change your own access here", request)
    owners = await session.scalar(
        select(func.count(AdminUser.id)).where(
            AdminUser.role == AdminRole.OWNER, AdminUser.disabled.is_(False)
        )
    )
    if what == "disable":
        user.disabled = not user.disabled
        msg = f"{user.email} {'disabled' if user.disabled else 'enabled'}"
    elif what == "role":
        new_role = AdminRole(f.text(form, "role") or "admin")
        if user.role == AdminRole.OWNER and new_role != AdminRole.OWNER and owners <= 1:
            return redirect("/admin/users", "Keep at least one owner", request)
        user.role, msg = new_role, f"{user.email} is now {new_role.value}"
    elif what == "reset":
        temp = secrets.token_urlsafe(9) + "A1"
        user.password_hash = u.hash_password(temp)
        user.totp_secret, user.totp_enabled = None, False
        request.session["new_password"] = {"email": user.email, "password": temp}
        msg = None
    elif what == "delete":
        if user.role == AdminRole.OWNER and owners <= 1:
            return redirect("/admin/users", "Keep at least one owner", request)
        await session.delete(user)
        msg = f"{user.email} removed"
    else:
        raise HTTPException(400)
    audit(session, actor(), f"admin.{what}", f"user:{user.id}", {"email": user.email})
    await session.commit()
    return redirect("/admin/users", msg, request)
