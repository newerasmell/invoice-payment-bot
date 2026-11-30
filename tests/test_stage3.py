"""Stage 3: backups, bank alarm, accountant export, payments to make, invoices and recurring
invoices in the browser."""

import gzip
import io
import re
import sqlite3
import zipfile
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app import backups as bk
from app import exports
from app.bank import health
from app.db.models import (
    Company,
    Counterparty,
    Invoice,
    InvoiceStatus,
    PaymentInstruction,
    RecurringInvoice,
)
from app.invoices import recurring as rec
from app.invoices import service as svc
from tests.conftest import CLIENT_DETAILS
from tests.test_accounts import _invoices
from tests.test_import import web  # noqa: F401 - shared admin fixture


def _csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


# --- backups ---------------------------------------------------------------------------------


async def test_backup_is_a_readable_copy_and_old_ones_are_pruned(db, settings, tmp_path) -> None:  # noqa: ANN001
    s = settings.model_copy(update={"backup_dir": tmp_path / "bk", "backup_keep": 2})
    from datetime import UTC, datetime, timedelta

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    names = [bk.make_backup_sync(s, t0 + timedelta(days=i)).name for i in range(3)]
    kept = [b.name for b in bk.list_backups(s)]
    assert kept == names[:0:-1]  # newest first, the oldest pruned
    raw = gzip.decompress(bk.list_backups(s)[0].path.read_bytes())
    copy = tmp_path / "copy.db"
    copy.write_bytes(raw)
    con = sqlite3.connect(copy)
    assert con.execute("select count(*) from companies").fetchone()[0] == 3
    con.close()
    assert bk.find(s, "../app.db") is None and bk.find(s, kept[0]) is not None


# --- bank alarm ------------------------------------------------------------------------------


class _Bot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat: int, text: str, **_: object) -> None:
        self.sent.append((chat, text))


async def test_bank_alarm_once_after_three_failures_then_recovery(db) -> None:  # noqa: ANN001
    state = health.BankHealth()
    assert state.record_error("X", "401 Unauthenticated") is None
    assert state.record_error("X", "401 Unauthenticated") is None
    assert state.record_error("X", "401 Unauthenticated") == "down"
    assert state.record_error("X", "401 Unauthenticated") is None  # no repeat
    assert state.record_ok("X") == "recovered"
    assert state.record_ok("X") is None

    health.STATE.companies.clear()
    for _ in range(3):
        change = health.STATE.record_error("X", "boom")
    bot = _Bot()
    from app.db.models import AllowedUser, UserRole

    async with db.session() as s:
        s.add(AllowedUser(telegram_id=555, role=UserRole.APPROVER))
        s.add(AllowedUser(telegram_id=556, role=UserRole.OPERATOR))
        await s.commit()
    assert await health.notify(bot, db, [("X", change)]) >= 1
    assert all(chat != 556 for chat, _ in bot.sent)
    assert any("failing" in text and "X" in text for _, text in bot.sent)
    health.STATE.companies.clear()


# --- accountant export -----------------------------------------------------------------------


async def test_month_package_has_pdfs_and_csvs(db, settings) -> None:  # noqa: ANN001
    invs = await _invoices(db, settings, ["1000", "250"], client="=HYPERLINK Ltd")
    async with db.session() as s:
        for inv in invs:
            (await s.get(Invoice, inv.id)).issue_date = date(2026, 6, 10)
        await s.commit()
        data, counts = await exports.month_package(s, 2026, 6)
    assert counts["invoices"] == 2 and counts["pdf_missing"] == 0
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    assert sum(n.startswith("invoices/X/") and n.endswith(".pdf") for n in names) == 2
    csv = z.read("invoices.csv").decode("utf-8-sig")
    assert "'=HYPERLINK Ltd" in csv and "1000.00" in csv  # formula neutralised, numbers kept
    assert {"bank.csv", "payments-to-make.csv", "README.txt"} <= set(names)
    async with db.session() as s:
        empty, c2 = await exports.month_package(s, 2026, 7)
    assert c2["invoices"] == 0


# --- recurring -------------------------------------------------------------------------------


def test_schedule_dates_and_placeholders() -> None:
    assert rec.add_months(date(2026, 1, 31), 1, 31) == date(2026, 2, 28)
    assert rec.add_months(date(2026, 11, 15), 3, 15) == date(2027, 2, 15)
    assert rec.first_date(date(2026, 11, 30), 1) == date(2026, 12, 1)
    assert rec.first_date(date(2026, 11, 1), 1) == date(2026, 11, 1)
    on = date(2026, 11, 1)
    assert rec.fill("Retainer {month}", on, 1) == "Retainer November 2026"
    assert rec.fill("Support {period}", on, 3) == "Support Q4 2026"
    assert rec.fill("Licence {period}", on, 12) == "Licence 2026"


async def test_run_due_creates_one_draft_and_moves_on(db, settings) -> None:  # noqa: ANN001
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        c = Counterparty(name="Monthly Client Ltd", **CLIENT_DETAILS)
        s.add(c)
        await s.flush()
        r = RecurringInvoice(
            issuer_id=x.id,
            counterparty_id=c.id,
            currency="EUR",
            vat_rate=Decimal("20"),
            lines=[
                {
                    "description": "Retainer {month}",
                    "quantity": "1",
                    "unit_price": "500",
                    "unit": "",
                }
            ],
            every_months=1,
            day_of_month=5,
            next_date=date(2026, 9, 5),
        )
        s.add(r)
        await s.commit()
        rid = r.id
    created = await rec.run_due(db, settings, None, today=date(2026, 11, 20))
    assert len(created) == 1  # three missed months: one draft, not three
    async with db.session() as s:
        r = await s.get(RecurringInvoice, rid)
        assert r.next_date == date(2026, 12, 5) and r.last_invoice_id == created[0]
        b = await svc.load_bundle(s, created[0])
        assert b.invoice.status == InvoiceStatus.DRAFT and b.invoice.amount_gross == Decimal(
            "600.00"
        )
        assert b.invoice.lines[0].description == "Retainer September 2026"
    assert await rec.run_due(db, settings, None, today=date(2026, 11, 20)) == []


# --- pages -----------------------------------------------------------------------------------


def test_web_invoice_recurring_payables_export_backups(web) -> None:  # noqa: ANN001, F811
    c, _, sdb = web
    client = Counterparty(name="Web Client Ltd", **CLIENT_DETAILS)
    sdb.add(client)
    sdb.commit()
    x = sdb.scalar(select(Company).where(Company.code == "X"))
    page = c.get("/admin/invoices/new")
    assert page.status_code == 200
    token = _csrf(page.text)
    form = {
        "csrf": token,
        "issuer_id": str(x.id),
        "client_id": str(client.id),
        "currency": "EUR",
        "vat_rate": "20",
        "line_description": ["Design work", "Hosting"],
        "line_quantity": ["10", "1"],
        "line_unit": ["h", ""],
        "line_price": ["50", "20"],
    }
    bad = c.post("/admin/invoices/new", data={**form, "line_price": ["abc", "20"]})
    assert bad.status_code == 422 and "must be numbers" in bad.text
    r = c.post("/admin/invoices/new", data=form)
    assert r.status_code == 303
    inv_id = int(r.headers["location"].rsplit("/", 1)[1])
    sdb.expire_all()
    inv = sdb.get(Invoice, inv_id)
    assert inv.status == InvoiceStatus.DRAFT and inv.amount_net == Decimal("520.00")
    assert inv.amount_gross == Decimal("624.00")
    assert c.get(f"/admin/invoices/{inv_id}").status_code == 200
    edit = c.get(f"/admin/invoices/{inv_id}/edit")
    assert "Design work" in edit.text
    r = c.post(f"/admin/invoices/{inv_id}/edit", data={**form, "line_quantity": ["2", "1"]})
    assert r.status_code == 303
    sdb.expire_all()
    assert sdb.get(Invoice, inv_id).amount_net == Decimal("120.00")
    # No bot in tests: approval can't be requested, nothing breaks.
    r = c.post(f"/admin/invoices/{inv_id}/request-approval", data={"csrf": token})
    assert r.status_code == 303

    r = c.post(
        "/admin/recurring/new",
        data={**form, "every_months": "3", "day_of_month": "1", "enabled": "on", "next_date": ""},
    )
    assert r.status_code == 303
    item = sdb.scalar(select(RecurringInvoice))
    assert item.every_months == 3 and item.next_date.day == 1 and len(item.lines) == 2
    assert "Web Client Ltd" in c.get("/admin/recurring").text
    r = c.post(f"/admin/recurring/{item.id}/run", data={"csrf": token})
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/invoices/")

    sdb.add(
        PaymentInstruction(
            from_company_id=x.id,
            to_iban="BG80BNBG96611020345678",
            to_name="Supplier OOD",
            amount=Decimal("99.00"),
            currency="EUR",
            reference="INV 5",
        )
    )
    sdb.commit()
    pay = c.get("/admin/payables")
    assert pay.status_code == 200 and "Supplier OOD" in pay.text
    pi = sdb.scalar(select(PaymentInstruction))
    c.post(f"/admin/payables/{pi.id}/cancel", data={"csrf": token})
    sdb.expire_all()
    assert sdb.get(PaymentInstruction, pi.id).status.value == "CANCELLED"

    assert c.get("/admin/export").status_code == 200
    z = c.get(f"/admin/export.zip?month={date.today():%Y-%m}")
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    assert c.get("/admin/export.zip?month=bad").status_code == 400

    assert c.get("/admin/backups").status_code == 200
    r = c.post("/admin/backups", data={"csrf": token})
    assert r.status_code == 303
    listing = c.get("/admin/backups").text
    name = re.search(r"ledgerhand-[0-9-]+\.db\.gz", listing).group(0)
    dl = c.get(f"/admin/backups/{name}")
    assert dl.status_code == 200 and dl.content[:2] == b"\x1f\x8b"
    assert c.get("/admin/backups/..%2Fapp.db").status_code == 404
