"""Close what is certain, leave the rest to a human.

`auto_reconcile` goes through received payments not tied to any invoice (including old ones
loaded as bank history) and links a payment to an open invoice only when the invoice number
is in the payment reason and the amount is not more than what the invoice still owes. Anything
less certain stays in Finance → Suggestions for a click.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BankTransfer, Invoice
from app.payments.matching import number_in_reference
from app.payments.sync import link_transfer, open_candidates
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
    pools: dict[int, list] = {}
    for bt in sorted(await unlinked_incoming(session, company_id), key=_when):
        pool = pools.get(bt.company_id)
        if pool is None:
            pool = pools[bt.company_id] = await open_candidates(session, bt.company_id)
        hits = [
            c.invoice
            for c in pool
            if c.invoice.currency == bt.currency
            and c.invoice.status.value in ("APPROVED", "SENT")
            and c.invoice.number
            and number_in_reference(c.invoice.number, bt.reference)
        ]
        if len(hits) != 1 or not (0 < bt.amount <= hits[0].remaining):
            continue
        inv = hits[0]
        await link_transfer(session, bt, inv, f"{actor} (reconciled: number in the reason)")
        out.append(Reconciled(bt, inv, inv.status.value == "PAID"))
    return out
