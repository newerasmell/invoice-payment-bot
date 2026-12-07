"""Issued invoices can get a company's current look; their content stays as issued."""

from pathlib import Path

import pytest
from sqlalchemy import select

from app.db.models import AuditLog, Company, Counterparty, Invoice, InvoiceTemplate
from app.invoices import restyle as rs
from app.invoices import service as svc
from tests.conftest import CLIENT_DETAILS
from tests.test_import import web  # noqa: F401 - shared admin fixture
from tests.test_learning import _approve_new, _import


async def _client(db) -> int:  # noqa: ANN001
    async with db.session() as s:
        c = Counterparty(name="Client Ltd", **CLIENT_DETAILS)
        s.add(c)
        await s.commit()
        return c.id


async def _sheet_template(db) -> int:  # noqa: ANN001
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        t = InvoiceTemplate(
            company_id=x.id, name="NSOL look", layout="sheet", options={"subtitle": "Original"}
        )
        s.add(t)
        await s.commit()
        return t.id


async def test_restyle_changes_only_the_look_and_keeps_the_old_pdf(db, settings) -> None:  # noqa: ANN001
    number = await _approve_new(db, settings, await _client(db))
    tid = await _sheet_template(db)
    async with db.session() as s:
        inv = await s.scalar(select(Invoice).where(Invoice.number == number))
        before = dict(inv.snapshot)
        old_pdf = Path(inv.pdf_path).read_bytes()  # noqa: ASYNC240
        # the client's profile changes after issue: the invoice must keep the old data
        client = await s.get(Counterparty, inv.counterparty_id)
        client.name = "Renamed Ltd"
        await s.commit()
        b = await svc.load_bundle(s, inv.id)
        tpl = await rs.template_for(s, b.issuer, tid)
        await rs.restyle(s, settings, b, tpl, "admin:test")
        await s.commit()
        inv = await s.get(Invoice, inv.id)
        assert inv.number == number and inv.template_id == tid
        assert inv.snapshot["layout"] == "sheet"
        assert inv.snapshot["options"] == {"subtitle": "Original"}
        assert inv.snapshot["customer"] == before["customer"]
        assert inv.snapshot["supplier"] == before["supplier"]
        assert Path(inv.pdf_path).read_bytes() != old_pdf  # noqa: ASYNC240
        kept = list((Path(inv.pdf_path).parent / "previous").glob(f"{number}-*.pdf"))
        assert [p.read_bytes() for p in kept] == [old_pdf]
        log = await s.scalar(select(AuditLog).where(AuditLog.action == "invoice.restyled"))
        assert log.payload["layout"] == "sheet"


async def test_imported_invoices_and_drafts_are_not_restyled(db, settings, tmp_path) -> None:  # noqa: ANN001
    result = await _import(db, settings, tmp_path, "INV-2026-006", "2026-11-01")
    tid = await _sheet_template(db)
    async with db.session() as s:
        inv = await s.get(Invoice, result.invoice.id)
        b = await svc.load_bundle(s, inv.id)
        tpl = await rs.template_for(s, b.issuer, tid)
        with pytest.raises(rs.RestyleError, match="original PDF"):
            await rs.restyle(s, settings, b, tpl, "admin:test")
        x = await s.scalar(select(Company).where(Company.code == "X"))
        assert await rs.restyle_company(s, settings, x, tpl, "admin:test") == 0


async def test_restyle_all_issued_invoices_of_a_company(db, settings) -> None:  # noqa: ANN001
    cid = await _client(db)
    numbers = [await _approve_new(db, settings, cid) for _ in range(2)]
    tid = await _sheet_template(db)
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        tpl = await rs.template_for(s, x, tid)
        assert await rs.restyle_company(s, settings, x, tpl, "admin:test") == 2
        layouts = (await s.scalars(select(Invoice).where(Invoice.number.in_(numbers)))).all()
        assert {i.snapshot["layout"] for i in layouts} == {"sheet"}


def test_admin_update_look_buttons(web) -> None:  # noqa: ANN001, F811
    import asyncio
    import re
    from decimal import Decimal

    from sqlalchemy.orm import selectinload

    c, _, sdb = web
    x = sdb.scalar(select(Company).where(Company.code == "X"))
    client = Counterparty(name="Web Client Ltd", **CLIENT_DETAILS)
    tpl = InvoiceTemplate(company_id=x.id, name="NSOL look", layout="sheet", options={})
    sdb.add_all([client, tpl])
    sdb.commit()

    async def make() -> int:
        async with c.app.state.db.session() as s:
            co = await s.scalar(
                select(Company)
                .options(selectinload(Company.bank_accounts))
                .where(Company.code == "X")
            )
            inv = await svc.create_draft(
                s,
                c.app.state.settings,
                issuer=co,
                client=await s.get(Counterparty, client.id),
                lines=[svc.LineInput("Work", Decimal(1), Decimal(100))],
            )
            await s.commit()
            await svc.approve(s, c.app.state.settings, await svc.load_bundle(s, inv.id), 1001)
            return inv.id

    inv_id = c.portal.call(make) if getattr(c, "portal", None) else asyncio.run(make())
    page = c.get(f"/admin/invoices/{inv_id}").text
    assert "Update look" in page and "NSOL look" in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post(f"/admin/invoices/{inv_id}/restyle", data={"csrf": token, "template_id": tpl.id})
    assert r.status_code == 303
    sdb.expire_all()
    assert sdb.get(Invoice, inv_id).snapshot["layout"] == "sheet"
    assert c.get(f"/admin/invoices/{inv_id}/pdf").headers["cache-control"] == "no-store"
    company_page = c.get(f"/admin/companies/{x.id}").text
    assert "Update all issued invoices" in company_page
    r = c.post(f"/admin/companies/{x.id}/restyle", data={"csrf": token, "template_id": tpl.id})
    assert r.status_code == 303
