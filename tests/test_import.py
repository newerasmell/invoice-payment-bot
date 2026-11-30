import re
import time
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from aiogram.methods import SendMessage
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.bot.documents_flow import Doc
from app.config import Settings
from app.db.models import (
    Company,
    Counterparty,
    Invoice,
    InvoiceImport,
    InvoiceSource,
    InvoiceStatus,
    TransferDirection,
)
from app.invoices import importer
from app.llm.parser import DocumentRead, PartyDetails
from app.main import create_app
from app.payments import sync as psync
from app.payments.reconcile import auto_reconcile
from tests.conftest import BotHarness, FakeParser

PDF_BYTES = b"%PDF-1.4 an old invoice"
CLIENT = PartyDetails(
    name="Northwind Trading Ltd",
    company_number="204512345",
    vat_id="BG204512345",
    address="5 Vitosha Blvd",
    city="Sofia",
    country="Bulgaria",
)


def old_doc(number: str = "0000000041", total: str = "1200.00", **kw) -> DocumentRead:  # noqa: ANN003
    base = dict(
        doc_type="invoice",
        issuer=PartyDetails(name="Company X Ltd"),
        recipient=CLIENT,
        invoice_number=number,
        issue_date="2026-09-01",
        due_date="2026-09-15",
        currency="EUR",
        total=total,
    )
    return DocumentRead.model_validate({**base, **kw})


async def _company(db, code: str = "X") -> Company:  # noqa: ANN001
    async with db.session() as s:
        return await s.scalar(select(Company).where(Company.code == code))


async def test_import_creates_sent_invoice_and_moves_numbering(db, settings, tmp_path) -> None:
    src = tmp_path / "old.pdf"
    src.write_bytes(PDF_BYTES)
    data = importer.doc_to_data(old_doc())
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        result = await importer.import_invoice(s, settings, x, data, str(src), "admin:web")
        await s.commit()
        inv = result.invoice
        assert (inv.number, inv.status, inv.source, inv.amount_gross, inv.due_date) == (
            "0000000041",
            InvoiceStatus.SENT,
            InvoiceSource.IMPORT,
            Decimal("1200.00"),
            date(2026, 9, 15),
        )
        assert Path(inv.pdf_path).read_bytes() == PDF_BYTES and inv.public_token  # noqa: ASYNC240
        assert result.client_created and result.numbering_moved_to == 42
        client = await s.get(Counterparty, inv.counterparty_id)
        assert (client.eik, client.city, client.vat_id) == ("204512345", "Sofia", "BG204512345")
    assert (await _company(db)).invoice_next_number == 42

    async with db.session() as s:
        x = await s.get(Company, (await _company(db)).id)
        with pytest.raises(importer.ImportError_, match="already has invoice"):
            await importer.import_invoice(s, settings, x, data, str(src), "admin:web")
        older = {**data, "number": "0000000007", "issue_date": "05.03.2026", "due_date": ""}
        r = await importer.import_invoice(s, settings, x, older, str(src), "admin:web")
        assert r.numbering_moved_to is None and not r.client_created  # same client by EIK
        assert r.invoice.due_date == date(2026, 3, 5 + x.default_payment_terms_days)
        for bad, msg in (
            ({"issue_date": "yesterday"}, "not a date"),
            ({"total": "abc"}, "not an amount"),
            ({"number": ""}, "number is missing"),
            ({"client_name": ""}, "client's name"),
        ):
            with pytest.raises(importer.ImportError_, match=msg):
                await importer.import_invoice(
                    s, settings, x, {**data, "number": "X-1", **bad}, str(src), "a"
                )


def test_issuer_mismatch() -> None:
    x = Company(code="X", name="Company X", legal_name="Company X Ltd")
    assert not importer.issuer_mismatch(x, {"issuer_name": "COMPANY X LTD."})
    assert not importer.issuer_mismatch(x, {"issuer_name": ""})
    assert importer.issuer_mismatch(x, {"issuer_name": "Totally Other OOD"})


async def test_reconcile_old_payments_after_import(db, bank, settings, tmp_path) -> None:
    # Payments arrived before the invoice existed in the system (e.g. loaded as history).
    for amount, ref in (
        ("700", "Invoice 0000000041 part"),
        ("500", "inv 41 rest"),
        ("90", "unrelated"),
    ):
        t = await bank.simulate(
            direction=TransferDirection.INCOMING,
            account="41411111111",
            account_holder="Company X Ltd",
            amount=Decimal(amount),
            currency="EUR",
            counterparty_name="Northwind Trading Ltd",
            reference=ref,
        )
        await psync.sync_one(db, bank, t.external_id, settings)
    src = tmp_path / "old.pdf"
    src.write_bytes(PDF_BYTES)
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        r = await importer.import_invoice(
            s, settings, x, importer.doc_to_data(old_doc()), str(src), "admin:web"
        )
        matched = await auto_reconcile(s, x.id)
        await s.commit()
        # Two quote the invoice; the third ("unrelated") is still from the client, so it goes
        # to their account too and shows up as overpaid.
        assert [m.transfer.amount for m in matched] == [
            Decimal("700.00"),
            Decimal("500.00"),
            Decimal("90.00"),
        ]
        inv = await s.get(Invoice, r.invoice.id)
        assert inv.status == InvoiceStatus.PAID and inv.remaining == Decimal("-90.00")
        assert await auto_reconcile(s, x.id) == []  # nothing certain left


async def test_photo_becomes_pdf(db, settings, tmp_path) -> None:
    import base64

    png = tmp_path / "photo.png"
    png.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
    )
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        r = await importer.import_invoice(
            s, settings, x, importer.doc_to_data(old_doc(number="0000000099")), str(png), "a"
        )
        assert Path(r.invoice.pdf_path).read_bytes().startswith(b"%PDF")  # noqa: ASYNC240


# --- admin -----------------------------------------------------------------------------


@pytest.fixture
def web(settings: Settings, tmp_path) -> Iterator[tuple[TestClient, FakeParser, Session]]:  # noqa: ANN001
    s = settings.model_copy(
        update={
            "telegram_bot_token": None,
            "admin_password": SecretStr("pw-for-tests-123"),
            "session_secret": SecretStr("s"),
            "uploads_dir": tmp_path / "uploads",
            "poll_enabled": False,
            "reminders_enabled": False,
        }
    )
    app = create_app(s)
    parser = FakeParser()
    app.state.parser = parser
    engine = create_engine(s.database_url.replace("+aiosqlite", ""))
    with TestClient(app, follow_redirects=False) as c, Session(engine) as db:
        html = c.get("/admin/login").text
        token = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
        c.post("/admin/login", data={"csrf": token, "password": "pw-for-tests-123"})
        yield c, parser, db
    engine.dispose()


def _csrf(c: TestClient, url: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', c.get(url).text).group(1)


def test_admin_bulk_import(web) -> None:  # noqa: ANN001
    c, parser, db = web
    parser.doc_queue += [
        old_doc(),
        old_doc(number="0000000042", total="300", issuer=PartyDetails(name="Someone Else OOD")),
    ]
    x = db.scalar(select(Company.id).where(Company.code == "X"))
    token = _csrf(c, "/admin/invoices/import")
    files = [
        ("files", ("a.pdf", PDF_BYTES, "application/pdf")),
        ("files", ("b.pdf", PDF_BYTES, "application/pdf")),
        ("files", ("notes.txt", b"hello", "text/plain")),
    ]
    r = c.post("/admin/invoices/import", data={"csrf": token, "company_id": str(x)}, files=files)
    assert r.status_code == 303
    for _ in range(50):  # the reading runs in the background
        page = c.get("/admin/invoices/import").text
        if "reading…" not in page:
            break
        time.sleep(0.1)
    assert 'value="0000000041"' in page and "Someone Else OOD" in page
    rows = db.scalars(select(InvoiceImport).order_by(InvoiceImport.id)).all()
    assert [r.status.value for r in rows] == ["READY", "READY"]
    token = _csrf(c, "/admin/invoices/import")
    form = {"csrf": token, "pick": [str(rows[0].id)]}
    for k in importer.FIELDS:
        form[f"{k}_{rows[0].id}"] = rows[0].data.get(k, "")
    form[f"total_{rows[0].id}"] = "1250.00"  # corrected by hand
    r = c.post("/admin/invoices/import/confirm", data=form)
    assert r.status_code == 303
    flash = c.get("/admin/invoices/import").text
    assert "Imported 1 invoice(s)" in flash and "X 0000000042" in flash
    db.expire_all()
    inv = db.scalar(select(Invoice).where(Invoice.number == "0000000041"))
    assert inv.amount_gross == Decimal("1250.00") and inv.source == InvoiceSource.IMPORT
    r = c.post("/admin/invoices/import/confirm", data={"csrf": token, "discard": str(rows[1].id)})
    db.expire_all()
    assert db.get(InvoiceImport, rows[1].id).status.value == "SKIPPED"
    assert c.get(f"/i/{inv.public_token}").content == PDF_BYTES


# --- Telegram ----------------------------------------------------------------------------


async def test_telegram_import(harness: BotHarness, db) -> None:
    calls = await harness.send_raw("", document=("old.pdf", "application/pdf", PDF_BYTES))
    harness.parser.doc_queue.append(old_doc())
    calls = await harness.click(Doc(action="import").pack())
    [card] = [c for c in calls if isinstance(c, SendMessage) and "Import as a past" in c.text]
    assert "Number: <b>0000000041</b>" in card.text and "1200.00 EUR" in card.text
    calls = await harness.click(Doc(action="impok").pack())
    [done] = [c.text for c in calls if isinstance(c, SendMessage) and "Imported invoice" in c.text]
    assert "gets number <b>0000000042</b>" in done
    async with db.session() as s:
        inv = await s.scalar(select(Invoice).where(Invoice.number == "0000000041"))
        assert inv.status == InvoiceStatus.SENT
