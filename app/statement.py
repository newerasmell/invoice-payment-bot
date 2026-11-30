"""Statement of account (акт за сверка) between one of our companies and a client.

Built from the same figures as the client account (`payments/accounts.py`): issued invoices
are debits, payments tied to them and amounts closed without a payment are credits. An
invoice cancelled by a credit note is shown together with that credit note (they net to zero),
so the statement agrees with what the client sees on paper. Read-only.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    BankTransfer,
    Company,
    Counterparty,
    Invoice,
    InvoiceStatus,
    PaymentMatch,
)

ZERO = Decimal("0.00")
_ISSUED = (InvoiceStatus.APPROVED, InvoiceStatus.SENT, InvoiceStatus.PAID)


@dataclass
class Line:
    day: date
    kind: str  # invoice | credit_note | payment | adjustment
    ref: str
    text: str
    debit: Decimal = ZERO  # the client owes more
    credit: Decimal = ZERO  # the client owes less
    balance: Decimal = ZERO
    order: int = 0


@dataclass
class Statement:
    issuer: Company
    client: Counterparty
    currency: str
    start: date
    end: date
    opening: Decimal = ZERO
    lines: list[Line] = field(default_factory=list)

    @property
    def debits(self) -> Decimal:
        return sum((x.debit for x in self.lines), ZERO)

    @property
    def credits(self) -> Decimal:
        return sum((x.credit for x in self.lines), ZERO)

    @property
    def closing(self) -> Decimal:
        return self.opening + self.debits - self.credits


def _day(dt: datetime | date | None) -> date | None:
    if dt is None or (isinstance(dt, date) and not isinstance(dt, datetime)):
        return dt
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC).date()


async def currencies(session: AsyncSession, client_id: int) -> list[tuple[int, str]]:
    """(issuer id, currency) pairs the client has issued invoices in."""
    rows = await session.execute(
        select(Invoice.issuer_id, Invoice.currency)
        .where(Invoice.counterparty_id == client_id, Invoice.status != InvoiceStatus.DRAFT)
        .group_by(Invoice.issuer_id, Invoice.currency)
    )
    return [(a, b) for a, b in rows.all()]


async def build(
    session: AsyncSession,
    issuer_id: int,
    client_id: int,
    currency: str,
    start: date,
    end: date,
) -> Statement:
    issuer = await session.get(Company, issuer_id)
    client = await session.get(Counterparty, client_id)
    if issuer is None or client is None:
        raise LookupError("unknown company or client")
    invoices = list(
        (
            await session.scalars(
                select(Invoice).where(
                    Invoice.issuer_id == issuer_id,
                    Invoice.counterparty_id == client_id,
                    Invoice.currency == currency,
                    Invoice.status != InvoiceStatus.DRAFT,
                )
            )
        ).all()
    )
    credited = {i.credited_invoice_id for i in invoices if i.kind == "credit_note"}
    entries: list[Line] = []
    counted: list[int] = []
    for inv in invoices:
        when = inv.issue_date or _day(inv.approved_at) or _day(inv.created_at)
        ref = inv.number or f"#{inv.id}"
        if inv.kind == "credit_note":
            if inv.status == InvoiceStatus.CANCELLED:
                continue
            entries.append(
                Line(when, "credit_note", ref, "Credit note", credit=-inv.amount_gross, order=1)
            )
            continue
        if inv.status not in _ISSUED and inv.id not in credited:
            continue
        entries.append(Line(when, "invoice", ref, "Invoice", debit=inv.amount_gross))
        counted.append(inv.id)
        if inv.amount_adjusted:
            entries.append(
                Line(
                    when,
                    "adjustment",
                    ref,
                    "Closed without a payment",
                    credit=inv.amount_adjusted,
                    order=2,
                )
            )
    if counted:
        rows = await session.execute(
            select(BankTransfer, Invoice.number)
            .join(PaymentMatch, PaymentMatch.transfer_id == BankTransfer.id)
            .join(Invoice, Invoice.id == PaymentMatch.invoice_id)
            .where(PaymentMatch.invoice_id.in_(counted), BankTransfer.status == "processed")
        )
        for bt, number in rows.all():
            when = _day(bt.booked_at) or _day(bt.created_at)
            text = "Payment" + (f" · {bt.reference}" if bt.reference else "")
            entries.append(
                Line(when, "payment", number or "", text[:120], credit=bt.amount, order=3)
            )

    st = Statement(issuer, client, currency, start, end)
    entries.sort(key=lambda x: (x.day or date.min, x.order, x.ref))
    for e in entries:
        if (e.day or date.min) < start:
            st.opening += e.debit - e.credit
        elif e.day <= end:
            st.lines.append(e)
    running = st.opening
    for e in st.lines:
        running += e.debit - e.credit
        e.balance = running
    return st
