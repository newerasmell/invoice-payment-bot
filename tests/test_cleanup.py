from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.db.models import (
    AuditLog,
    Company,
    Counterparty,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
    PaymentMatch,
)
from app.invoices import cleanup
from app.invoices import service as svc
from tests.conftest import CLIENT_DETAILS


async def _issue(db, settings, amount: str = "100", client: str = "Client Ltd") -> Invoice:  # noqa: ANN001
    async with db.session() as s:
        x = await s.scalar(
            select(Company).options(selectinload(Company.bank_accounts)).where(Company.code == "X")
        )
        c = await s.scalar(select(Counterparty).where(Counterparty.name == client))
        if c is None:
            c = Counterparty(name=client, **CLIENT_DETAILS)
            s.add(c)
            await s.flush()
        inv = await svc.create_draft(
            s,
            settings,
            issuer=x,
            client=c,
            vat_rate=Decimal(0),
            lines=[svc.LineInput("Work", Decimal(1), Decimal(amount))],
        )
        await s.commit()
        await svc.approve(s, settings, await svc.load_bundle(s, inv.id), 1001)
        return inv


async def _next(db) -> int:  # noqa: ANN001
    async with db.session() as s:
        return (await s.scalar(select(Company).where(Company.code == "X"))).invoice_next_number


async def test_delete_unlinks_and_rolls_back_numbering(db, bank, settings, harness) -> None:
    a = await _issue(db, settings)
    b = await _issue(db, settings, "500", client="Other Client Ltd")
    c = await _issue(db, settings)
    await harness.send_raw(f'/dev_simulate_incoming X 200 "Other Client Ltd" {b.number}')
    assert await _next(db) == 4

    async with db.session() as s:  # not the latest number: a gap is left, payment unlinked
        done = await cleanup.delete_invoice(s, await s.get(Invoice, b.id), "admin:web")
        await s.commit()
    assert (done.label, done.unlinked_payments, done.numbering_rolled_back) == (
        "invoice 0000000002",
        1,
        False,
    )
    async with db.session() as s:
        m = await s.scalar(select(PaymentMatch))
        assert m.invoice_id is None and m.method.startswith("unlinked")
        assert await s.scalar(select(func.count(InvoiceLine.id))) == 2
    assert await _next(db) == 4

    async with db.session() as s:  # the latest number: the counter steps back
        done = await cleanup.delete_invoice(s, await s.get(Invoice, c.id), "admin:web")
        await s.commit()
    assert done.numbering_rolled_back and await _next(db) == 3

    async with db.session() as s:
        note = await svc.create_credit_note(
            s, await svc.load_bundle(s, a.id), reason="test", created_by=1001
        )
        await s.commit()
        await svc.approve(s, settings, await svc.load_bundle(s, note.id), 1001)
    async with db.session() as s:
        assert (await s.get(Invoice, a.id)).status == InvoiceStatus.CANCELLED
        with pytest.raises(cleanup.DeleteError, match="delete the credit note first"):
            await cleanup.delete_invoice(s, await s.get(Invoice, a.id), "admin:web")
        await cleanup.delete_invoice(s, await s.get(Invoice, note.id), "admin:web")
        await s.commit()
    async with db.session() as s:
        assert (await s.get(Invoice, a.id)).status == InvoiceStatus.APPROVED  # open again
        actions = (await s.scalars(select(AuditLog.action))).all()
        assert actions.count("invoice.deleted") == 3


async def test_clear_company(db, settings) -> None:
    a = await _issue(db, settings)
    await _issue(db, settings)
    async with db.session() as s:
        note = await svc.create_credit_note(
            s, await svc.load_bundle(s, a.id), reason="x", created_by=1001
        )
        await s.commit()
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        assert await cleanup.clear_company(s, x, 1043, "admin:web") == 3
        await s.commit()
    assert await _next(db) == 1043
    async with db.session() as s:
        assert await s.scalar(select(func.count(Invoice.id))) == 0
        assert note.id  # the draft credit note went first, so nothing blocked the clear
