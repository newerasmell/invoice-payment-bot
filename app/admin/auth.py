import hmac
import secrets
import time
from contextvars import ContextVar

from fastapi import Request
from starlette.datastructures import FormData

_actor: ContextVar[str] = ContextVar("admin_actor", default="admin:web")
_FAILS: dict[str, list[float]] = {}
MAX_FAILS, WINDOW = 5, 15 * 60


class LoginRequired(Exception):
    """Raised by require_admin; turned into a redirect to the login page."""


class OwnerRequired(Exception):
    """The page is for owners only (users, integrations)."""


class CsrfFailed(Exception):
    pass


def actor() -> str:
    """Who is acting in this request, for the audit log ("admin:<email>")."""
    return _actor.get()


async def require_admin(request: Request) -> None:
    from app.db.models import AdminUser

    uid = request.session.get("uid")
    if uid:
        async with request.app.state.db.session() as s:
            user = await s.get(AdminUser, uid)
        if user is None or user.disabled:
            request.session.clear()
            raise LoginRequired()
        request.state.user = user
        _actor.set(f"admin:{user.email}")
        return
    if request.session.get("admin"):  # shared password, only before the first account exists
        request.state.user = None
        _actor.set("admin:web")
        return
    raise LoginRequired()


def require_owner(request: Request) -> None:
    from app.db.models import AdminRole

    user = getattr(request.state, "user", None)
    if user is not None and user.role != AdminRole.OWNER:
        raise OwnerRequired()


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, form: FormData) -> None:
    expected = request.session.get("csrf")
    sent = form.get("csrf")
    if not expected or not isinstance(sent, str) or not hmac.compare_digest(expected, sent):
        raise CsrfFailed()


def password_matches(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(), expected.encode())


def locked_out(ip: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _FAILS.get(ip, []) if now - t < WINDOW]
    _FAILS[ip] = recent
    return len(recent) >= MAX_FAILS


def record_failure(ip: str) -> None:
    _FAILS.setdefault(ip, []).append(time.monotonic())


def clear_failures(ip: str) -> None:
    _FAILS.pop(ip, None)
