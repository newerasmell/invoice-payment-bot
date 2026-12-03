"""Home (what needs attention, money at a glance, recent activity) and the ⌘K search."""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, or_, select

from app.admin.routes import DB, _checklist, all_companies, render, router
from app.bank import health
from app.db.models import (
    AuditLog,
    BankTransfer,
    Company,
    Counterparty,
    ImportStatus,
    InboxMessage,
    InboxStatus,
    InstructionStatus,
    Invoice,
    InvoiceImport,
    InvoiceRequest,
    InvoiceStatus,
    PaymentInstruction,
    RequestStatus,
)

ZERO = Decimal("0.00")

# Audit actions shown in "Recent activity", in plain words.
_ACTIVITY = {
    "invoice.approved": "Invoice approved",
    "invoice.first_approval": "First approval (needs a second approver)",
    "invoice.resent": "Invoice sent again",
    "invoice.paid": "Invoice paid",
    "invoice.deleted": "Invoice deleted",
    "invoice.imported": "Invoice imported",
    "invoice.credited": "Credit note issued",
    "invoice.remainder_closed": "Remainder closed",
    "transfer.matched": "Payment tied to an invoice",
    "transfer.unlinked": "Payment untied",
    "transfer.dismissed": "Payment marked “not an invoice”",
    "instruction.proposed": "Payment instruction proposed",
    "instruction.approved": "Payment instruction approved",
    "instruction.executed": "Payment made (seen in the bank)",
    "request.received": "Invoice request from a client",
    "inbox.received": "Supplier invoice by email",
    "client.created": "Client created",
    "client.merged": "Clients merged",
    "client.deleted": "Client deleted",
    "company.created": "Company created",
    "rule.drafted": "Rule drafted an invoice",
    "rule.payout_proposed": "Rule proposed a payout",
    "team.joined": "Joined the Telegram bot",
    "bank.history_loaded": "Bank history loaded",
}


def today_for(request: Request) -> date:
    tz = request.app.state.settings.timezone or "UTC"
    try:
        return datetime.now(ZoneInfo(tz)).date()
    except Exception:  # noqa: BLE001 - a bad time zone setting must not break the page
        return date.today()


def _who(actor: str | None) -> str:
    if not actor:
        return ""
    if actor.startswith("admin:"):
        return actor[6:]
    if actor.startswith("tg:"):
        return "Telegram " + actor[3:]
    return actor


@router.get("")
async def home(request: Request, session: DB) -> Response:
    from app import reports
    from app.suggestions import unlinked_incoming

    today = today_for(request)
    companies = await all_companies(session)
    month = reports.period_for("this_month", None, None, today)
    _, totals = await reports.transfers(session, month)
    open_ = await reports.open_invoices(session, today)

    money: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"owed": ZERO, "late": ZERO, "late_n": 0, "open_n": 0, "in": ZERO, "out": ZERO}
    )
    for row in open_.rows:
        m = money[row.invoice.currency]
        m["owed"] += row.invoice.remaining
        m["open_n"] += 1
        if row.days_late > 0:
            m["late"] += row.invoice.remaining
            m["late_n"] += 1
    for cur, t in totals.items():
        money[cur]["in"] += t.incoming
        money[cur]["out"] += t.outgoing
    for c in companies:  # show the companies' currencies even when nothing happened yet
        money[c.default_currency]  # noqa: B018 - creates the entry
    order = sorted(money, key=lambda c: (-(money[c]["owed"] + money[c]["in"]), c))

    async def count(q) -> int:  # noqa: ANN001
        return int(await session.scalar(q) or 0)

    drafts = await count(
        select(func.count(Invoice.id)).where(Invoice.status == InvoiceStatus.DRAFT)
    )
    second = await count(
        select(func.count(Invoice.id)).where(
            Invoice.status == InvoiceStatus.DRAFT, Invoice.first_approved_at.is_not(None)
        )
    )
    unlinked = len(await unlinked_incoming(session))
    requests_new = await count(
        select(func.count(InvoiceRequest.id)).where(InvoiceRequest.status == RequestStatus.NEW)
    )
    inbox_new = await count(
        select(func.count(InboxMessage.id)).where(InboxMessage.status == InboxStatus.NEW)
    )
    instr = await count(
        select(func.count(PaymentInstruction.id)).where(
            PaymentInstruction.status.in_(
                (
                    InstructionStatus.PROPOSED,
                    InstructionStatus.APPROVED,
                    InstructionStatus.AWAITING_BANK,
                )
            )
        )
    )
    imports = await count(
        select(func.count(InvoiceImport.id)).where(InvoiceImport.status == ImportStatus.READY)
    )
    from app.invoices import numbering

    off_series = [c for c in companies if await numbering.suggestion(session, c) is not None]
    late_n = sum(m["late_n"] for m in money.values())
    todos = [
        t
        for t in (
            {
                "n": late_n,
                "icon": "clock",
                "tone": "red",
                "title": "Overdue invoices",
                "text": "Clients past the due date",
                "url": "/admin/finance#open",
            },
            {
                "n": unlinked,
                "icon": "bank",
                "tone": "amber",
                "title": "Payments not tied to an invoice",
                "text": "Received money waiting for a decision",
                "url": "/admin/finance#suggestions",
            },
            {
                "n": drafts,
                "icon": "invoice",
                "tone": "blue",
                "title": "Drafts waiting for approval",
                "text": (
                    f"{second} need a second approver" if second else "Approve them in Telegram"
                ),
                "url": "/admin/invoices?status=DRAFT",
            },
            {
                "n": instr,
                "icon": "arrow",
                "tone": "blue",
                "title": "Payments to make",
                "text": "Open payment instructions",
                "url": "/admin/payables",
            },
            {
                "n": requests_new,
                "icon": "inbox",
                "tone": "blue",
                "title": "Invoice requests from clients",
                "text": "Decide in Telegram",
                "url": "/admin/clients",
            },
            {
                "n": inbox_new,
                "icon": "inbox",
                "tone": "amber",
                "title": "Supplier invoices by email",
                "text": "Waiting in Telegram",
                "url": "/admin/finance#payables",
            },
            {
                "n": len(off_series),
                "icon": "invoice",
                "tone": "amber",
                "title": "Numbering doesn't continue your last invoices",
                "text": ", ".join(c.code for c in off_series)
                + " · open the company and press Continue",
                "url": f"/admin/companies/{off_series[0].id}" if off_series else "/admin/companies",
            },
            {
                "n": imports,
                "icon": "invoice",
                "tone": "blue",
                "title": "Imported invoices to review",
                "text": "Read and ready to confirm",
                "url": "/admin/invoices/import",
            },
        )
        if t["n"]
    ]
    activity = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.action.in_(list(_ACTIVITY)))
            .order_by(AuditLog.id.desc())
            .limit(12)
        )
    ).all()
    me = getattr(request.state, "user", None)
    return render(
        request,
        "home.html",
        section="home",
        today=today,
        greeting_name=(me.name.split()[0] if me and me.name else None),
        checklist=await _checklist(request, session, companies),
        companies=companies,
        money=[(c, money[c]) for c in order],
        month_label=f"{today:%B}",
        todos=todos,
        activity=[(a, _ACTIVITY[a.action], _who(a.actor)) for a in activity],
        runtime=request.app.state.runtime,
        bank_health=health.STATE,
    )


@router.get("/search")
async def search(request: Request, session: DB) -> Response:
    q = (request.query_params.get("q") or "").strip()[:80]
    if len(q) < 2:
        return JSONResponse({"groups": []})
    like = f"%{q}%"
    clients = (
        await session.scalars(
            select(Counterparty)
            .where(
                or_(
                    Counterparty.name.ilike(like),
                    Counterparty.eik.ilike(like),
                    Counterparty.vat_id.ilike(like),
                    Counterparty.email.ilike(like),
                )
            )
            .order_by(Counterparty.archived, Counterparty.name)
            .limit(6)
        )
    ).all()
    invoices = (
        await session.execute(
            select(Invoice, Company.code, Counterparty.name)
            .join(Company, Company.id == Invoice.issuer_id)
            .join(Counterparty, Counterparty.id == Invoice.counterparty_id)
            .where(or_(Invoice.number.ilike(like), Counterparty.name.ilike(like)))
            .order_by(Invoice.id.desc())
            .limit(8)
        )
    ).all()
    companies = (
        await session.scalars(
            select(Company)
            .where(or_(Company.code.ilike(like), Company.name.ilike(like), Company.eik.ilike(like)))
            .limit(4)
        )
    ).all()
    payments = (
        await session.execute(
            select(BankTransfer, Company.code)
            .outerjoin(Company, Company.id == BankTransfer.company_id)
            .where(
                or_(
                    BankTransfer.payer_name.ilike(like),
                    BankTransfer.beneficiary_name.ilike(like),
                    BankTransfer.reference.ilike(like),
                )
            )
            .order_by(BankTransfer.id.desc())
            .limit(5)
        )
    ).all()

    def money(v: Decimal, cur: str) -> str:
        return f"{v:,.2f} {cur}"

    groups = [
        {
            "title": "Clients",
            "items": [
                {
                    "label": c.name,
                    "url": f"/admin/clients/{c.id}",
                    "meta": "archived" if c.archived else (c.eik or ""),
                }
                for c in clients
            ],
        },
        {
            "title": "Invoices",
            "items": [
                {
                    "label": f"{inv.number or f'Draft #{inv.id}'} · {client}",
                    "url": f"/admin/invoices/{inv.id}",
                    "meta": " · ".join(
                        (code, money(inv.amount_gross, inv.currency), inv.status.value.lower())
                    ),
                }
                for inv, code, client in invoices
            ],
        },
        {
            "title": "Companies",
            "items": [
                {"label": f"{c.code} · {c.name}", "url": f"/admin/companies/{c.id}", "meta": ""}
                for c in companies
            ],
        },
        {
            "title": "Payments",
            "items": [
                {
                    "label": (bt.payer_name or bt.beneficiary_name or "Transfer")
                    + (f" · {bt.reference[:40]}" if bt.reference else ""),
                    "url": f"/admin/finance/transfer/{bt.id}",
                    "meta": f"{code or ''} · {money(bt.amount, bt.currency)}",
                }
                for bt, code in payments
            ],
        },
    ]
    return JSONResponse({"groups": [g for g in groups if g["items"]]})
