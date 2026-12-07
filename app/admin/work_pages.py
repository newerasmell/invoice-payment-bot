"""Day-to-day work in the browser: invoice drafts (create, edit, send to Telegram for
approval), recurring invoices, payments to make, the accountant's monthly package and
database backups (owners)."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from starlette.datastructures import FormData

from app import backups as bk
from app import exports
from app.admin import forms as f
from app.admin.auth import actor, require_owner
from app.admin.home import today_for
from app.admin.routes import DB, posted, redirect, render, router
from app.audit import audit
from app.db.models import (
    BankTransfer,
    Company,
    Counterparty,
    InstructionStatus,
    InvoiceStatus,
    InvoiceTemplate,
    PaymentInstruction,
    PaymentMatch,
    RecurringInvoice,
)
from app.invoices import completeness as comp
from app.invoices import recurring as rec
from app.invoices import service as svc

OPEN = (InstructionStatus.PROPOSED, InstructionStatus.APPROVED, InstructionStatus.AWAITING_BANK)


# --- shared invoice form ---------------------------------------------------------------


async def _choices(session: DB) -> dict[str, Any]:
    companies = (
        await session.scalars(
            select(Company).options(selectinload(Company.bank_accounts)).order_by(Company.code)
        )
    ).all()
    clients = (
        await session.scalars(
            select(Counterparty).where(Counterparty.archived.is_(False)).order_by(Counterparty.name)
        )
    ).all()
    from app.db.models import NotePreset

    presets = (await session.scalars(select(NotePreset).order_by(NotePreset.title))).all()
    return {"companies": companies, "clients": clients, "presets": presets}


def _form_lines(form: FormData) -> list[dict[str, str]]:
    cols = [
        form.getlist(k) for k in ("line_description", "line_quantity", "line_unit", "line_price")
    ]
    n = max((len(c) for c in cols), default=0)
    rows = []
    for i in range(n):
        d, q, u, p = (str(c[i]) if i < len(c) else "" for c in cols)
        rows.append({"description": d, "quantity": q, "unit": u, "unit_price": p})
    return rows


def _parse(form: FormData, errors: f.FormErrors) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key in ("issuer_id", "client_id"):
        try:
            data[key] = int(form.get(key) or 0)
        except ValueError:
            data[key] = 0
        if not data[key]:
            errors[key] = "Required"
    data["currency"] = f.currency(f.text(form, "currency"), errors)
    raw_vat = f.text(form, "vat_rate")
    data["vat_rate"] = f.percent(form, "vat_rate", errors) if raw_vat else None
    data["include_vat"] = f.checkbox(form, "include_vat")
    raw_due = f.text(form, "due_in_days")
    data["due_in_days"] = f.integer(form, "due_in_days", errors) if raw_due else None
    data["notes"] = f.text(form, "notes")
    data["rows"] = _form_lines(form)
    try:
        data["lines"] = rec.parse_lines(data["rows"])
    except rec.RecurringError as e:
        errors["lines"] = str(e)
        data["lines"] = []
    return data


async def _parties(session: DB, data: dict[str, Any], errors: f.FormErrors):  # noqa: ANN202
    issuer = await session.scalar(
        select(Company)
        .options(selectinload(Company.bank_accounts))
        .where(Company.id == data["issuer_id"])
    )
    client = await session.get(Counterparty, data["client_id"]) if data["client_id"] else None
    if data["issuer_id"] and issuer is None:
        errors["issuer_id"] = "Unknown company"
    if data["client_id"] and client is None:
        errors["client_id"] = "Unknown client"
    if issuer is not None and data.get("currency"):
        missing = comp.missing_issuer(issuer, data["currency"])
        if missing:
            errors["issuer_id"] = (
                f"{issuer.code} is missing: {', '.join(missing)} (fix it in Companies)"
            )
    if client is not None and comp.missing_client(client):
        errors["client_id"] = (
            f"The client is missing: {comp.labels(comp.missing_client(client))} (edit the client)"
        )
    return issuer, client


def _line_inputs(lines: list[dict[str, str]]) -> list[svc.LineInput]:
    return [
        svc.LineInput(
            x["description"], Decimal(x["quantity"]), Decimal(x["unit_price"]), x["unit"] or None
        )
        for x in lines
    ]


def _values_from_invoice(b: svc.InvoiceBundle) -> dict[str, Any]:
    inv = b.invoice
    return {
        "issuer_id": inv.issuer_id,
        "client_id": inv.counterparty_id,
        "currency": inv.currency,
        "vat_rate": inv.vat_rate,
        "include_vat": False,
        "due_in_days": (inv.due_date - inv.issue_date).days
        if inv.due_date and inv.issue_date
        else None,
        "notes": inv.notes,
        "rows": [
            {
                "description": ln.description,
                "quantity": f"{ln.quantity.normalize():f}",
                "unit": ln.unit or "",
                "unit_price": f"{ln.unit_price:f}",
            }
            for ln in sorted(b.invoice.lines, key=lambda x: x.position)
        ],
    }


# --- invoices in the browser -------------------------------------------------------------


@router.get("/invoices/new")
async def invoice_new(request: Request, session: DB) -> Response:
    qp = request.query_params
    values: dict[str, Any] = {
        "rows": [{"description": "", "quantity": "1", "unit": "", "unit_price": ""}]
    }
    if qp.get("client"):
        values["client_id"] = int(qp["client"]) if qp["client"].isdigit() else None
    ch = await _choices(session)
    if len(ch["companies"]) == 1:
        values["issuer_id"] = ch["companies"][0].id
        values["currency"] = ch["companies"][0].default_currency
    return render(request, "invoice_form.html", values=values, errors={}, invoice=None, **ch)


@router.post("/invoices/new")
async def invoice_create(request: Request, session: DB) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse(form, errors)
    issuer, client = await _parties(session, data, errors)
    if errors:
        return render(
            request,
            "invoice_form.html",
            422,
            values=data,
            errors=errors,
            invoice=None,
            **await _choices(session),
        )
    try:
        inv = await svc.create_draft(
            session,
            request.app.state.settings,
            issuer=issuer,
            client=client,
            lines=_line_inputs(data["lines"]),
            currency=data["currency"],
            vat_rate=data["vat_rate"],
            include_vat=data["include_vat"],
            due_in_days=data["due_in_days"],
            notes=data["notes"],
        )
    except svc.InvoiceError as e:
        errors["lines"] = str(e)
        return render(
            request,
            "invoice_form.html",
            422,
            values=data,
            errors=errors,
            invoice=None,
            **await _choices(session),
        )
    await session.flush()
    audit(
        session,
        actor(),
        "invoice.drafted",
        f"invoice:{inv.id}",
        {"gross": str(inv.amount_gross), "via": "admin"},
    )
    await session.commit()
    return redirect(
        f"/admin/invoices/{inv.id}",
        "Draft created. Send it to Telegram for approval when it looks right.",
        request,
    )


async def _bundle(session: DB, invoice_id: int) -> svc.InvoiceBundle:
    try:
        return await svc.load_bundle(session, invoice_id)
    except svc.InvoiceError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/invoices/{invoice_id:int}")
async def invoice_detail(request: Request, invoice_id: int, session: DB) -> Response:
    b = await _bundle(session, invoice_id)
    payments = (
        (
            await session.execute(
                select(BankTransfer)
                .join(PaymentMatch, PaymentMatch.transfer_id == BankTransfer.id)
                .where(PaymentMatch.invoice_id == invoice_id)
                .order_by(BankTransfer.booked_at)
            )
        )
        .scalars()
        .all()
    )
    settings = request.app.state.settings
    from app.db.models import InvoiceDelivery
    from app.delivery.service import client_channels
    from app.settings_store import env_code

    deliveries = (
        await session.scalars(
            select(InvoiceDelivery)
            .where(InvoiceDelivery.invoice_id == invoice_id)
            .order_by(InvoiceDelivery.id.desc())
        )
    ).all()
    from app.invoices import restyle as rs

    templates = (
        await session.scalars(
            select(InvoiceTemplate)
            .where(InvoiceTemplate.company_id == b.issuer.id, InvoiceTemplate.archived.is_(False))
            .order_by(InvoiceTemplate.id)
        )
    ).all()
    return render(
        request,
        "invoice_detail.html",
        templates=templates,
        restyle_blocked=rs.can_restyle(b.invoice),
        current_layout=(b.invoice.snapshot or {}).get("layout"),
        deliveries=deliveries,
        channels=client_channels(b),
        email_ready=settings.smtp_for(env_code(b.issuer.code)) is not None,
        dry_run=settings.dry_run,
        dry_run_email=settings.dry_run_email,
        b=b,
        inv=b.invoice,
        payments=payments,
        link=svc.public_url(settings, b.invoice),
        needs_two=svc.needs_two_approvals(b.invoice, settings),
        bot_ready=request.app.state.runtime.bot is not None,
    )


@router.get("/invoices/{invoice_id:int}/edit")
async def invoice_edit(request: Request, invoice_id: int, session: DB) -> Response:
    b = await _bundle(session, invoice_id)
    if b.invoice.status != InvoiceStatus.DRAFT:
        return redirect(f"/admin/invoices/{invoice_id}", "Only drafts can be edited.", request)
    return render(
        request,
        "invoice_form.html",
        values=_values_from_invoice(b),
        errors={},
        invoice=b.invoice,
        **await _choices(session),
    )


@router.post("/invoices/{invoice_id:int}/edit")
async def invoice_update(request: Request, invoice_id: int, session: DB) -> Response:
    form = await posted(request)
    b = await _bundle(session, invoice_id)
    errors = f.FormErrors()
    data = _parse(form, errors)
    issuer, client = await _parties(session, data, errors)
    if b.invoice.status != InvoiceStatus.DRAFT:
        errors["lines"] = "This invoice is no longer a draft"
    if not errors:
        try:
            await svc.update_draft(
                session,
                request.app.state.settings,
                b,
                issuer=issuer,
                client=client,
                lines=_line_inputs(data["lines"]),
                currency=data["currency"],
                vat_rate=data["vat_rate"],
                include_vat=data["include_vat"],
                due_in_days=data["due_in_days"],
                notes=data["notes"],
                actor=actor(),
            )
        except svc.InvoiceError as e:
            errors["lines"] = str(e)
    if errors:
        return render(
            request,
            "invoice_form.html",
            422,
            values=data,
            errors=errors,
            invoice=b.invoice,
            **await _choices(session),
        )
    await session.commit()
    return redirect(f"/admin/invoices/{invoice_id}", "Draft saved", request)


@router.post("/invoices/{invoice_id:int}/request-approval")
async def invoice_request_approval(request: Request, invoice_id: int, session: DB) -> Response:
    """Approval stays in Telegram: the draft goes to the issuer's approvers with its buttons."""
    from app.bot.approvals import approvers_for
    from app.bot.invoice_flow import send_draft_preview

    await posted(request)
    b = await _bundle(session, invoice_id)
    if b.invoice.status != InvoiceStatus.DRAFT:
        return redirect(f"/admin/invoices/{invoice_id}", "This invoice is not a draft.", request)
    runtime = request.app.state.runtime
    if runtime.bot is None:
        return redirect(
            f"/admin/invoices/{invoice_id}",
            "The Telegram bot is not connected (Settings → Telegram).",
            request,
        )
    db = request.app.state.db
    sent = 0
    for chat in await approvers_for(db, b.issuer):
        try:
            await send_draft_preview(
                runtime.bot, chat, db, invoice_id, header=f"🖥 Draft from the web admin ({actor()})"
            )
            sent += 1
        except Exception:  # noqa: BLE001 - a user who never started the bot
            pass
    audit(session, actor(), "invoice.approval_requested", f"invoice:{invoice_id}", {"sent": sent})
    await session.commit()
    msg = (
        f"Sent to {sent} approver(s) in Telegram."
        if sent
        else "No approver of this company could be reached in Telegram (Team)."
    )
    return redirect(f"/admin/invoices/{invoice_id}", msg, request)


@router.post("/invoices/{invoice_id:int}/send")
async def invoice_send(request: Request, invoice_id: int, session: DB) -> Response:
    """Send an approved invoice to the client (a person clicks; dry run is respected)."""
    from app.delivery.service import deliver

    await posted(request)
    b = await _bundle(session, invoice_id)
    resend = b.invoice.status != InvoiceStatus.APPROVED
    try:
        results = await deliver(
            session,
            request.app.state.settings,
            request.app.state.runtime.bot,
            b,
            operator_chat_id=None,
            resend=resend,
            actor=actor(),
        )
    except svc.InvoiceError as e:
        return redirect(f"/admin/invoices/{invoice_id}", str(e), request)
    await session.commit()
    words = {"sent": "sent", "dry_run": "dry run", "failed": "FAILED", "skipped": "skipped"}
    msg = "; ".join(
        f"{r.channel} {words.get(r.status, r.status)} → {r.recipient}"
        + (f" ({r.detail})" if r.detail else "")
        for r in results
    )
    return redirect(f"/admin/invoices/{invoice_id}", msg, request)


@router.post("/invoices/{invoice_id:int}/restyle")
async def invoice_restyle(request: Request, invoice_id: int, session: DB) -> Response:
    """Re-render an issued invoice with one of its company's current templates."""
    from app.invoices import restyle as rs

    form = await posted(request)
    b = await _bundle(session, invoice_id)
    try:
        raw = str(form.get("template_id") or "")
        tpl = await rs.template_for(session, b.issuer, int(raw) if raw.isdigit() else None)
        await rs.restyle(session, request.app.state.settings, b, tpl, actor())
    except svc.InvoiceError as e:
        return redirect(f"/admin/invoices/{invoice_id}", str(e), request)
    await session.commit()
    return redirect(
        f"/admin/invoices/{invoice_id}",
        f"{b.invoice.number} now uses the template {tpl.name}; the previous PDF is kept",
        request,
    )


@router.post("/companies/{company_id:int}/restyle")
async def company_restyle(request: Request, company_id: int, session: DB) -> Response:
    """Re-render all issued (non-imported) invoices of a company with one template."""
    from app.admin.routes import load_company
    from app.invoices import restyle as rs

    form = await posted(request)
    company = await load_company(session, company_id)
    try:
        raw = str(form.get("template_id") or "")
        tpl = await rs.template_for(session, company, int(raw) if raw.isdigit() else None)
        n = await rs.restyle_company(session, request.app.state.settings, company, tpl, actor())
    except svc.InvoiceError as e:
        return redirect(f"/admin/companies/{company_id}#templates", str(e), request)
    return redirect(
        f"/admin/companies/{company_id}#templates",
        f"{n} issued invoice(s) of {company.code} now use the template {tpl.name}",
        request,
    )


# --- recurring invoices --------------------------------------------------------------------


@router.get("/recurring")
async def recurring_index(request: Request, session: DB) -> Response:
    rows = (
        await session.execute(
            select(RecurringInvoice, Company.code, Counterparty.name)
            .join(Company, Company.id == RecurringInvoice.issuer_id)
            .join(Counterparty, Counterparty.id == RecurringInvoice.counterparty_id)
            .order_by(RecurringInvoice.enabled.desc(), RecurringInvoice.next_date)
        )
    ).all()

    def total(r: RecurringInvoice) -> Decimal:
        return sum((Decimal(x["quantity"]) * Decimal(x["unit_price"]) for x in r.lines), Decimal(0))

    return render(
        request,
        "recurring.html",
        section="recurring",
        rows=rows,
        total=total,
        schedules=rec.SCHEDULES,
    )


def _schedule(form: FormData, errors: f.FormErrors, today: date) -> dict[str, Any]:
    try:
        every = int(form.get("every_months") or 1)
    except ValueError:
        every = 0
    if every not in rec.SCHEDULES:
        errors["every_months"] = "Pick a schedule"
    day = f.integer(form, "day_of_month", errors, minimum=1)
    if day is not None and day > 28:
        errors["day_of_month"] = "Use a day from 1 to 28 (works in every month)"
    raw = f.text(form, "next_date")
    nxt = None
    if raw:
        try:
            nxt = date.fromisoformat(raw)
        except ValueError:
            errors["next_date"] = "Not a date"
    return {
        "every_months": every,
        "day_of_month": day,
        "next_date": nxt or (rec.first_date(today, day) if day else None),
        "enabled": f.checkbox(form, "enabled"),
    }


@router.get("/recurring/new")
async def recurring_new(request: Request, session: DB) -> Response:
    today = today_for(request)
    values: dict[str, Any] = {
        "rows": [
            {"description": "Services for {month}", "quantity": "1", "unit": "", "unit_price": ""}
        ],
        "every_months": 1,
        "day_of_month": 1,
        "enabled": True,
        "next_date": rec.first_date(today, 1),
    }
    if request.query_params.get("client", "").isdigit():
        values["client_id"] = int(request.query_params["client"])
    return render(
        request,
        "recurring_form.html",
        section="recurring",
        values=values,
        errors={},
        item=None,
        schedules=rec.SCHEDULES,
        **await _choices(session),
    )


async def _save_recurring(request: Request, session: DB, item: RecurringInvoice | None) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse(form, errors)
    data.update(_schedule(form, errors, today_for(request)))
    await _parties(session, data, errors)
    if errors:
        return render(
            request,
            "recurring_form.html",
            422,
            section="recurring",
            values=data,
            errors=errors,
            item=item,
            schedules=rec.SCHEDULES,
            **await _choices(session),
        )
    new = item is None
    if new:
        item = RecurringInvoice(created_by=actor())
        session.add(item)
    item.issuer_id, item.counterparty_id = data["issuer_id"], data["client_id"]
    item.currency, item.vat_rate, item.include_vat = (
        data["currency"],
        data["vat_rate"],
        data["include_vat"],
    )
    item.due_in_days, item.notes, item.lines = data["due_in_days"], data["notes"], data["lines"]
    item.every_months, item.day_of_month = data["every_months"], data["day_of_month"]
    item.next_date, item.enabled = data["next_date"], data["enabled"]
    await session.flush()
    audit(
        session,
        actor(),
        "recurring.created" if new else "recurring.updated",
        f"recurring:{item.id}",
        {"every_months": item.every_months, "next_date": str(item.next_date)},
    )
    await session.commit()
    return redirect("/admin/recurring", "Recurring invoice saved", request)


@router.post("/recurring/new")
async def recurring_create(request: Request, session: DB) -> Response:
    return await _save_recurring(request, session, None)


async def _recurring(session: DB, item_id: int) -> RecurringInvoice:
    item = await session.get(RecurringInvoice, item_id)
    if item is None:
        raise HTTPException(404, "Not found")
    return item


@router.get("/recurring/{item_id:int}")
async def recurring_edit(request: Request, item_id: int, session: DB) -> Response:
    item = await _recurring(session, item_id)
    values = {
        "issuer_id": item.issuer_id,
        "client_id": item.counterparty_id,
        "currency": item.currency,
        "vat_rate": item.vat_rate,
        "include_vat": item.include_vat,
        "due_in_days": item.due_in_days,
        "notes": item.notes,
        "rows": item.lines,
        "every_months": item.every_months,
        "day_of_month": item.day_of_month,
        "next_date": item.next_date,
        "enabled": item.enabled,
    }
    return render(
        request,
        "recurring_form.html",
        section="recurring",
        values=values,
        errors={},
        item=item,
        schedules=rec.SCHEDULES,
        **await _choices(session),
    )


@router.post("/recurring/{item_id:int}")
async def recurring_update(request: Request, item_id: int, session: DB) -> Response:
    return await _save_recurring(request, session, await _recurring(session, item_id))


@router.post("/recurring/{item_id:int}/delete")
async def recurring_delete(request: Request, item_id: int, session: DB) -> Response:
    await posted(request)
    item = await _recurring(session, item_id)
    audit(session, actor(), "recurring.deleted", f"recurring:{item.id}", {})
    await session.delete(item)
    await session.commit()
    return redirect("/admin/recurring", "Recurring invoice deleted", request)


@router.post("/recurring/{item_id:int}/run")
async def recurring_run(request: Request, item_id: int, session: DB) -> Response:
    """Create the next draft now (e.g. to check it), and move the schedule on."""
    await posted(request)
    item = await _recurring(session, item_id)
    try:
        inv_id = await rec.create_draft_for(
            session, request.app.state.settings, item, item.next_date
        )
    except (rec.RecurringError, svc.InvoiceError) as e:
        await session.rollback()
        return redirect("/admin/recurring", f"Could not create the draft: {e}", request)
    item.last_invoice_id, item.last_error = inv_id, None
    item.next_date = rec.add_months(item.next_date, item.every_months, item.day_of_month)
    await session.commit()
    return redirect(
        f"/admin/invoices/{inv_id}",
        "Draft created from the schedule; the next one moves on.",
        request,
    )


# --- payments to make ------------------------------------------------------------------------


@router.get("/payables")
async def payables(request: Request, session: DB) -> Response:
    show = request.query_params.get("show") or "open"
    q = (
        select(PaymentInstruction, Company.code)
        .join(Company, Company.id == PaymentInstruction.from_company_id)
        .order_by(
            PaymentInstruction.due_date.is_(None),
            PaymentInstruction.due_date,
            PaymentInstruction.id.desc(),
        )
        .limit(500)
    )
    if show == "open":
        q = q.where(PaymentInstruction.status.in_(OPEN))
    elif show == "done":
        q = q.where(PaymentInstruction.status == InstructionStatus.EXECUTED)
    elif show == "cancelled":
        q = q.where(PaymentInstruction.status == InstructionStatus.CANCELLED)
    rows = (await session.execute(q)).all()
    totals: dict[str, Decimal] = {}
    for pi, _ in rows:
        if pi.status in OPEN:
            totals[pi.currency] = totals.get(pi.currency, Decimal("0.00")) + pi.amount
    counts = dict(
        (
            await session.execute(
                select(PaymentInstruction.status, func.count()).group_by(PaymentInstruction.status)
            )
        ).all()
    )
    return render(
        request,
        "payables.html",
        section="payables",
        rows=rows,
        show=show,
        totals=totals,
        open_count=sum(v for k, v in counts.items() if k in OPEN),
        today=today_for(request),
        OPEN=OPEN,
    )


@router.post("/payables/{item_id:int}/cancel")
async def payable_cancel(request: Request, item_id: int, session: DB) -> Response:
    from app.payments import instructions

    await posted(request)
    pi = await session.get(PaymentInstruction, item_id)
    if pi is None:
        raise HTTPException(404)
    if pi.status not in OPEN:
        return redirect(
            "/admin/payables", "Only open payment instructions can be cancelled.", request
        )
    await instructions.cancel(session, pi, actor())
    await session.commit()
    return redirect("/admin/payables", "Payment instruction cancelled", request)


@router.get("/payables/{item_id:int}/document")
async def payable_document(request: Request, item_id: int, session: DB) -> Response:
    pi = await session.get(PaymentInstruction, item_id)
    if pi is None or not pi.document_path:
        raise HTTPException(404)
    root = request.app.state.settings.uploads_dir.resolve()
    path = (root / pi.document_path).resolve()  # an absolute stored path stays absolute
    if root not in path.parents or not path.is_file():  # only files under the uploads folder
        raise HTTPException(404)
    return FileResponse(path, filename=path.name, content_disposition_type="inline")


# --- accountant's monthly package ---------------------------------------------------------------


@router.get("/export")
async def export_page(request: Request, session: DB) -> Response:
    today = today_for(request)
    last = today.replace(day=1) - timedelta(days=1)
    companies = (await session.scalars(select(Company).order_by(Company.code))).all()
    return render(
        request, "export.html", section="export", companies=companies, default=last, today=today
    )


@router.get("/export.zip")
async def export_zip(request: Request, session: DB) -> Response:
    qp = request.query_params
    try:
        year, month = (int(x) for x in (qp.get("month") or "").split("-"))
        date(year, month, 1)
    except ValueError:
        raise HTTPException(400, "Pick a month") from None
    company_id = int(qp["company"]) if (qp.get("company") or "").isdigit() else None
    data, counts = await exports.month_package(session, year, month, company_id)
    code = ""
    if company_id:
        co = await session.get(Company, company_id)
        code = f"-{co.code}" if co else ""
    audit(
        session,
        actor(),
        "export.downloaded",
        None,
        {"month": f"{year}-{month:02d}", "company_id": company_id, **counts},
    )
    await session.commit()
    return Response(
        data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="ledgerhand-{year}-{month:02d}{code}.zip"'
        },
    )


# --- backups (owners) -----------------------------------------------------------------------------

OWNER = [Depends(require_owner)]


@router.get("/backups", dependencies=OWNER)
async def backups_page(request: Request) -> Response:
    settings = request.app.state.settings
    return render(
        request,
        "backups.html",
        section="backups",
        items=bk.list_backups(settings),
        folder=bk.backup_dir(settings),
        keep=settings.backup_keep,
        enabled=settings.backups_enabled,
        supported=bk.database_path(settings) is not None,
    )


@router.post("/backups", dependencies=OWNER)
async def backup_now(request: Request, session: DB) -> Response:
    await posted(request)
    try:
        b = await bk.make_backup(request.app.state.settings)
    except bk.BackupError as e:
        return redirect("/admin/backups", f"Backup failed: {e}", request)
    audit(session, actor(), "backup.created", None, {"name": b.name, "size": b.size})
    await session.commit()
    return redirect("/admin/backups", f"Backup {b.name} written", request)


@router.get("/backups/{name}", dependencies=OWNER)
async def backup_download(request: Request, name: str, session: DB) -> Response:
    b = bk.find(request.app.state.settings, name)
    if b is None:
        raise HTTPException(404)
    audit(session, actor(), "backup.downloaded", None, {"name": b.name})
    await session.commit()
    return FileResponse(b.path, filename=b.name, media_type="application/gzip")
