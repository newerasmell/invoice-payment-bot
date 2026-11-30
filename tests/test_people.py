"""Personal admin accounts, 2FA, roles, browser settings (encrypted) and Telegram invites."""

import re

from sqlalchemy import select

from app.admin import users as u
from app.db.models import AllowedUser, AppSetting, UserRole
from tests.conftest import OWNER_EMAIL, OWNER_PASSWORD, BotHarness
from tests.test_import import web  # noqa: F401 - shared admin fixture


def _csrf(c, url: str) -> str:  # noqa: ANN001
    return re.search(r'name="csrf" value="([^"]+)"', c.get(url).text).group(1)


def test_two_step_sign_in(web) -> None:  # noqa: ANN001, F811
    c, _, _ = web
    c.post("/admin/account", data={"csrf": _csrf(c, "/admin/account"), "do": "2fa-start"})
    page = c.get("/admin/account").text
    secret = re.search(r'<code class="mono">([A-Z2-7]+)</code>', page).group(1)
    assert "<svg" in page  # QR code
    token = _csrf(c, "/admin/account")
    r = c.post("/admin/account", data={"csrf": token, "do": "2fa-confirm", "code": "000000"})
    assert "didn" in c.get(r.headers["location"]).text  # wrong code: not turned on
    c.post("/admin/account", data={"csrf": token, "do": "2fa-confirm", "code": u.totp_now(secret)})
    assert 'badge ok">on' in c.get("/admin/account").text

    c.post("/admin/logout", data={"csrf": _csrf(c, "/admin/account")})
    token = _csrf(c, "/admin/login")
    r = c.post(
        "/admin/login", data={"csrf": token, "email": OWNER_EMAIL, "password": OWNER_PASSWORD}
    )
    assert r.headers["location"] == "/admin/login/2fa"
    assert c.get("/admin").status_code == 303  # not signed in yet
    token = _csrf(c, "/admin/login/2fa")
    assert c.post("/admin/login/2fa", data={"csrf": token, "code": "111111"}).status_code == 401
    r = c.post("/admin/login/2fa", data={"csrf": token, "code": u.totp_now(secret)})
    assert r.status_code == 303 and c.get("/admin").status_code == 200


def test_lockout_after_failed_attempts(web) -> None:  # noqa: ANN001, F811
    from app.admin import auth

    c, _, _ = web
    c.post("/admin/logout", data={"csrf": _csrf(c, "/admin/account")})
    token = _csrf(c, "/admin/login")
    for _ in range(auth.MAX_FAILS):
        c.post("/admin/login", data={"csrf": token, "email": OWNER_EMAIL, "password": "bad"})
    r = c.post(
        "/admin/login", data={"csrf": token, "email": OWNER_EMAIL, "password": OWNER_PASSWORD}
    )
    assert r.status_code == 429
    auth._FAILS.clear()


def test_users_and_roles(web) -> None:  # noqa: ANN001, F811
    c, _, db = web
    token = _csrf(c, "/admin/users")
    c.post(
        "/admin/users",
        data={
            "csrf": token,
            "do": "add",
            "name": "Maria",
            "email": "maria@example.com",
            "role": "admin",
        },
    )
    page = c.get("/admin/users").text
    temp = re.search(
        r"Temporary password for <b>maria@example.com</b>: <code class=\"mono\">([^<]+)", page
    ).group(1)
    assert "Temporary password" not in c.get("/admin/users").text  # shown once
    from app.db.models import AdminUser

    owner = db.scalar(select(AdminUser).where(AdminUser.email == OWNER_EMAIL))
    r = c.post("/admin/users", data={"csrf": token, "do": "delete", "id": str(owner.id)})
    assert "own access" in c.get(r.headers["location"]).text
    c.post("/admin/logout", data={"csrf": token})
    token = _csrf(c, "/admin/login")
    c.post("/admin/login", data={"csrf": token, "email": "maria@example.com", "password": temp})
    assert c.get("/admin").status_code == 200
    assert c.get("/admin/users").status_code == 403  # admins can't manage users
    assert c.get("/admin/settings").status_code == 403
    assert "Settings" not in c.get("/admin").text.split("<main>")[0]


def test_settings_saved_encrypted_and_applied(web, monkeypatch) -> None:  # noqa: ANN001, F811
    from app.admin import settings_page

    c, _, db = web
    app = c.app
    restarts = []

    async def fake_restart() -> None:
        restarts.append(1)
        await app.state.runtime.reload_settings()

    monkeypatch.setattr(app.state.runtime, "restart", fake_restart)

    async def bad_token(token: str) -> str | None:
        return None if token == "123:GOOD" else "Telegram refused this token"

    monkeypatch.setattr(settings_page, "_check_bot_token", bad_token)
    token = _csrf(c, "/admin/settings")
    r = c.post(
        "/admin/settings",
        data={"csrf": token, "section": "telegram", "telegram_bot_token": "123:BAD"},
    )
    assert "refused" in c.get(r.headers["location"]).text and not restarts
    c.post(
        "/admin/settings",
        data={"csrf": token, "section": "telegram", "telegram_bot_token": "123:GOOD"},
    )
    c.post(
        "/admin/settings",
        data={
            "csrf": token,
            "section": "paynetics",
            "code": "X",
            "access_token": "tok-123456789",
            "secret_key": "sec-987654321",
        },
    )
    c.post(
        "/admin/settings",
        data={
            "csrf": token,
            "section": "general",
            "dry_run": "1",
            "max_invoice_amount": "75 000,50".replace(" ", ""),
            "bank_provider": "mock",
            "timezone": "Europe/Sofia",
        },
    )
    assert len(restarts) == 3
    s = app.state.settings
    assert s.telegram_bot_token.get_secret_value() == "123:GOOD"
    assert s.paynetics_credentials()["X"] == ("tok-123456789", "sec-987654321")
    assert str(s.max_invoice_amount) == "75000.50"
    raw = {r.key: r.value for r in db.scalars(select(AppSetting)).all()}
    assert "tok-123456789" not in raw["paynetics.X.access_token"]  # encrypted at rest
    page = c.get("/admin/settings").text
    assert "tok-123456789" not in page and "123:GOOD" not in page  # never shown back
    # Blank secret fields keep the saved value.
    c.post(
        "/admin/settings",
        data={
            "csrf": token,
            "section": "paynetics",
            "code": "X",
            "access_token": "",
            "secret_key": "",
        },
    )
    assert s.paynetics_credentials()["X"] == ("tok-123456789", "sec-987654321")


async def test_invite_link_adds_the_person(harness: BotHarness, db) -> None:
    from aiogram.methods import SendMessage

    from app import invites

    async with db.session() as s:
        inv = await invites.create(
            s, name="Ivan", role=UserRole.APPROVER, companies=["X"], actor="admin:test"
        )
        await s.commit()
    calls = await harness.send_raw(f"/start inv_{inv.code}", user_id=3001)
    [msg] = [c.text for c in calls if isinstance(c, SendMessage)]
    assert "Welcome, Ivan" in msg and "approver" in msg
    async with db.session() as s:
        user = await s.scalar(select(AllowedUser).where(AllowedUser.telegram_id == 3001))
        assert (user.role, user.companies, user.display_name) == (UserRole.APPROVER, ["X"], "Ivan")
    calls = await harness.send_raw(f"/start inv_{inv.code}", user_id=3002)  # used already
    assert any("not valid any more" in c.text for c in calls if isinstance(c, SendMessage))
    calls = await harness.send_raw("hello", user_id=3003)  # strangers are still ignored
    assert not [c for c in calls if isinstance(c, SendMessage)]
