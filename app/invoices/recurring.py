"""Recurring invoices: on each schedule date a DRAFT is created and sent to the issuer's
approvers in Telegram. Nothing is approved or sent automatically."""

import asyncio
import calendar
import logging
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit import audit
from app.config import Settings
from app.db.models import Company, Counterparty, RecurringInvoice
from app.db.session import Database
from app.invoices import completeness as comp
from app.invoices import service as svc

log = logging.getLogger(__name__)
SCHEDULES = {1: "Every month", 3: "Every quarter", 6: "Every six months", 12: "Every year"}


class RecurringError(Exception):
    pass


def add_months(d: date, months: int, day: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def first_date(today: date, day: int) -> date:
    """The first schedule date on or after today."""
    this = date(today.year, today.month, min(day, calendar.monthrange(today.year, today.month)[1]))
    return this if this >= today else add_months(this, 1, day)


def fill(text: str, on: date, every: int) -> str:
    """{month} → "November 2026", {year} → 2026, {period} → the month or e.g. "Q4 2026"."""
    month = f"{on:%B %Y}"
    if every == 3:
        period = f"Q{(on.month - 1) // 3 + 1} {on.year}"
    elif every == 12:
        period = str(on.year)
    elif every == 6:
        period = f"H{1 if on.month <= 6 else 2} {on.year}"
    else:
        period = month
    return (
        text.replace("{month}", month).replace("{year}", str(on.year)).replace("{period}", period)
    )


def parse_lines(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    out = []
    for r in rows:
        desc = (r.get("description") or "").strip()
        if not desc and not (r.get("unit_price") or "").strip():
            continue
        try:
            qty = Decimal((r.get("quantity") or "1").replace(",", ".").replace(" ", ""))
            price = Decimal((r.get("unit_price") or "").replace(",", ".").replace(" ", ""))
        except InvalidOperation:
            raise RecurringError(
                f"Line “{desc or '?'}”: quantity and price must be numbers"
            ) from None
        if not desc:
            raise RecurringError("Every line needs a description")
        if qty <= 0 or price < 0:
            raise RecurringError(f"Line “{desc}”: quantity must be above 0 and price not negative")
        out.append(
            {
                "description": desc[:500],
                "quantity": str(qty),
                "unit_price": str(price),
                "unit": (r.get("unit") or "").strip()[:16],
            }
        )
    if not out:
        raise RecurringError("Add at least one line")
    if len(out) > 30:
        raise RecurringError("At most 30 lines")
    return out


async def create_draft_for(
    session: AsyncSession, settings: Settings, r: RecurringInvoice, on: date
) -> int:
    issuer = await session.scalar(
        select(Company)
        .options(selectinload(Company.bank_accounts))
        .where(Company.id == r.issuer_id)
    )
    client = await session.get(Counterparty, r.counterparty_id)
    if issuer is None or client is None:
        raise RecurringError("The company or the client no longer exists")
    missing = comp.missing_issuer(issuer, r.currency)
    if comp.missing_client(client):
        missing.append(f"client {comp.labels(comp.missing_client(client))}")
    if missing:
        raise RecurringError("Missing details: " + ", ".join(missing))
    lines = [
        svc.LineInput(
            fill(x["description"], on, r.every_months),
            Decimal(x["quantity"]),
            Decimal(x["unit_price"]),
            x.get("unit") or None,
        )
        for x in r.lines
    ]
    inv = await svc.create_draft(
        session,
        settings,
        issuer=issuer,
        client=client,
        lines=lines,
        currency=r.currency,
        vat_rate=r.vat_rate,
        include_vat=r.include_vat,
        due_in_days=r.due_in_days,
        notes=fill(r.notes, on, r.every_months) if r.notes else None,
    )
    audit(
        session,
        "system",
        "recurring.drafted",
        f"invoice:{inv.id}",
        {"recurring_id": r.id, "gross": str(inv.amount_gross), "currency": inv.currency},
    )
    return inv.id


async def run_due(
    db: Database,
    settings: Settings,
    bot,
    today: date | None = None,  # noqa: ANN001
) -> list[int]:
    """Create drafts for every schedule that is due; returns the new draft ids."""
    from app.bot.approvals import approvers_for

    today = today or date.today()
    created: list[tuple[int, Company]] = []
    async with db.session() as s:
        due = (
            await s.scalars(
                select(RecurringInvoice).where(
                    RecurringInvoice.enabled.is_(True), RecurringInvoice.next_date <= today
                )
            )
        ).all()
        for r in due:
            on = r.next_date
            try:
                async with s.begin_nested():
                    inv_id = await create_draft_for(s, settings, r, on)
                r.last_invoice_id, r.last_error = inv_id, None
                created.append((inv_id, await s.get(Company, r.issuer_id)))
            except (RecurringError, svc.InvoiceError) as e:
                r.last_error = str(e)[:500]
                log.warning("recurring %s: %s", r.id, e)
            r.last_run_at = datetime.now(UTC)
            nxt = add_months(on, r.every_months, r.day_of_month)
            while nxt <= today:  # the server was off for a while: skip, don't pile up drafts
                nxt = add_months(nxt, r.every_months, r.day_of_month)
            r.next_date = nxt
        await s.commit()
    if bot is not None:
        from app.bot.invoice_flow import send_draft_preview

        for inv_id, company in created:
            for chat in await approvers_for(db, company):
                try:
                    await send_draft_preview(
                        bot, chat, db, inv_id, header="🔁 Recurring invoice, ready for approval"
                    )
                except Exception:  # noqa: BLE001 - a user who never started the bot
                    log.warning("recurring draft %s to %s failed", inv_id, chat, exc_info=True)
    return [i for i, _ in created]


async def recurring_forever(settings: Settings, db: Database, bot) -> None:  # noqa: ANN001
    await asyncio.sleep(30)
    while True:
        try:
            await run_due(db, settings, bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recurring invoices failed")
        await asyncio.sleep(3600)
