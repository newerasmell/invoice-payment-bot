"""Note presets: offered on drafts in Telegram (📝 Note) and in the web invoice form."""

from decimal import Decimal

from aiogram.methods import SendDocument, SendMessage
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.bot.invoice_flow import Inv, NoteP
from app.db.models import Company, Counterparty, Invoice, NotePreset
from app.invoices import service as svc
from tests.conftest import CLIENT_DETAILS, BotHarness
from tests.test_import import web  # noqa: F401 - shared admin fixture


async def _draft(db, settings) -> tuple[int, dict[str, int]]:  # noqa: ANN001
    async with db.session() as s:
        cos = {
            c.code: c
            for c in (
                await s.scalars(select(Company).options(selectinload(Company.bank_accounts)))
            ).all()
        }
        client = Counterparty(name="Note Client Ltd", **CLIENT_DETAILS)
        s.add(client)
        presets = [
            NotePreset(title="Reverse charge", text="Reverse charge, art. 196 VAT Directive"),
            NotePreset(title="Only X", text="X-only note", company_id=cos["X"].id),
            NotePreset(title="Only Z", text="Z-only note", company_id=cos["Z"].id),
        ]
        s.add_all(presets)
        await s.flush()
        inv = await svc.create_draft(
            s,
            settings,
            issuer=cos["X"],
            client=client,
            lines=[svc.LineInput("Work", Decimal(1), Decimal(100))],
            vat_rate=Decimal(0),
        )
        await s.commit()
        return inv.id, {p.title: p.id for p in presets}


def test_add_note_never_twice() -> None:
    assert svc.add_note(None, " A ") == "A"
    assert svc.add_note("Own text", "A") == "Own text\nA"
    assert svc.add_note("Own text\nA", "A") == "Own text\nA"


async def test_telegram_note_button(harness: BotHarness, db, settings) -> None:  # noqa: ANN001
    inv_id, ids = await _draft(db, settings)
    calls = await harness.click(Inv(action="nt", id=inv_id).pack())
    [menu] = [c for c in calls if isinstance(c, SendMessage)]
    labels = [b.text for row in menu.reply_markup.inline_keyboard for b in row]
    assert labels == ["Only X", "Reverse charge"]  # Z's note is not offered for X

    calls = await harness.click(NoteP(inv=inv_id, preset=ids["Reverse charge"]).pack())
    assert [c for c in calls if isinstance(c, SendDocument)]  # the draft again, with the note
    await harness.click(NoteP(inv=inv_id, preset=ids["Reverse charge"]).pack())
    await harness.click(NoteP(inv=inv_id, preset=ids["Only Z"]).pack())  # refused
    async with db.session() as s:
        assert (await s.get(Invoice, inv_id)).notes == "Reverse charge, art. 196 VAT Directive"

    calls = await harness.click(Inv(action="nt", id=inv_id).pack())
    [menu] = [c for c in calls if isinstance(c, SendMessage)]
    assert "✖ Remove the note" in [b.text for row in menu.reply_markup.inline_keyboard for b in row]
    await harness.click(NoteP(inv=inv_id, preset=0).pack())
    async with db.session() as s:
        assert (await s.get(Invoice, inv_id)).notes is None


def test_web_form_offers_presets(web) -> None:  # noqa: ANN001, F811
    c, _, sdb = web
    sdb.add(NotePreset(title="Payment in 7 days", text="Please pay within 7 days."))
    sdb.commit()
    html = c.get("/admin/invoices/new").text
    assert 'id="f-preset"' in html and "Payment in 7 days" in html
    assert 'data-text="Please pay within 7 days."' in html
    assert "Payment in 7 days" in c.get("/admin/recurring/new").text
