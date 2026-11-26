"""Deleting invoices (test data, mistakes) and clearing a company's invoices.

Deleting removes the invoice, its lines, delivery log and PDF, and unties everything that
pointed at it: payments tied to it become unlinked again (they show up in Finance →
Suggestions), client requests and rule runs lose the link. Every deletion is in the audit log
with the invoice's main data. If the deleted invoice carried the issuer's latest number, the
counter steps back so the series has no gap.
"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.models import (
    Company,
    Invoice,
    InvoiceDelivery,
    InvoiceLine,
    InvoiceRequest,
    InvoiceStatus,
    PaymentInstruction,
    PaymentMatch,
    RuleRun,
)
from app.invoices.service import number_for

log = logging.getLogger(__name__)


class DeleteError(Exception):
    """A user-facing reason why an invoice can't be deleted."""


@dataclass
class Deleted:
    label: str
    unlinked_payments: int
    numbering_rolled_back: bool


def label(inv: Invoice) -> str:
    kind = "credit note" if inv.kind == "credit_note" else "invoice"
    return f"{kind} {inv.number}" if inv.number else f"draft #{inv.id}"


async def delete_invoice(session: AsyncSession, inv: Invoice, actor: str) -> Deleted:
    """Delete one invoice (the caller commits). A credited invoice must lose its credit note
    first, so a correction never points at nothing."""
    note = await session.scalar(
        select(Invoice).where(Invoice.kind == "credit_note", Invoice.credited_invoice_id == inv.id)
    )
    if note is not None:
        raise DeleteError(f"{label(inv)} has {label(note)}; delete the credit note first")
    unlinked = (
        await session.execute(
            update(PaymentMatch)
            .where(PaymentMatch.invoice_id == inv.id)
            .values(invoice_id=None, method="unlinked (invoice deleted)", confirmed_by_user=None)
        )
    ).rowcount
    await session.execute(
        update(InvoiceRequest).where(InvoiceRequest.invoice_id == inv.id).values(invoice_id=None)
    )
    await session.execute(
        update(RuleRun).where(RuleRun.invoice_id == inv.id).values(invoice_id=None)
    )
    await session.execute(
        update(PaymentInstruction)
        .where(PaymentInstruction.linked_invoice_id == inv.id)
        .values(linked_invoice_id=None)
    )
    await session.execute(delete(InvoiceDelivery).where(InvoiceDelivery.invoice_id == inv.id))
    await session.execute(delete(InvoiceLine).where(InvoiceLine.invoice_id == inv.id))

    if inv.kind == "credit_note" and inv.credited_invoice_id:
        original = await session.get(Invoice, inv.credited_invoice_id)
        if original is not None and original.status == InvoiceStatus.CANCELLED:
            # The correction is gone, so the invoice it cancelled is open again.
            original.status = InvoiceStatus.SENT if original.sent_at else InvoiceStatus.APPROVED

    rolled_back = False
    issuer = await session.get(Company, inv.issuer_id)
    if issuer and inv.number and inv.number == number_for(issuer, issuer.invoice_next_number - 1):
        issuer.invoice_next_number -= 1  # it was the latest number: no gap left behind
        rolled_back = True
    if inv.pdf_path:
        await _unlink(inv.pdf_path)
    audit(
        session,
        actor,
        "invoice.deleted",
        f"invoice:{inv.id}",
        {
            "number": inv.number,
            "kind": inv.kind,
            "status": inv.status.value,
            "issuer": issuer.code if issuer else None,
            "gross": str(inv.amount_gross),
            "currency": inv.currency,
            "payments_unlinked": unlinked,
            "numbering_rolled_back": rolled_back,
        },
    )
    result = Deleted(label(inv), unlinked, rolled_back)
    await session.delete(inv)
    await session.flush()
    return result


async def clear_company(
    session: AsyncSession, company: Company, next_number: int, actor: str
) -> int:
    """Delete every invoice and credit note of a company and set where numbering continues
    (the test period is over). Returns how many were deleted; the caller commits."""
    invoices = (
        await session.scalars(
            select(Invoice)
            .where(Invoice.issuer_id == company.id)
            .order_by(Invoice.kind)  # "credit_note" < "invoice": notes go before what they credit
        )
    ).all()
    for inv in invoices:
        await delete_invoice(session, inv, actor)
    company.invoice_next_number = next_number
    audit(
        session,
        actor,
        "company.invoices_cleared",
        f"company:{company.id}",
        {"deleted": len(invoices), "next_number": next_number},
    )
    return len(invoices)


async def _unlink(path: str) -> None:
    try:
        await asyncio.to_thread(Path(path).unlink, missing_ok=True)
    except OSError:
        log.warning("could not remove %s", path, exc_info=True)
