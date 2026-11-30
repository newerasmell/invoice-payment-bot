"""Monthly package for the accountant: every issued invoice and credit note of the month as
PDF, plus CSV lists of invoices, bank transfers and payment instructions. Read-only."""

import csv
import io
import zipfile
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    BankTransfer,
    Company,
    Counterparty,
    Invoice,
    InvoiceStatus,
    PaymentInstruction,
    PaymentMatch,
)
from app.invoices import service as svc


def month_bounds(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return start, end


def cell(v: object) -> str:
    """CSV text; spreadsheet formulas are neutralised (numbers are written as they are)."""
    if v is None:
        return ""
    if isinstance(v, (Decimal, int, float)):
        return str(v)
    if isinstance(v, (date, datetime)):
        return v.strftime("%Y-%m-%d")
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _csv(header: list[str], rows: list[list[object]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([cell(v) for v in r])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM: Excel opens UTF-8 correctly


async def month_package(
    session: AsyncSession, year: int, month: int, company_id: int | None = None
) -> tuple[bytes, dict[str, int]]:
    start, end = month_bounds(year, month)
    companies = {c.id: c for c in (await session.scalars(select(Company))).all()}
    q = (
        select(Invoice, Counterparty)
        .join(Counterparty, Counterparty.id == Invoice.counterparty_id)
        .where(
            Invoice.status != InvoiceStatus.DRAFT,
            Invoice.number.is_not(None),
            Invoice.issue_date >= start,
            Invoice.issue_date <= end,
        )
        .order_by(Invoice.issuer_id, Invoice.number)
    )
    if company_id:
        q = q.where(Invoice.issuer_id == company_id)
    invoices = (await session.execute(q)).all()

    out = io.BytesIO()
    counts = {"invoices": 0, "pdf_missing": 0, "transfers": 0, "instructions": 0}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        rows = []
        for inv, client in invoices:
            code = companies[inv.issuer_id].code
            try:
                pdf = await svc.stored_pdf(session, await svc.load_bundle(session, inv.id))
                z.writestr(f"invoices/{code}/{svc.pdf_filename(inv)}", pdf)
            except Exception:  # noqa: BLE001 - one unreadable PDF must not stop the package
                counts["pdf_missing"] += 1
            counts["invoices"] += 1
            rows.append(
                [
                    code,
                    inv.number,
                    "credit note" if inv.kind == "credit_note" else "invoice",
                    inv.issue_date,
                    inv.due_date,
                    client.name,
                    client.eik,
                    client.vat_id,
                    inv.amount_net,
                    inv.vat_rate,
                    inv.amount_vat,
                    inv.amount_gross,
                    inv.currency,
                    inv.status.value,
                    inv.paid if inv.kind == "invoice" else "",
                    inv.remaining if inv.kind == "invoice" else "",
                    inv.source.value if inv.source else "",
                ]
            )
        z.writestr(
            "invoices.csv",
            _csv(
                [
                    "Company",
                    "Number",
                    "Type",
                    "Issue date",
                    "Due date",
                    "Client",
                    "Client company ID",
                    "Client VAT",
                    "Net",
                    "VAT %",
                    "VAT",
                    "Total",
                    "Currency",
                    "Status",
                    "Paid",
                    "Still due",
                    "Source",
                ],
                rows,
            ),
        )

        lo = datetime.combine(start, time.min, UTC)
        hi = datetime.combine(end + timedelta(days=1), time.min, UTC)
        tq = (
            select(BankTransfer, Invoice.number)
            .outerjoin(PaymentMatch, PaymentMatch.transfer_id == BankTransfer.id)
            .outerjoin(Invoice, Invoice.id == PaymentMatch.invoice_id)
            .where(BankTransfer.booked_at >= lo, BankTransfer.booked_at < hi)
            .order_by(BankTransfer.booked_at, BankTransfer.id)
        )
        if company_id:
            tq = tq.where(BankTransfer.company_id == company_id)
        trows = []
        for bt, number in (await session.execute(tq)).all():
            incoming = bt.direction.value == "incoming"
            co = companies.get(bt.company_id)
            trows.append(
                [
                    bt.booked_at,
                    co.code if co else "",
                    "in" if incoming else "out",
                    bt.amount if incoming else -bt.amount,
                    bt.currency,
                    bt.payer_name if incoming else bt.beneficiary_name,
                    bt.payer_account if incoming else bt.beneficiary_account,
                    bt.reference,
                    number,
                    bt.status,
                ]
            )
        counts["transfers"] = len(trows)
        z.writestr(
            "bank.csv",
            _csv(
                [
                    "Date",
                    "Company",
                    "Direction",
                    "Amount",
                    "Currency",
                    "Counterparty",
                    "Account",
                    "Reference",
                    "Invoice",
                    "Bank status",
                ],
                trows,
            ),
        )

        iq = select(PaymentInstruction).where(
            PaymentInstruction.created_at >= lo, PaymentInstruction.created_at < hi
        )
        if company_id:
            iq = iq.where(PaymentInstruction.from_company_id == company_id)
        irows = []
        for pi in (await session.scalars(iq.order_by(PaymentInstruction.id))).all():
            co = companies.get(pi.from_company_id)
            irows.append(
                [
                    pi.created_at,
                    co.code if co else "",
                    pi.to_name,
                    pi.to_iban,
                    pi.amount,
                    pi.currency,
                    pi.reference,
                    pi.supplier_invoice_number,
                    pi.supplier_invoice_date,
                    pi.due_date,
                    pi.status.value,
                    pi.executed_at,
                ]
            )
        counts["instructions"] = len(irows)
        z.writestr(
            "payments-to-make.csv",
            _csv(
                [
                    "Created",
                    "From company",
                    "To",
                    "IBAN",
                    "Amount",
                    "Currency",
                    "Reference",
                    "Supplier invoice",
                    "Supplier invoice date",
                    "Due date",
                    "Status",
                    "Executed",
                ],
                irows,
            ),
        )
        z.writestr(
            "README.txt",
            (
                f"Accounting package {start:%B %Y}"
                + (f" for {companies[company_id].name}" if company_id else "")
                + "\n\n"
                f"invoices/            {counts['invoices']} issued invoices and credit notes"
                " (PDF, as issued)\n"
                "invoices.csv         the same list with amounts and payment status\n"
                f"bank.csv             {counts['transfers']} bank transfers booked in the month\n"
                f"payments-to-make.csv {counts['instructions']} payment instructions created\n\n"
                f"Prepared {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by Ledgerhand.\n"
            ),
        )
    return out.getvalue(), counts
