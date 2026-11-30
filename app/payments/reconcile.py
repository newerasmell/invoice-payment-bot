"""Close what is certain, leave the rest to a human.

`auto_reconcile` goes through received payments not tied to any invoice (including old ones
loaded as bank history) and links a payment when exactly one of the company's invoices has its
number in the payment reason, or else when the payer is exactly one of the company's clients.
Either tells whose payment it is; the amount is then applied to that client's account oldest
invoice first (accounts.py). Anything less certain stays in Finance → Suggestions for a click.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BankTransfer, Invoice, InvoiceStatus
from app.payments.matching import number_in_reference
from app.payments.sync import account_by_payer, link_transfer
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
        how = "number in the reason"
        if len(hits) != 1:
            by_payer = await account_by_payer(session, bt)
            hits, how = ([by_payer], "payer is the client") if by_payer else ([], "")
        if len(hits) != 1 or bt.amount <= 0:
            continue
        inv = hits[0]
        await link_transfer(session, bt, inv, f"{actor} (reconciled: {how})", move=True)
        out.append(Reconciled(bt, inv, inv.status.value == "PAID"))
    return out


# --- payers that never pay invoices (card settlements, marketplace payouts) ---------------


def payer_key(name: str | None) -> str:
    from app.payments.matching import norm_company_name

    return norm_company_name(name)


async def is_ignored(session: AsyncSession, company_id: int | None, payer: str | None) -> bool:
    from app.db.models import IgnoredPayer

    key = payer_key(payer)
    if not key or company_id is None:
        return False
    return bool(
        await session.scalar(
            select(IgnoredPayer.id).where(
                IgnoredPayer.company_id == company_id, IgnoredPayer.payer_key == key
            )
        )
    )


async def ignore_payer(session: AsyncSession, company_id: int, payer: str, actor: str) -> int:
    """Remember the payer and file its unlinked payments as not an invoice; returns how many."""
    from app.audit import audit
    from app.db.models import Counterparty, IgnoredPayer
    from app.payments.matching import payer_matches
    from app.payments.sync import LinkError

    key = payer_key(payer)
    if not key:
        return 0
    clients = (
        await session.scalars(
            select(Counterparty)
            .join(Invoice, Invoice.counterparty_id == Counterparty.id)
            .where(Invoice.issuer_id == company_id)
            .distinct()
        )
    ).all()
    if any(payer_matches(c, payer, None) for c in clients):
        raise LinkError(
            f"{payer} is a client with invoices, so its payments can't be ignored for good"
        )
    if not await is_ignored(session, company_id, payer):
        session.add(
            IgnoredPayer(company_id=company_id, payer_key=key, payer_name=payer, created_by=actor)
        )
        audit(session, actor, "payer.ignored", f"company:{company_id}", {"payer": payer})
        await session.flush()
    return await dismiss_ignored(session, company_id)


async def dismiss_ignored(session: AsyncSession, company_id: int | None = None) -> int:
    from app.db.models import IgnoredPayer
    from app.payments.sync import dismiss_transfer

    q = select(IgnoredPayer)
    if company_id:
        q = q.where(IgnoredPayer.company_id == company_id)
    ignored = {(p.company_id, p.payer_key) for p in (await session.scalars(q)).all()}
    if not ignored:
        return 0
    n = 0
    for bt in await unlinked_incoming(session, company_id):
        if (bt.company_id, payer_key(bt.payer_name)) in ignored:
            await dismiss_transfer(session, bt, "system (ignored payer)")
            n += 1
    return n
