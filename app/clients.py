"""Client housekeeping: delete, archive and merge duplicates.

A client with issued invoices is never deleted (its invoices and payments would lose their
owner): it can be archived, or merged into the profile that should keep them. Merging moves
everything to the kept profile and recalculates the affected client accounts (oldest first).
Issued invoices keep the client data frozen in their snapshot, so their PDFs do not change.
"""

from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.models import (
    Contract,
    Counterparty,
    Invoice,
    InvoiceRequest,
    InvoiceStatus,
    RecurringInvoice,
)
from app.payments import accounts

# Fields copied from the merged-away profile when the kept one leaves them blank.
_FILL = (
    "eik",
    "vat_id",
    "address",
    "city",
    "country",
    "contact_name",
    "email",
    "phone",
    "iban",
    "telegram_chat_id",
    "notes",
)


class ClientError(Exception):
    pass


@dataclass
class Usage:
    invoices: int  # issued (numbered or approved) invoices and credit notes
    drafts: int
    contracts: int
    requests: int

    @property
    def deletable(self) -> bool:
        return self.invoices == 0 and self.contracts == 0


async def usage(session: AsyncSession, client_id: int) -> Usage:
    async def count(q) -> int:  # noqa: ANN001
        return int(await session.scalar(q) or 0)

    issued = await count(
        select(func.count(Invoice.id)).where(
            Invoice.counterparty_id == client_id, Invoice.status != InvoiceStatus.DRAFT
        )
    )
    drafts = await count(
        select(func.count(Invoice.id)).where(
            Invoice.counterparty_id == client_id, Invoice.status == InvoiceStatus.DRAFT
        )
    )
    contracts = await count(
        select(func.count(Contract.id)).where(Contract.counterparty_id == client_id)
    )
    requests = await count(
        select(func.count(InvoiceRequest.id)).where(InvoiceRequest.counterparty_id == client_id)
    )
    return Usage(issued, drafts, contracts, requests)


async def delete_client(session: AsyncSession, client: Counterparty, actor: str) -> None:
    """Delete a client that has no issued invoices and no contracts (the caller commits).

    Drafts and invoice requests addressed to it go with it."""
    u = await usage(session, client.id)
    if u.invoices:
        raise ClientError(
            f"{client.name} has {u.invoices} issued invoice(s). Archive the client, or merge it "
            "into the profile that should keep them."
        )
    if u.contracts:
        raise ClientError(
            f"{client.name} is used by {u.contracts} contract(s) (rules). Remove those first."
        )
    from app.invoices.cleanup import delete_invoice

    drafts = (
        await session.scalars(select(Invoice).where(Invoice.counterparty_id == client.id))
    ).all()
    for inv in drafts:
        await delete_invoice(session, inv, actor)
    await session.execute(
        InvoiceRequest.__table__.delete().where(InvoiceRequest.counterparty_id == client.id)
    )
    await session.execute(
        RecurringInvoice.__table__.delete().where(RecurringInvoice.counterparty_id == client.id)
    )
    audit(
        session,
        actor,
        "client.deleted",
        f"client:{client.id}",
        {"name": client.name, "eik": client.eik, "drafts": len(drafts), "requests": u.requests},
    )
    await session.delete(client)
    await session.flush()


async def merge_clients(
    session: AsyncSession, source: Counterparty, target: Counterparty, actor: str
) -> dict[str, int]:
    """Move everything from `source` to `target`, fill target's blanks, delete source.

    The caller commits."""
    source_id, target_id = source.id, target.id
    if source_id == target_id:
        raise ClientError("Pick a different client to merge into.")
    if source.company_id and target.company_id and source.company_id != target.company_id:
        raise ClientError("Both profiles stand for different companies of ours.")
    moved_inv = (
        await session.execute(
            update(Invoice)
            .where(Invoice.counterparty_id == source.id)
            .values(counterparty_id=target.id)
        )
    ).rowcount
    moved_con = (
        await session.execute(
            update(Contract)
            .where(Contract.counterparty_id == source.id)
            .values(counterparty_id=target.id)
        )
    ).rowcount
    moved_req = (
        await session.execute(
            update(InvoiceRequest)
            .where(InvoiceRequest.counterparty_id == source.id)
            .values(counterparty_id=target.id)
        )
    ).rowcount
    await session.execute(
        update(RecurringInvoice)
        .where(RecurringInvoice.counterparty_id == source.id)
        .values(counterparty_id=target.id)
    )
    filled = []
    for name in _FILL:
        if getattr(target, name) in (None, "") and getattr(source, name) not in (None, ""):
            setattr(target, name, getattr(source, name))
            filled.append(name)
    if not target.company_id and source.company_id:
        target.company_id = source.company_id
        filled.append("company_id")
    both = (target.delivery_channels or []) + (source.delivery_channels or [])
    target.delivery_channels = list(dict.fromkeys(both))
    if target.archived and not source.archived:
        target.archived = False
    if not target.request_token and source.request_token:
        target.request_token, source.request_token = source.request_token, None
        target.request_companies = source.request_companies
    await session.flush()
    session.expire_all()  # invoices loaded earlier still carry the old client id

    keys = [k for k in await accounts.all_keys(session) if k.counterparty_id == target_id]
    for key in keys:
        await accounts.recompute_account(session, key, actor, f"merged client {source_id}")

    source = await session.get(Counterparty, source_id)
    result = {
        "invoices": moved_inv or 0,
        "contracts": moved_con or 0,
        "requests": moved_req or 0,
        "accounts": len(keys),
    }
    audit(
        session,
        actor,
        "client.merged",
        f"client:{target_id}",
        {"from_id": source_id, "from_name": source.name, "filled": filled, **result},
    )
    await session.delete(source)
    await session.flush()
    return result


async def duplicates(session: AsyncSession) -> list[tuple[Counterparty, Counterparty]]:
    """Pairs that look like the same client: same company number, or same normalised name."""
    from app.payments.reconcile import payer_key

    rows = (await session.scalars(select(Counterparty).order_by(Counterparty.id))).all()
    seen: dict[str, Counterparty] = {}
    out: list[tuple[Counterparty, Counterparty]] = []
    for c in rows:
        keys = {f"eik:{c.eik.strip().upper()}"} if c.eik and c.eik.strip() else set()
        if c.name and payer_key(c.name):
            keys.add(f"name:{payer_key(c.name)}")
        hit = next((seen[k] for k in keys if k in seen), None)
        if hit is not None:
            out.append((hit, c))
            continue
        for k in keys:
            seen[k] = c
    return out
