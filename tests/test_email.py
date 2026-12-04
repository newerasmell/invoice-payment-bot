"""Sending invoices by email: per-company mailboxes, the message, setup page, test, web send."""

import re
from decimal import Decimal

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import SmtpAccount
from app.db.models import AppSetting, Company, Counterparty, Invoice, InvoiceDelivery
from app.delivery import email as em
from app.delivery import service as dsvc
from app.invoices import service as svc
from tests.conftest import CLIENT_DETAILS
from tests.test_import import web  # noqa: F401 - shared admin fixture


def _csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_accounts_from_browser_env_and_mailbox(settings) -> None:  # noqa: ANN001
    s = settings.model_copy()
    s.set_ui_values(
        {
            "smtp.X.host": "smtp.example.com",
            "smtp.X.port": "587",
            "smtp.X.user": "billing@x.example",
            "smtp.X.password": "pw",
            "smtp.X.bcc": "books@x.example",
            "imap.Z.host": "imap.gmail.com",
            "imap.Z.user": "invoices@z.example",
            "imap.Z.password": "gpw",
        }
    )
    acc = s.smtp_accounts()
    assert acc["X"].security == "starttls" and acc["X"].bcc == "books@x.example"
    assert acc["X"].source == "here" and acc["X"].from_address == "billing@x.example"
    z = acc["Z"]  # Gmail IMAP login reused for sending
    assert (z.host, z.port, z.security, z.user, z.source) == (
        "smtp.gmail.com",
        465,
        "ssl",
        "invoices@z.example",
        "mailbox",
    )
    assert s.smtp_for("G") is None
    g = s.model_copy(
        update={"smtp_host": "smtp.srv", "smtp_username": "u", "smtp_password": SecretStr("p")}
    )
    assert g.smtp_for("G").source == "global"


def test_message_headers_html_attachment() -> None:
    acc = SmtpAccount(
        "smtp.example.com", 465, "billing@x.example", "pw", sender="invoices@x.example"
    )
    msg = em.build_message(
        acc,
        sender_name="Trade Peak Limited",
        to="ap@client.example",
        subject="Invoice INV-2026-007 from Trade Peak Limited",
        text="Hello",
        html="<p>Hello</p>",
        reply_to="office@x.example",
        attachment=b"%PDF-1.4",
        filename="invoice-INV-2026-007.pdf",
    )
    assert msg["From"] == "Trade Peak Limited <invoices@x.example>"
    assert msg["Reply-To"] == "office@x.example" and msg["Message-ID"].endswith("@x.example>")
    kinds = [p.get_content_type() for p in msg.walk()]
    assert "text/plain" in kinds and "text/html" in kinds and "application/pdf" in kinds


async def _approved(db, settings) -> int:  # noqa: ANN001
    async with db.session() as s:
        x = await s.scalar(
            select(Company).options(selectinload(Company.bank_accounts)).where(Company.code == "X")
        )
        c = Counterparty(name="Client Ltd", email="ap@client.example", **CLIENT_DETAILS)
        s.add(c)
        await s.flush()
        inv = await svc.create_draft(
            s, settings, issuer=x, client=c, lines=[svc.LineInput("Work", Decimal(1), Decimal(100))]
        )
        await s.commit()
        await svc.approve(s, settings, await svc.load_bundle(s, inv.id), 1001)
        return inv.id


async def test_live_send_uses_company_texts_and_bcc(db, settings, monkeypatch) -> None:  # noqa: ANN001
    sent = []

    async def fake_send(account, **kw):  # noqa: ANN001, ANN003, ANN202
        sent.append((account, kw))

    monkeypatch.setattr(dsvc, "send_email", fake_send)
    live = settings.model_copy(update={"dry_run": False})
    live.set_ui_values(
        {
            "smtp.X.host": "smtp.example.com",
            "smtp.X.user": "billing@x.example",
            "smtp.X.password": "pw",
            "smtp.X.bcc": "books@x.example",
            "email.X.subject": "Your invoice {number}",
            "email.X.body": "Hi {client},\n\nhere is {number} for {amount}.",
        }
    )
    inv_id = await _approved(db, live)
    async with db.session() as s:
        [r] = await dsvc.deliver(
            s, live, None, await svc.load_bundle(s, inv_id), operator_chat_id=None, actor="admin:t"
        )
        await s.commit()
    assert r.status == "sent" and r.recipient == "ap@client.example"
    account, kw = sent[0]
    assert account.host == "smtp.example.com" and kw["bcc"] == "books@x.example"
    number = kw["filename"].removeprefix("invoice-").removesuffix(".pdf")
    assert kw["subject"] == f"Your invoice {number}"
    assert kw["text"].startswith(f"Hi Client Ltd,\n\nhere is {number} for")
    assert "Company X Ltd" in kw["html"] and kw["sender_name"] == "Company X Ltd"


def test_email_setup_page_test_and_web_send(web, monkeypatch) -> None:  # noqa: ANN001, F811
    from app.admin import email_pages

    c, _, sdb = web
    sent = []

    async def fake_send(account, **kw):  # noqa: ANN001, ANN003, ANN202
        sent.append((account, kw))

    monkeypatch.setattr(email_pages, "send_email", fake_send)
    monkeypatch.setattr(dsvc, "send_email", fake_send)
    x = sdb.scalar(select(Company).where(Company.code == "X"))
    settings_page = c.get("/admin/settings").text
    assert 'id="email"' in settings_page and f"/admin/email/{x.id}" in settings_page
    page = c.get(f"/admin/email/{x.id}")
    assert page.status_code == 200 and "Send a test" in page.text and "srcdoc" in page.text
    token = _csrf(page.text)
    r = c.post(
        f"/admin/email/{x.id}",
        data={
            "csrf": token,
            "what": "account",
            "host": "smtp.gmail.com",
            "port": "465",
            "user": "billing@x.example",
            "password": "app-pw",
            "from": "",
            "bcc": "",
            "security": "",
        },
    )
    assert r.status_code == 303
    saved = sdb.get(AppSetting, "smtp.X.password")
    assert saved.secret and "app-pw" not in saved.value
    r = c.post(
        f"/admin/email/{x.id}",
        data={
            "csrf": token,
            "what": "texts",
            "subject": "Invoice {number}",
            "body": "Hello {client}",
        },
    )
    assert (
        r.status_code == 303 and sdb.get(AppSetting, "email.X.subject").value == "Invoice {number}"
    )
    r = c.post(f"/admin/email/{x.id}/test", data={"csrf": token, "to": "me@ours.example"})
    assert r.status_code == 303 and sent[-1][1]["to"] == "me@ours.example"
    assert sent[-1][1]["subject"].startswith("[TEST] Invoice ")

    # Send an approved invoice from its page (dry run with a test address: redirected).
    client = Counterparty(name="Web Client Ltd", email="ap@web.example", **CLIENT_DETAILS)
    sdb.add(client)
    sdb.commit()
    c.app.state.settings.dry_run_email = "me@ours.example"
    import asyncio

    async def make() -> int:
        db = c.app.state.db
        async with db.session() as s:
            co = await s.scalar(
                select(Company)
                .options(selectinload(Company.bank_accounts))
                .where(Company.code == "X")
            )
            cl = await s.get(Counterparty, client.id)
            inv = await svc.create_draft(
                s,
                c.app.state.settings,
                issuer=co,
                client=cl,
                lines=[svc.LineInput("Work", Decimal(1), Decimal(100))],
            )
            await s.commit()
            await svc.approve(s, c.app.state.settings, await svc.load_bundle(s, inv.id), 1001)
            return inv.id

    inv_id = c.portal.call(make) if hasattr(c, "portal") and c.portal else asyncio.run(make())
    detail = c.get(f"/admin/invoices/{inv_id}").text
    assert "Send to client" in detail and "Not sent yet" in detail
    r = c.post(f"/admin/invoices/{inv_id}/send", data={"csrf": token})
    assert r.status_code == 303
    sdb.expire_all()
    d = sdb.scalar(select(InvoiceDelivery).where(InvoiceDelivery.invoice_id == inv_id))
    assert (d.status, d.recipient, d.actor) == (
        "dry_run",
        "me@ours.example",
        "admin:" + d.actor[6:],
    )
    assert sdb.get(Invoice, inv_id).status.value == "SENT"
    assert sent[-1][1]["subject"].startswith("[DRY RUN]")
