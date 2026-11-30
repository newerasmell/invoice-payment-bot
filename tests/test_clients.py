"""Clients: delete (only without issued invoices), archive, merge duplicates, statement of
account; the Home page and the ⌘K search."""

import re
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app import clients as cl
from app import statement as stm
from app.db.models import (
    AuditLog,
    BankTransfer,
    Counterparty,
    Invoice,
    InvoiceRequest,
    PaymentMatch,
    TransferDirection,
)
from app.payments import sync as psync
from app.payments.accounts import AccountKey, load_account
from tests.conftest import CLIENT_DETAILS
from tests.test_accounts import _invoices
from tests.test_import import web  # noqa: F401 - shared admin fixture


async def _pay(db, bank, settings, amount: str, payer: str, ref: str) -> None:  # noqa: ANN001
    t = await bank.simulate(
        direction=TransferDirection.INCOMING,
        account="41411111111",
        account_holder="Company X Ltd",
        amount=Decimal(amount),
        currency="EUR",
        counterparty_name=payer,
        reference=ref,
    )
    await psync.sync_one(db, bank, t.external_id, settings)


async def test_merge_moves_everything_and_recalculates(db, bank, settings) -> None:  # noqa: ANN001
    keep = await _invoices(db, settings, ["1000"], client="Acme Ltd")
    dup = await _invoices(db, settings, ["500"], client="ACME LTD.")
    async with db.session() as s:
        s.add(
            InvoiceRequest(
                counterparty_id=dup[0].counterparty_id, company_id=1, currency="EUR", lines=[]
            )
        )
        d = await s.get(Counterparty, dup[0].counterparty_id)
        d.iban, d.email = "BG80BNBG96611020345678", "ap@acme.example"
        k = await s.get(Counterparty, keep[0].counterparty_id)
        k.email = None
        await s.commit()
    # 500 paid quoting the duplicate's invoice: it pays that invoice before the merge.
    await _pay(db, bank, settings, "500", "ACME LTD.", dup[0].number)
    async with db.session() as s:
        assert (await s.get(Invoice, dup[0].id)).status.value == "PAID"

    async with db.session() as s:
        pairs = await cl.duplicates(s)
        assert [(a.id, b.id) for a, b in pairs] == [
            (keep[0].counterparty_id, dup[0].counterparty_id)
        ]
        source = await s.get(Counterparty, dup[0].counterparty_id)
        target = await s.get(Counterparty, keep[0].counterparty_id)
        result = await cl.merge_clients(s, source, target, "admin:t@x")
        await s.commit()
        assert result["invoices"] == 1 and result["requests"] == 1

    async with db.session() as s:
        assert await s.get(Counterparty, dup[0].counterparty_id) is None
        target = await s.get(Counterparty, keep[0].counterparty_id)
        assert target.email == "ap@acme.example" and target.iban == "BG80BNBG96611020345678"
        invs = (await s.scalars(select(Invoice).where(Invoice.counterparty_id == target.id))).all()
        assert len(invs) == 2
        acc = await load_account(s, AccountKey.of(invs[0]))
        # One account now: 1,500 invoiced, 500 received, applied to the oldest invoice.
        assert acc.invoiced == Decimal("1500.00") and acc.received == Decimal("500.00")
        assert acc.balance == Decimal("1000.00")
        paid = {i.number: (i.status.value, i.paid) for i in acc.invoices}
        assert paid[keep[0].number][1] == Decimal("500.00")
        assert paid[dup[0].number] == ("APPROVED", Decimal("0.00"))
        req = await s.scalar(select(InvoiceRequest))
        assert req.counterparty_id == target.id
        assert await s.scalar(select(AuditLog).where(AuditLog.action == "client.merged"))


async def test_merge_refuses_two_of_our_companies(db) -> None:  # noqa: ANN001
    async with db.session() as s:
        a = Counterparty(name="X as client", company_id=1)
        b = Counterparty(name="Z as client", company_id=2)
        s.add_all([a, b])
        await s.flush()
        with pytest.raises(cl.ClientError):
            await cl.merge_clients(s, a, b, "t")
        with pytest.raises(cl.ClientError):
            await cl.merge_clients(s, a, a, "t")


async def test_delete_only_without_issued_invoices(db, settings) -> None:  # noqa: ANN001
    invs = await _invoices(db, settings, ["100"], client="Has Invoices Ltd")
    async with db.session() as s:
        c = await s.get(Counterparty, invs[0].counterparty_id)
        assert not (await cl.usage(s, c.id)).deletable
        with pytest.raises(cl.ClientError, match="issued invoice"):
            await cl.delete_client(s, c, "t")

        empty = Counterparty(name="Typo Client", **CLIENT_DETAILS)
        s.add(empty)
        await s.flush()
        s.add(InvoiceRequest(counterparty_id=empty.id, company_id=1, currency="EUR", lines=[]))
        await s.flush()
        assert (await cl.usage(s, empty.id)).deletable
        await cl.delete_client(s, empty, "t")
        await s.commit()
        assert await s.get(Counterparty, empty.id) is None
        assert await s.scalar(select(InvoiceRequest)) is None


async def test_statement_opening_turnover_closing(db, bank, settings) -> None:  # noqa: ANN001
    invs = await _invoices(db, settings, ["1000", "2000", "500"], client="Statement Ltd")
    async with db.session() as s:
        days = (date(2025, 12, 10), date(2026, 2, 1), date(2026, 3, 5))
        for inv, day in zip(invs, days, strict=True):
            (await s.get(Invoice, inv.id)).issue_date = day
        await s.commit()
    await _pay(db, bank, settings, "1500", "Statement Ltd", invs[0].number)
    async with db.session() as s:
        bt = await s.scalar(select(BankTransfer))
        bt.booked_at = bt.booked_at.replace(year=2026, month=2, day=15)
        await s.commit()
        st = await stm.build(
            s,
            invs[0].issuer_id,
            invs[0].counterparty_id,
            "EUR",
            date(2026, 1, 1),
            date(2026, 2, 28),
        )
    assert st.opening == Decimal("1000.00")  # the December invoice
    assert [(x.kind, x.debit, x.credit) for x in st.lines] == [
        ("invoice", Decimal("2000.00"), Decimal("0.00")),
        ("payment", Decimal("0.00"), Decimal("1500.00")),
    ]
    assert st.closing == Decimal("1500.00") and st.lines[-1].balance == st.closing
    async with db.session() as s:
        whole = await stm.build(
            s,
            invs[0].issuer_id,
            invs[0].counterparty_id,
            "EUR",
            date(2025, 1, 1),
            date(2026, 12, 31),
        )
        assert whole.opening == 0 and whole.closing == Decimal("2000.00")
        match = await s.scalar(select(PaymentMatch))
        assert match.invoice_id is not None


def _csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_home_search_client_page_and_delete(web) -> None:  # noqa: ANN001, F811
    c, _, sdb = web
    home = c.get("/admin")
    assert home.status_code == 200 and "Needs attention" in home.text
    assert "Company X Ltd" in home.text and "admin.js?v=" in home.text

    typo = Counterparty(
        name="Delete Me Ltd", eik="999", **{k: v for k, v in CLIENT_DETAILS.items() if k != "eik"}
    )
    sdb.add(typo)
    sdb.commit()
    typo_id = typo.id
    found = c.get("/admin/search?q=delete").json()
    assert found["groups"][0]["title"] == "Clients"
    assert found["groups"][0]["items"][0]["url"] == f"/admin/clients/{typo.id}"
    assert c.get("/admin/search?q=x").json() == {"groups": []}

    page = c.get(f"/admin/clients/{typo.id}")
    assert page.status_code == 200 and "Delete permanently" in page.text
    for tab in ("invoices", "payments", "statement"):
        assert c.get(f"/admin/clients/{typo.id}?tab={tab}").status_code == 200
    token = _csrf(page.text)
    bad = c.post(f"/admin/clients/{typo.id}/delete", data={"csrf": token, "confirm": "nope"})
    assert bad.status_code == 422 and "Type the client" in bad.text
    r = c.post(f"/admin/clients/{typo.id}/delete", data={"csrf": token, "confirm": "Delete Me Ltd"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/clients"
    sdb.expire_all()
    assert sdb.get(Counterparty, typo_id) is None

    arch = Counterparty(name="Old Client Ltd", **CLIENT_DETAILS)
    sdb.add(arch)
    sdb.commit()
    c.post(f"/admin/clients/{arch.id}/archive", data={"csrf": token})
    sdb.expire_all()
    assert sdb.get(Counterparty, arch.id).archived is True
    assert "Old Client Ltd" not in c.get("/admin/clients").text
    assert "Old Client Ltd" in c.get("/admin/clients?show=archived").text
    assert c.get("/admin/companies").status_code == 200
    assert c.get("/admin/invoices?status=DRAFT").status_code == 200
