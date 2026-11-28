"""Close what is certain, leave the rest to a human.

`auto_reconcile` goes through received payments not tied to any invoice (including old ones
loaded as bank history) and links a payment when exactly one of the company's invoices has its
number in the payment reason. The number tells whose payment it is; the amount is then applied
to that client's account oldest invoice first (accounts.py). Anything less certain stays in
Finance → Suggestions for a click.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BankTransfer, Invoice, InvoiceStatus
from app.payments.matching import number_in_reference
from app.payments.sync import link_transfer
from app.suggestions import unlinked_incoming


@dataclass
class Reconciled:
    transfer: BankTransfer
    invoice: Invoice
    fully_paid: bool


def _when(bt: BankTransfer) -> datetime:
    dt = bt.booked_at or bt.created_at or datetime.min.replace(tzinfo=UTC)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def auto_reconcile(
    session: AsyncSession, company_id: int | None = None, actor: str = "system"
) -> list[Reconciled]:
    """Apply certain matches (the caller commits)."""
    out: list[Reconciled] = []
    pools: dict[tuple[int, str], list[Invoice]] = {}
    for bt in sorted(await unlinked_incoming(session, company_id), key=_when):
        key = (bt.company_id, bt.currency)
        if key not in pools:
            pools[key] = list(
                (
                    await session.scalars(
                        select(Invoice).where(
                            Invoice.issuer_id == bt.company_id,
                            Invoice.currency == bt.currency,
                            Invoice.kind == "invoice",
                            Invoice.number.is_not(None),
                            Invoice.status.in_(
                                (InvoiceStatus.APPROVED, InvoiceStatus.SENT, InvoiceStatus.PAID)
                            ),
                        )
                    )
                ).all()
            )
        hits = [i for i in pools[key] if number_in_reference(i.number, bt.reference)]
        if len(hits) != 1 or bt.amount <= 0:
            continue
        inv = hits[0]
        await link_transfer(
            session, bt, inv, f"{actor} (reconciled: number in the reason)", move=True
        )
        out.append(Reconciled(bt, inv, inv.status.value == "PAID"))
    return out
