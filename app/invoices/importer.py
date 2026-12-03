"""Import invoices we issued before this system (from their PDFs or photos).

1. Each file is read by Claude (`read_file`): number, dates, client, total, currency.
2. A human reviews the figures (admin table or Telegram card).
3. `import_invoice` creates a SENT invoice that keeps the original file as its PDF, finds or
   creates the client, and moves the issuer's numbering past the imported number so the next
   new invoice continues the real series.
Payments are then reconciled like any other open invoice (reconcile.auto_reconcile).
"""

import asyncio
import re
import secrets
import shutil
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.config import Settings
from app.db.models import (
    Company,
    Counterparty,
    Invoice,
    InvoiceLine,
    InvoiceSource,
    InvoiceStatus,
)
from app.invoices import completeness as comp
from app.invoices.pdf import html_to_pdf
from app.invoices.service import number_for, snapshot_for
from app.llm.parser import Attachment, DocumentRead, InvoiceParser, PartyDetails
from app.money import InvalidAmount, to_money
from app.payments.matching import norm_company_name

LINE_TEXT = "As per the original invoice"
FIELDS = (
    "number",
    "issue_date",
    "due_date",
    "total",
    "currency",
    "client_name",
    "client_number",
    "client_vat",
    "client_address",
    "client_city",
    "client_country",
)


class ImportError_(Exception):  # noqa: N801 - "ImportError" is a builtin
    """A user-facing reason why a file can't be imported."""


@dataclass
class Imported:
    invoice: Invoice
    client_created: bool
    numbering_moved_to: int | None


def doc_to_data(doc: DocumentRead) -> dict[str, str]:
    """The reviewable figures from what Claude read (all strings, "" = missing)."""
    r = doc.recipient

    def s(v: Any) -> str:  # noqa: ANN401
        return "" if v is None else str(v)

    return {
        "number": s(doc.invoice_number),
        "issue_date": s(doc.issue_date),
        "due_date": s(doc.due_date),
        "total": s(doc.total),
        "currency": s(doc.currency),
        "client_name": s(r.name),
        "client_number": s(r.company_number),
        "client_vat": s(r.vat_id),
        "client_address": s(r.address),
        "client_city": s(r.city),
        "client_country": s(r.country),
        "issuer_name": s(doc.issuer.name),
    }


async def read_file(
    parser: InvoiceParser, company: Company, data: bytes, media_type: str
) -> dict[str, str]:
    doc = await parser.read_document(
        f"This is an invoice that OUR company {company.legal_name or company.name} "
        f"({company.code}) issued in the past to a client. The issuer is us; the recipient is "
        "the client. Read its number, dates, total due and the client's details.",
        (Attachment(media_type, data),),
    )
    return doc_to_data(doc)


def issuer_mismatch(company: Company, data: dict[str, str]) -> bool:
    """True when the document clearly names another issuer than the selected company."""
    seen = norm_company_name(data.get("issuer_name"))
    ours = {norm_company_name(company.name), norm_company_name(company.legal_name)} - {""}
    return bool(seen) and not any(o in seen or seen in o for o in ours)


def _date(v: str, what: str) -> date | None:
    v = (v or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            continue
    raise ImportError_(f"{what} is not a date (use 31.12.2026)")


async def _find_or_create_client(
    session: AsyncSession, data: dict[str, str]
) -> tuple[Counterparty, bool]:
    name, number = data.get("client_name", "").strip(), data.get("client_number", "").strip()
    if not name:
        raise ImportError_("the client's name is missing")
    if number:
        ours = await session.scalar(
            select(Company).where(func.upper(Company.eik) == number.upper())
        )
        if ours is not None:  # one of our own companies as the client
            from app.companies import counterparty_for_company

            return await counterparty_for_company(session, ours), False
        found = await session.scalar(select(Counterparty).where(Counterparty.eik == number))
        if found:
            return found, False
    want = norm_company_name(name)
    for c in (await session.scalars(select(Counterparty))).all():
        if norm_company_name(c.name) == want:
            return c, False
    c = Counterparty(name=name)
    comp.apply_details(
        c,
        PartyDetails(
            name=name,
            company_number=number or None,
            vat_id=data.get("client_vat") or None,
            address=data.get("client_address") or None,
            city=data.get("client_city") or None,
            country=data.get("client_country") or None,
        ),
    )
    session.add(c)
    await session.flush()
    return c, True


async def import_invoice(
    session: AsyncSession,
    settings: Settings,
    company: Company,
    data: dict[str, str],
    source_path: str,
    actor: str,
) -> Imported:
    """Create the invoice (the caller commits). Raises ImportError_ with what is wrong."""
    number = (data.get("number") or "").strip()
    if not number:
        raise ImportError_("the invoice number is missing")
    if await session.scalar(
        select(Invoice.id).where(Invoice.issuer_id == company.id, Invoice.number == number)
    ):
        raise ImportError_(f"{company.code} already has invoice {number}")
    try:
        total = to_money((data.get("total") or "").strip())
    except (InvalidAmount, InvalidOperation) as e:
        raise ImportError_("the total is not an amount") from e
    if total <= 0:
        raise ImportError_("the total must be positive")
    currency = (data.get("currency") or company.default_currency).strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ImportError_("the currency must be a 3-letter code such as EUR")
    issued = _date(data.get("issue_date", ""), "the issue date")
    if issued is None:
        raise ImportError_("the issue date is missing")
    due = _date(data.get("due_date", ""), "the due date") or issued + timedelta(
        days=company.default_payment_terms_days
    )
    client, created = await _find_or_create_client(session, data)

    folder = settings.uploads_dir / "invoices" / company.code
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", number)[:40]
    dest = folder / f"imported-{safe}.pdf"
    if Path(source_path).suffix.lower() == ".pdf":
        await asyncio.to_thread(shutil.copyfile, source_path, dest)
    else:  # a photographed invoice: keep it as a one-page PDF so links and emails work alike
        uri = (await asyncio.to_thread(Path(source_path).resolve)).as_uri()
        pdf = await html_to_pdf(
            f"<html><body style='margin:0'><img src='{uri}' style='width:100%'></body></html>"
        )
        await asyncio.to_thread(dest.write_bytes, pdf)

    inv = Invoice(
        number=number,
        issuer_id=company.id,
        counterparty_id=client.id,
        description="",
        notes="Imported from the original invoice; amounts as printed on it.",
        vat_rate=Decimal("0"),
        amount_net=total,
        amount_vat=Decimal("0.00"),
        amount_gross=total,
        currency=currency,
        issue_date=issued,
        due_date=due,
        status=InvoiceStatus.SENT,
        source=InvoiceSource.IMPORT,
        pdf_path=str(dest),
        public_token=secrets.token_urlsafe(24),
        sent_at=datetime.combine(issued, datetime.min.time(), UTC),
        lines=[
            InvoiceLine(
                position=0,
                description=LINE_TEXT,
                quantity=Decimal(1),
                unit_price=total,
                amount=total,
            )
        ],
    )
    inv.snapshot = snapshot_for(company, client, None, None)
    session.add(inv)
    moved = None
    await session.flush()
    from app.invoices import numbering

    n = numbering.in_series(company, number, issued.year)
    yearly_now = "{year}" not in (company.invoice_prefix or "") or issued.year == date.today().year
    if n is not None and yearly_now and n >= company.invoice_next_number:
        company.invoice_next_number = moved = n + 1
    elif n is None:  # another numbering than the company is set to: take it over if safe
        adopted = await numbering.auto_adopt(session, company, actor)
        if adopted is not None:
            moved = adopted.next_n
    audit(
        session,
        actor,
        "invoice.imported",
        f"invoice:{inv.id}",
        {
            "number": number,
            "issuer": company.code,
            "client": client.name,
            "gross": str(total),
            "currency": currency,
            "numbering_next": moved,
        },
    )
    return Imported(inv, created, moved)


async def next_number_label(session: AsyncSession, company_id: int) -> str:
    company = await session.get(Company, company_id)
    return number_for(company, company.invoice_next_number)


async def last_numbers(session: AsyncSession) -> dict[int, str | None]:
    """Highest issued number per company (for the import page)."""
    rows = (
        await session.execute(
            select(Invoice.issuer_id, func.max(Invoice.number))
            .where(Invoice.number.is_not(None))
            .group_by(Invoice.issuer_id)
        )
    ).all()
    return dict(rows)
