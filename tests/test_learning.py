"""Numbering continues the imported series, our company as a client reuses its existing
profile, and a new draft learns from the previous invoice to the same client (2% fee)."""

from datetime import date
from decimal import Decimal

from aiogram.methods import SendDocument, SendMessage
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.bot.invoice_flow import Inv, Learn
from app.companies import counterparty_for_company
from app.db.models import Company, Counterparty, Invoice
from app.invoices import importer, learning, numbering
from app.invoices import service as svc
from app.llm.parser import DocumentRead, InvoiceDraft
from tests.conftest import CLIENT_DETAILS, BotHarness
from tests.test_import import CLIENT, PDF_BYTES, old_doc

YEAR = date.today().year


# --- numbering ----------------------------------------------------------------------------


def test_parse_and_format_series() -> None:
    s = numbering.parse("INV-2026-006", 2026)
    assert s == numbering.Series("INV-{year}-", 3, 6)
    assert numbering.format_number(s.prefix, s.digits, 7, 2026) == "INV-2026-007"
    assert numbering.parse("0000000041", 2026) == numbering.Series("", 10, 41)
    assert numbering.parse("no digits", 2026) is None


async def _import(db, settings, tmp_path, number: str, issued: str, **kw):  # noqa: ANN001, ANN003, ANN202
    src = tmp_path / f"{number}.pdf"
    src.write_bytes(PDF_BYTES)
    data = importer.doc_to_data(old_doc(number=number, issue_date=issued, **kw))
    async with db.session() as s:
        x = await s.scalar(
            select(Company).options(selectinload(Company.bank_accounts)).where(Company.code == "X")
        )
        result = await importer.import_invoice(s, settings, x, data, str(src), "admin:web")
        await s.commit()
        return result


async def _approve_new(db, settings, client_id: int) -> str:  # noqa: ANN001
    async with db.session() as s:
        x = await s.scalar(
            select(Company).options(selectinload(Company.bank_accounts)).where(Company.code == "X")
        )
        client = await s.get(Counterparty, client_id)
        inv = await svc.create_draft(
            s,
            settings,
            issuer=x,
            client=client,
            vat_rate=Decimal(0),
            lines=[svc.LineInput("Marketing", Decimal(1), Decimal("100"))],
        )
        await s.commit()
        await svc.approve(s, settings, await svc.load_bundle(s, inv.id), 1001)
        return (await s.get(Invoice, inv.id)).number


async def test_imports_set_the_series_and_numbering_continues(db, settings, tmp_path) -> None:  # noqa: ANN001
    for n in (4, 6, 5):  # out of order on purpose
        await _import(db, settings, tmp_path, f"INV-{YEAR}-{n:03d}", f"{YEAR}-0{n}-10")
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        assert (x.invoice_prefix, x.invoice_number_digits, x.invoice_next_number) == (
            "INV-{year}-",
            3,
            7,
        )
        client_id = (
            await s.scalar(select(Invoice).where(Invoice.number == f"INV-{YEAR}-006"))
        ).counterparty_id
    assert await _approve_new(db, settings, client_id) == f"INV-{YEAR}-007"
    assert await _approve_new(db, settings, client_id) == f"INV-{YEAR}-008"


async def test_company_page_proposes_the_series_when_we_already_issued(
    db, settings, tmp_path
) -> None:  # noqa: ANN001
    # One invoice of our own first (10-digit series), then the real ones are imported.
    async with db.session() as s:
        c = Counterparty(name="Client Ltd", **CLIENT_DETAILS)
        s.add(c)
        await s.commit()
        cid = c.id
    assert await _approve_new(db, settings, cid) == "0000000001"
    await _import(db, settings, tmp_path, f"INV-{YEAR}-006", date.today().isoformat())
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        assert x.invoice_prefix == ""  # not changed behind our back
        sug = await numbering.suggestion(s, x)
        assert sug.example == f"INV-{YEAR}-007" and sug.latest == f"INV-{YEAR}-006"
        numbering.apply(x, sug, "admin:t", s)
        await s.commit()
    assert await _approve_new(db, settings, cid) == f"INV-{YEAR}-007"


async def test_yearly_series_restarts_in_a_new_year(db, settings) -> None:  # noqa: ANN001
    async with db.session() as s:
        x = await s.scalar(select(Company).where(Company.code == "X"))
        x.invoice_prefix, x.invoice_number_digits = "INV-{year}-", 3
        x.invoice_next_number, x.invoice_number_year = 58, YEAR - 1
        c = Counterparty(name="Client Ltd", **CLIENT_DETAILS)
        s.add(c)
        await s.commit()
        cid = c.id
    assert await _approve_new(db, settings, cid) == f"INV-{YEAR}-001"


# --- our company as a client -----------------------------------------------------------------


async def test_our_company_as_client_reuses_the_imported_profile(db) -> None:  # noqa: ANN001
    async with db.session() as s:
        z = await s.scalar(select(Company).where(Company.code == "Z"))
        twin = Counterparty(
            name="Some other name",
            eik=z.eik,
            **{k: v for k, v in CLIENT_DETAILS.items() if k != "eik"},
        )
        s.add(twin)
        await s.flush()
        cp = await counterparty_for_company(s, z)
        assert cp.id == twin.id and cp.company_id == z.id
        assert len((await s.scalars(select(Counterparty))).all()) == 1


# --- learning from the previous invoice ---------------------------------------------------------


def _lines() -> list[learning.PastLine]:
    return [
        learning.PastLine(
            "Meta Advertising Spend\nAccess to Meta credit line",
            Decimal(1),
            Decimal("74488.00"),
            Decimal("74488.00"),
        ),
        learning.PastLine(
            "Service Fee (2%)\nCredit line intermediation fee",
            Decimal(1),
            Decimal("1489.76"),
            Decimal("1489.76"),
        ),
    ]


def test_detects_the_fee_and_builds_new_lines() -> None:
    fee, base, pct = learning.detect_fee(_lines())
    assert (
        pct == Decimal("2")
        and fee.description.startswith("Service Fee")
        and base.amount == Decimal("74488.00")
    )
    p = learning.Pattern(1, "INV-2026-006", _lines(), pct, fee, base)
    on_top = learning.lines_for(p, Decimal("120000"), "on_top")
    assert [ln.unit_price for ln in on_top] == [Decimal("120000.00"), Decimal("2400.00")]
    incl = learning.lines_for(p, Decimal("120000"), "included")
    assert sum(ln.unit_price for ln in incl) == Decimal("120000.00")
    assert incl[0].unit_price == Decimal("117647.06")
    # Unrelated lines are not taken for a fee.
    assert (
        learning.detect_fee(
            [_lines()[0], learning.PastLine("Hosting", Decimal(1), Decimal(37), Decimal(37))]
        )
        is None
    )


async def test_telegram_offers_the_previous_structure(
    harness: BotHarness, db, settings, tmp_path
) -> None:  # noqa: ANN001
    settings.max_invoice_amount = Decimal("1000000")  # one approver is enough here
    imported = await _import(
        db,
        settings,
        tmp_path,
        f"INV-{YEAR}-006",
        f"{YEAR}-11-12",
        total="75977.76",
    )
    client_id = imported.invoice.counterparty_id
    harness.parser.doc_queue.append(
        DocumentRead.model_validate(
            {
                "doc_type": "invoice",
                "recipient": CLIENT,
                "lines": [
                    {
                        "description": _lines()[0].description,
                        "quantity": "1",
                        "unit_price": "74488.00",
                        "amount": "74488.00",
                    },
                    {
                        "description": _lines()[1].description,
                        "quantity": "1",
                        "unit_price": "1489.76",
                        "amount": "1489.76",
                    },
                ],
                "vat_rate": "0",
                "notes": "Payment due within 10 days of invoice date.",
                "payment_terms_days": "10",
            }
        )
    )
    harness.parser.queue.append(
        InvoiceDraft.model_validate(
            {
                "intent": "invoice",
                "issuer_code": "X",
                "client_id": client_id,
                "lines": [{"description": "Marketing", "quantity": "1", "unit_price": "120000"}],
            }
        )
    )
    calls = await harness.send_raw("Invoice from X to Northwind for marketing 120k")
    texts = [c.text for c in calls if isinstance(c, SendMessage)]
    assert any("Reading your last invoice" in t for t in texts)
    [offer] = [c for c in calls if isinstance(c, SendMessage) and "Your last invoice" in c.text]
    assert "2% fee" in offer.text and "122,400.00" in offer.text
    data = [b.callback_data for row in offer.reply_markup.inline_keyboard for b in row]
    inv_id = int(data[0].split(":")[1])
    assert data == [
        Learn(inv=inv_id, mode=m).pack() for m in ("on_top", "included", "terms", "keep")
    ]

    calls = await harness.click(Learn(inv=inv_id, mode="on_top").pack())
    [preview] = [c for c in calls if isinstance(c, SendDocument)]
    assert "Updated like" in preview.caption
    async with db.session() as s:
        b = await svc.load_bundle(s, inv_id)
        assert [ln.amount for ln in sorted(b.invoice.lines, key=lambda x: x.position)] == [
            Decimal("120000.00"),
            Decimal("2400.00"),
        ]
        assert b.invoice.amount_gross == Decimal("122400.00")
        assert b.invoice.notes == "Payment due within 10 days of invoice date."
        assert (b.invoice.due_date - b.invoice.issue_date).days == 10
        prev = await s.get(Invoice, imported.invoice.id)
        assert prev.snapshot["original"]["lines"][1]["amount"] == "1489.76"  # cached: read once

    # Approving continues the imported numbering.
    calls = await harness.click(Inv(action="ap", id=inv_id).pack())
    [final] = [c for c in calls if isinstance(c, SendDocument)]
    assert final.document.filename == f"invoice-INV-{YEAR}-007.pdf"


def test_trade_layout_looks_like_the_original_invoices() -> None:
    from app.invoices.options import LAYOUTS, TemplateOptions
    from app.invoices.render import render_invoice_html
    from app.invoices.view import BankDetails, InvoiceView, Line, Party

    assert "trade" in LAYOUTS
    inv = InvoiceView(
        number="INV-2026-007",
        issue_date=date(2026, 12, 4),
        due_date=date(2026, 12, 14),
        supplier=Party(name="Trade Peak Limited", eik="15596647", country="England & Wales"),
        customer=Party(name="NOVE SOLIDA LTD", eik="11578879"),
        lines=[
            Line(
                "Meta Advertising Spend\nAccess to Meta credit line", Decimal(1), Decimal("120000")
            ),
            Line("Service Fee (2%)\nCredit line intermediation fee", Decimal(1), Decimal("2400")),
        ],
        currency="EUR",
        vat_rate=Decimal(0),
        bank=BankDetails(iban="BG58PATC40022337563660", bic="PATCGB2L", bank_name="Paynetics"),
        notes="Payment due within 10 days of invoice date.",
    )
    html = render_invoice_html(inv, "trade", TemplateOptions(font="Arial"))
    assert "Service Fee %:" in html and "2.0%" in html
    assert "Payment Terms (days):" in html and ">10<" in html
    assert "TOTAL DUE:" in html and "EUR 122,400.00" in html
    assert "INV-2026-007 / NOVE SOLIDA LTD" in html


async def test_after_deleting_the_wrong_number_approval_continues_the_series(
    db, settings, tmp_path
) -> None:  # noqa: ANN001
    from app.invoices.cleanup import delete_invoice

    async with db.session() as s:
        c = Counterparty(name="Client Ltd", **CLIENT_DETAILS)
        s.add(c)
        await s.commit()
        cid = c.id
    wrong = await _approve_new(db, settings, cid)  # issued before the real ones were imported
    assert wrong == "0000000001"
    await _import(db, settings, tmp_path, f"INV-{YEAR}-006", date.today().isoformat())
    async with db.session() as s:
        inv = await s.scalar(select(Invoice).where(Invoice.number == wrong))
        await delete_invoice(s, inv, "admin:t")
        await s.commit()
    # Nothing of our own is left: approving continues the imported series by itself.
    assert await _approve_new(db, settings, cid) == f"INV-{YEAR}-007"


async def test_continue_numbering_button_on_the_draft(
    harness: BotHarness, db, settings, tmp_path
) -> None:  # noqa: ANN001
    async with db.session() as s:
        c = Counterparty(name="Client Ltd", **CLIENT_DETAILS)
        s.add(c)
        await s.commit()
        cid = c.id
    assert await _approve_new(db, settings, cid) == "0000000001"
    await _import(db, settings, tmp_path, f"INV-{YEAR}-006", date.today().isoformat())
    harness.parser.queue.append(
        InvoiceDraft.model_validate(
            {
                "intent": "invoice",
                "issuer_code": "X",
                "client_id": cid,
                "lines": [{"description": "Work", "quantity": "1", "unit_price": "100"}],
            }
        )
    )
    calls = await harness.send_raw("Invoice from X to Client Ltd 100")
    [preview] = [c for c in calls if isinstance(c, SendDocument)]
    assert f"INV-{YEAR}-006" in preview.caption
    data = [b.callback_data for row in preview.reply_markup.inline_keyboard for b in row]
    inv_id = int(data[0].rsplit(":", 1)[1])
    assert Inv(action="nb", id=inv_id).pack() in data
    calls = await harness.click(Inv(action="nb", id=inv_id).pack())
    [again] = [c for c in calls if isinstance(c, SendDocument)]
    assert "Numbering:" not in (again.caption or "")
    calls = await harness.click(Inv(action="ap", id=inv_id).pack())
    [final] = [c for c in calls if isinstance(c, SendDocument)]
    assert final.document.filename == f"invoice-INV-{YEAR}-007.pdf"


def test_country_from_address() -> None:
    assert learning.country_from_address("London, England, EC2A 4NE") == "United Kingdom"
    assert learning.country_from_address("Sofia", "Bulgaria") == "Bulgaria"
    assert learning.country_from_address("Berlin") is None


async def test_missing_client_details_come_from_the_last_invoice(
    harness: BotHarness, db, settings, tmp_path
) -> None:  # noqa: ANN001
    imported = await _import(db, settings, tmp_path, "00000000015", f"{YEAR}-11-12")
    async with db.session() as s:
        client = await s.get(Counterparty, imported.invoice.counterparty_id)
        client.country = None  # the import did not catch it
        client.city = "London, EC2A 4NE"
        await s.commit()
        cid = client.id
    harness.parser.doc_queue.append(
        DocumentRead.model_validate(
            {
                "doc_type": "invoice",
                "recipient": {**CLIENT.model_dump(), "country": "England & Wales"},
            }
        )
    )
    harness.parser.queue.append(
        InvoiceDraft.model_validate(
            {
                "intent": "invoice",
                "issuer_code": "X",
                "client_id": cid,
                "lines": [{"description": "Work", "quantity": "1", "unit_price": "31800"}],
            }
        )
    )
    calls = await harness.send_raw("issue invoice from X to Northwind for 31 800")
    texts = [c.text for c in calls if isinstance(c, SendMessage)]
    assert any("Took country from invoice 00000000015" in t for t in texts), texts
    assert not any("I still need" in t for t in texts)
    assert [c for c in calls if isinstance(c, SendDocument)]  # straight to the draft
    async with db.session() as s:
        assert (await s.get(Counterparty, cid)).country == "England & Wales"


def _invoice_16() -> list[learning.PastLine]:
    return [
        learning.PastLine("Advertising Strategy", Decimal(1), Decimal("6000"), Decimal("6000")),
        learning.PastLine("Graphic Design Package", Decimal(3), Decimal("3500"), Decimal("10500")),
        learning.PastLine("Setup Fee", Decimal(2), Decimal("5500"), Decimal("11000")),
        learning.PastLine("Marketing Services", Decimal(5), Decimal("4800"), Decimal("24000")),
    ]


def _total(lines: list[svc.LineInput]) -> Decimal:
    return sum(
        ((li.quantity * li.unit_price).quantize(Decimal("0.01")) for li in lines), Decimal(0)
    )


def test_split_keeps_the_wording_the_quantities_and_the_total() -> None:
    lines = _invoice_16()
    assert learning.detect_fee(lines) is None
    p = learning.Pattern(1, "00000000016", lines, base_line=lines[-1])
    new = learning.lines_for(p, Decimal("71600"), "split")
    assert [ln.description for ln in new] == [ln.description for ln in lines]
    assert [ln.quantity for ln in new] == [1, 3, 2, 5]
    assert _total(new) == Decimal("71600.00")
    # every unit price grows by the same factor (71,600 / 51,500), rounded to whole euros
    assert [ln.unit_price for ln in new] == [8343, 4866, 7647, 6673]
    for old, ln in zip(lines, new, strict=True):
        assert abs(ln.unit_price - old.unit_price * Decimal(71600) / Decimal(51500)) < 2
    # cents of the total go on the line of quantity 1, the others stay whole
    odd = learning.split_keeping_quantities(Decimal("71600.50"), lines)
    assert _total(odd) == Decimal("71600.50") and odd[0].unit_price == Decimal("8343.50")
    # small prices are not rounded to whole euros
    small = learning.split_keeping_quantities(Decimal("999"), lines)
    assert _total(small) == Decimal("999.00") and small[1].unit_price == Decimal("67.89")
    from app.bot import texts

    assert "Same 4 lines" in texts.btn_split(4)
    assert "3 × 3,500.00 = 10,500.00" in learning.offer_text(p, "LOOPLYX LTD", Decimal(1), "EUR")


def test_split_when_the_cents_cant_fit_the_quantities() -> None:
    lines = [
        learning.PastLine("A", Decimal(2), Decimal("50"), Decimal("100")),
        learning.PastLine("B", Decimal(4), Decimal("25"), Decimal("100")),
    ]
    new = learning.split_keeping_quantities(Decimal("100.01"), lines)  # odd cents, even qty
    assert _total(new) == Decimal("100.01")


def test_edited_split_from_claude_is_redone_exactly() -> None:
    past = _invoice_16()
    # what Claude returned: right wording, quantities 1, shares rounded loosely
    claude = [
        svc.LineInput("Advertising Strategy", Decimal(1), Decimal("8341.75")),
        svc.LineInput("Graphic Design Package", Decimal(1), Decimal("14598.06")),
        svc.LineInput("Setup Fee", Decimal(1), Decimal("15293.20")),
        svc.LineInput("Marketing Services", Decimal(1), Decimal("33366.99")),
    ]
    fixed = learning.respread(claude, past)
    assert fixed is not None and [li.quantity for li in fixed] == [1, 3, 2, 5]
    assert _total(fixed) == Decimal("71600.00")
    # the operator's own amounts are left alone
    own = [*claude[:3], svc.LineInput("Marketing Services", Decimal(1), Decimal("1000"))]
    assert learning.respread(own, past) is None


def test_sheet_layout_looks_like_nsol_original() -> None:
    from app.invoices.options import LAYOUTS, TemplateOptions
    from app.invoices.render import render_invoice_html
    from app.invoices.view import BankDetails, InvoiceView, Line, Party

    assert "sheet" in LAYOUTS
    inv = InvoiceView(
        number="00000000014",
        issue_date=date(2026, 10, 16),
        due_date=None,
        supplier=Party(name="NOVE SOLIDA LTD", eik="11578879", city="Harrow"),
        customer=Party(name="LOOPLYX LTD", eik="16591090"),
        lines=[Line("Marketing Services", Decimal(1), Decimal("11000"))],
        currency="EUR",
        vat_rate=Decimal(0),
        bank=BankDetails(iban="BG41PATC40022397081420", bic="PATCGB2L", bank_name="Paynetics"),
    )
    html = render_invoice_html(inv, "sheet", TemplateOptions(font="Arial", subtitle="Original"))
    for text in ("Bill from", "Bill to", "Business ID:", "Original", "TOTAL", "€11,000.00"):
        assert text in html
    assert "Thank you for your business!" in html
    assert "BG41PATC40022397081420" in html


def test_sheet_layout_stays_on_one_page_with_notes() -> None:
    """Invoice 00000000017 split onto two pages: the no-VAT note, a two-line address and a
    note repeating the band pushed the "Thank you" band over. Filler rows now give way."""
    from app.invoices.options import TemplateOptions
    from app.invoices.pdf import _fetcher, _weasyprint
    from app.invoices.render import render_invoice_html
    from app.invoices.view import BankDetails, InvoiceView, Line, Party

    inv = InvoiceView(
        number="00000000017",
        issue_date=date(2026, 12, 7),
        due_date=None,
        supplier=Party(
            name="NOVE SOLIDA LTD",
            manager="Gyukay Shaban",
            eik="11578879",
            city="Harrow",
            country="United Kingdom",
            address="89b Palmerston Road, Harrow, England, HA3 7RH",
        ),
        customer=Party(
            name="BRIGHTFOX TRADING LIMITED",
            manager="Virzhiniya Dencheva Disheva",
            eik="15510565",
            city="London, England, EC2A 4NE",
            address="86-90 Paul Street",
        ),
        lines=[Line("Marketing Services", Decimal(1), Decimal("31800"))],
        currency="EUR",
        vat_rate=Decimal(0),
        bank=BankDetails(iban="BG41PATC40022397081420", bic="PATCGB2L", bank_name="Paynetics"),
        notes="Thank you for your business!",
        no_vat_note="Reason for the absence of VAT: The delivery is not a subject of VAT taxation",
    )
    options = TemplateOptions(
        font="Arial", subtitle="Original", show_amount_in_words=False, show_due_date=False
    )
    html = render_invoice_html(inv, "sheet", options)
    assert html.count("Thank you for your business!") == 1  # the note isn't printed twice
    doc = _weasyprint().HTML(string=html, url_fetcher=_fetcher()).render()
    assert len(doc.pages) == 1
