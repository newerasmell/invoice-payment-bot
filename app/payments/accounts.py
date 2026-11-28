"""Client accounts: one issuer, one client, one currency.

Money a client pays is applied to their invoices from the oldest forward, whatever invoice
number the payment reason carries (clients often quote the wrong one). So an overpayment on
one invoice moves on to the next, and whatever is still unpaid always sits on the latest
invoices. `recompute_account` is the only place that sets `Invoice.amount_paid`; linking,
unlinking and confirming a payment just change which payments belong to the account and
call it.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.models import (
    BankTransfer,
    Counterparty,
    Invoice,
    InvoiceStatus,
    PaymentMatch,
)

ZERO = Decimal("0.00")
_IN_ACCOUNT = (InvoiceStatus.APPROVED, InvoiceStatus.SENT, InvoiceStatus.PAID)


@dataclass(frozen=True)
class AccountKey:
    issuer_id: int
    counterparty_id: int
    currency: str

    @classmethod
    def of(cls, inv: Invoice) -> "AccountKey":
        return cls(inv.issuer_id, inv.counterparty_id, inv.currency)


@dataclass
class Account:
    key: AccountKey
    client: Counterparty | None
    invoices: list[Invoice] = field(default_factory=list)
    payments: list[BankTransfer] = field(default_factory=list)
    links: dict[int, int] = field(default_factory=dict)  # transfer id -> invoice it quoted

    @property
    def invoiced(self) -> Decimal:
        return sum((i.amount_gross for i in self.invoices), ZERO)

    @property
    def received(self) -> Decimal:
        return sum((t.amount for t in self.payments), ZERO)

    @property
    def adjusted(self) -> Decimal:
        return sum((i.amount_adjusted or ZERO for i in self.invoices), ZERO)

    @property
    def balance(self) -> Decimal:
        """Still owed by the client (negative: they paid more than invoiced)."""
        return self.invoiced - self.received - self.adjusted


def _order(inv: Invoice) -> tuple:
    return (inv.issue_date is None, inv.issue_date, inv.number or "", inv.id)


async def load_account(session: AsyncSession, key: AccountKey) -> Account:
    invoices = list(
        (
            await session.scalars(
                select(Invoice).where(
                    Invoice.issuer_id == key.issuer_id,
                    Invoice.counterparty_id == key.counterparty_id,
                    Invoice.currency == key.currency,
                    Invoice.kind == "invoice",
                    Invoice.status.in_(_IN_ACCOUNT),
                )
            )
        ).all()
    )
    invoices.sort(key=_order)
    acc = Account(key, await session.get(Counterparty, key.counterparty_id), invoices)
    if invoices:
        rows = (
            await session.execute(
                select(BankTransfer, PaymentMatch.invoice_id)
                .join(PaymentMatch, PaymentMatch.transfer_id == BankTransfer.id)
                .where(
                    PaymentMatch.invoice_id.in_([i.id for i in invoices]),
                    BankTransfer.status == "processed",
                )
                .order_by(BankTransfer.booked_at, BankTransfer.id)
            )
        ).all()
        acc.payments = [t for t, _ in rows]
        acc.links = {t.id: inv_id for t, inv_id in rows}
    return acc


async def recompute_account(
    session: AsyncSession, key: AccountKey, actor: str = "system", reason: str = ""
) -> Account:
    """Apply all of the account's payments oldest invoice first (the caller commits)."""
    await session.flush()  # links changed by the caller must be visible to the query
    acc = await load_account(session, key)
    pool = acc.received
    before = {i.id: (i.amount_paid, i.status) for i in acc.invoices}
    for i, inv in enumerate(acc.invoices):
        adjusted = inv.amount_adjusted or ZERO
        need = max(inv.amount_gross - adjusted, ZERO)
        take = min(need, pool)
        if i == len(acc.invoices) - 1:
            take = pool  # anything left over: overpaid on the latest invoice
        pool -= take
        inv.amount_paid = take + adjusted
        if inv.amount_paid >= inv.amount_gross:
            inv.status = InvoiceStatus.PAID
        elif inv.status == InvoiceStatus.PAID:  # no longer covered (a payment was moved)
            inv.status = InvoiceStatus.SENT if inv.sent_at else InvoiceStatus.APPROVED
    changed = {
        i.number or str(i.id): str(i.amount_paid)
        for i in acc.invoices
        if before[i.id] != (i.amount_paid, i.status)
    }
    if changed:
        audit(
            session,
            actor,
            "account.recalculated",
            f"client:{key.counterparty_id}",
            {
                "issuer_id": key.issuer_id,
                "currency": key.currency,
                "received": str(acc.received),
                "balance": str(acc.balance),
                "paid": changed,
                "reason": reason,
            },
        )
    return acc


async def recompute_for(
    session: AsyncSession, invoices: Iterable[Invoice], actor: str, reason: str = ""
) -> None:
    for key in {AccountKey.of(i) for i in invoices if i.kind == "invoice"}:
        await recompute_account(session, key, actor, reason)


async def all_keys(session: AsyncSession, issuer_id: int | None = None) -> list[AccountKey]:
    q = (
        select(Invoice.issuer_id, Invoice.counterparty_id, Invoice.currency)
        .where(Invoice.kind == "invoice", Invoice.status.in_(_IN_ACCOUNT))
        .group_by(Invoice.issuer_id, Invoice.counterparty_id, Invoice.currency)
    )
    if issuer_id:
        q = q.where(Invoice.issuer_id == issuer_id)
    return [AccountKey(*r) for r in (await session.execute(q)).all()]


async def recompute_all(session: AsyncSession, actor: str, issuer_id: int | None = None) -> int:
    keys = await all_keys(session, issuer_id)
    for key in keys:
        await recompute_account(session, key, actor, "recalculate all (oldest first)")
    return len(keys)


async def count_payments(session: AsyncSession, invoice_id: int) -> int:
    return (
        await session.scalar(
            select(func.count(PaymentMatch.id)).where(PaymentMatch.invoice_id == invoice_id)
        )
        or 0
    )


async def ensure_initialized(session: AsyncSession) -> int:
    """Apply oldest-first once to accounts recorded before this rule existed (startup)."""
    from app.db.models import AuditLog

    if await session.scalar(
        select(AuditLog.id).where(AuditLog.action == "accounts.initialized").limit(1)
    ):
        return 0
    n = await recompute_all(session, "system", None)
    audit(session, "system", "accounts.initialized", None, {"accounts": n})
    await session.commit()
    return n
