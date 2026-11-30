"""Stage 4: our console creates customer instances on Render (API mocked; nothing real)."""

import json
import re

import httpx
from sqlalchemy import select

from app.db.models import AppSetting, AuditLog, Tenant
from tests.test_import import web  # noqa: F401 - shared admin fixture


class FakeRender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.suspended = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        host, path = request.url.host, request.url.path
        if host != "api.render.com":  # the instance's own /health
            return httpx.Response(200, json={"ok": True})
        if request.headers.get("authorization") != "Bearer rnd_test":
            return httpx.Response(401, json={"message": "unauthorized"})
        if path == "/v1/owners":
            return httpx.Response(
                200,
                json=[
                    {"owner": {"id": "tea-1", "name": "Ledgerhand", "type": "team"}, "cursor": "c"}
                ],
            )
        if path == "/v1/services" and request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "service": {
                        "id": "srv-abc",
                        "dashboardUrl": "https://dashboard.render.com/web/srv-abc",
                        "serviceDetails": {"url": "https://ledgerhand-acme.onrender.com"},
                    },
                    "deployId": "dep-1",
                },
            )
        if path.endswith("/custom-domains"):
            return httpx.Response(
                201,
                json=[{"id": "cdm-1", "name": body["name"], "verificationStatus": "unverified"}],
            )
        if path == "/v1/services/srv-abc" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "srv-abc",
                    "suspended": "suspended" if self.suspended else "not_suspended",
                    "serviceDetails": {"url": "https://ledgerhand-acme.onrender.com"},
                },
            )
        if path.endswith("/suspend"):
            self.suspended = True
            return httpx.Response(202)
        if path.endswith("/resume"):
            self.suspended = False
            return httpx.Response(202)
        return httpx.Response(404, json={"message": "not found"})


def _csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_console_creates_and_manages_an_instance(web) -> None:  # noqa: ANN001, F811
    c, _, sdb = web
    fake = FakeRender()
    c.app.state.render_transport = httpx.MockTransport(fake)
    page = c.get("/admin/console")
    assert page.status_code == 200 and "Connect Render first" in page.text
    token = _csrf(page.text)

    r = c.post("/admin/console/settings", data={"csrf": token, "api_key": "rnd_test"})
    assert r.status_code == 200 and "The key works" in r.text and "tea-1" in r.text
    saved = sdb.get(AppSetting, "console.api_key")
    assert saved.secret and "rnd_test" not in saved.value  # encrypted
    assert sdb.get(AppSetting, "console.owner_id").value == "tea-1"

    bad = c.post("/admin/console/new", data={"csrf": token, "name": "Acme", "slug": "Admin!"})
    assert bad.status_code == 422
    r = c.post(
        "/admin/console/new",
        data={
            "csrf": token,
            "name": "Acme Ltd",
            "slug": "acme",
            "contact_email": "it@acme.example",
            "plan": "Business",
        },
    )
    assert r.status_code == 303, r.text
    t = sdb.scalar(select(Tenant))
    assert (
        t.slug == "acme" and t.render_service_id == "srv-abc" and t.domain == "acme.ledgerhand.si"
    )
    create = next(b for m, p, b in fake.calls if p == "/v1/services")
    env = {e["key"]: e.get("value") for e in create["envVars"]}
    assert create["ownerId"] == "tea-1" and create["type"] == "web_service"
    assert create["serviceDetails"]["disk"]["mountPath"] == "/var/data"
    assert create["serviceDetails"]["runtime"] == "python"
    assert (
        env["CONSOLE_ENABLED"] == "false" and env["PUBLIC_BASE_URL"] == "https://acme.ledgerhand.si"
    )
    assert {"SESSION_SECRET", "SECRETS_KEY"} <= {
        e["key"] for e in create["envVars"] if e.get("generateValue")
    }
    code = env["SETUP_TOKEN"]

    detail = c.get(f"/admin/console/{t.id}").text
    assert code in detail and "ledgerhand-acme.onrender.com" in detail and "CNAME" in detail
    assert (
        c.post("/admin/console/new", data={"csrf": token, "name": "X", "slug": "acme"}).status_code
        == 422
    )

    c.post(f"/admin/console/{t.id}/refresh", data={"csrf": token})
    sdb.expire_all()
    t = sdb.get(Tenant, t.id)
    assert t.status.value == "active" and t.domain_verified
    c.post(f"/admin/console/{t.id}/suspend", data={"csrf": token})
    sdb.expire_all()
    assert sdb.get(Tenant, t.id).status.value == "suspended"
    c.post(f"/admin/console/{t.id}/forget-code", data={"csrf": token})
    sdb.expire_all()
    assert sdb.get(Tenant, t.id).setup_code is None
    assert code not in c.get(f"/admin/console/{t.id}").text
    assert sdb.scalar(select(AuditLog).where(AuditLog.action == "tenant.created"))


def test_console_hidden_on_customer_instances(web) -> None:  # noqa: ANN001, F811
    c, _, _ = web
    c.app.state.settings.console_enabled = False
    assert c.get("/admin/console").status_code == 404
    assert "/admin/console" not in c.get("/admin").text
