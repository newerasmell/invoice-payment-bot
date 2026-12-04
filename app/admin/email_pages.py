"""Admin → Settings → Email (owners): the SMTP account each company sends invoices from, the
subject and message clients receive, a preview and a test email."""

from datetime import date, timedelta
from decimal import Decimal

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import settings_store as store
from app.admin import forms as f
from app.admin.auth import actor, require_owner
from app.admin.routes import DB, posted, redirect, render, router
from app.audit import audit
from app.db.models import Company, Counterparty, Invoice, InvoiceStatus
from app.delivery import messages
from app.delivery.email import send_email

OWNER = [Depends(require_owner)]
PROVIDERS = {
    "gmail": ("Gmail / Google Workspace", "smtp.gmail.com", 465),
    "microsoft": ("Microsoft 365 / Outlook", "smtp.office365.com", 587),
    "hostinger": ("Hostinger email", "smtp.hostinger.com", 465),
    "zoho": ("Zoho Mail (EU)", "smtp.zoho.eu", 465),
}


async def _company(session: DB, company_id: int) -> Company:
    c = await session.scalar(
        select(Company).options(selectinload(Company.bank_accounts)).where(Company.id == company_id)
    )
    if c is None:
        raise HTTPException(404)
    return c


async def _sample(session: DB, company: Company) -> tuple[Invoice, Counterparty]:
    """The company's latest issued invoice for the preview, or a made-up one."""
    inv = await session.scalar(
        select(Invoice)
        .where(
            Invoice.issuer_id == company.id,
            Invoice.number.is_not(None),
            Invoice.status != InvoiceStatus.DRAFT,
        )
        .order_by(Invoice.id.desc())
        .limit(1)
    )
    if inv is not None:
        client = await session.get(Counterparty, inv.counterparty_id)
        if client is not None:
            return inv, client
    today = date.today()
    bank = company.bank_accounts[0] if company.bank_accounts else None
    sample = Invoice(
        number="SAMPLE-0001",
        amount_gross=Decimal("1200.00"),
        currency=company.default_currency,
        issue_date=today,
        due_date=today + timedelta(days=company.default_payment_terms_days or 14),
        kind="invoice",
        snapshot={"bank": {"iban": bank.iban, "bic": bank.bic}} if bank else {},
    )
    return sample, Counterparty(name="Sample Client Ltd", contact_name="Jane Smith")


async def _page(request: Request, session: DB, company: Company, status: int = 200, **ctx):  # noqa: ANN003, ANN202
    settings = request.app.state.settings
    code = store.env_code(company.code)
    values = await store.load(session)
    inv, client = await _sample(session, company)
    link = "https://example.com/i/sample-link"
    return render(
        request,
        "email_setup.html",
        status,
        section="settings",
        company=company,
        code=code,
        account=settings.smtp_for(code),
        saved={
            k: values.get(f"smtp.{code}.{k}", "") for k, _, kind in store.SMTP if kind != "secret"
        },
        password_saved=f"smtp.{code}.password" in values,
        subject_tpl=values.get(f"email.{code}.subject") or messages.DEFAULT_SUBJECT,
        body_tpl=values.get(f"email.{code}.body") or messages.DEFAULT_BODY,
        placeholders=messages.PLACEHOLDERS,
        providers=PROVIDERS,
        preview_subject=messages.subject(inv, company, settings),
        preview_html=messages.html(inv, company, client, link, settings),
        preview_client=client.email or client.name,
        me=getattr(request.state, "user", None),
        **ctx,
    )


@router.get("/email/{company_id:int}", dependencies=OWNER)
async def email_setup(request: Request, company_id: int, session: DB) -> Response:
    return await _page(request, session, await _company(session, company_id))


@router.post("/email/{company_id:int}", dependencies=OWNER)
async def email_save(request: Request, company_id: int, session: DB) -> Response:
    form = await posted(request)
    company = await _company(session, company_id)
    code = store.env_code(company.code)
    who = actor()
    what = form.get("what") or request.query_params.get("what")
    if what == "remove":
        await store.clear_prefix(session, f"smtp.{code}.", who)
        msg = "Email account removed"
    elif what == "texts":
        for key, _ in store.EMAIL_TEXT:
            value = (form.get(key) or "").strip()
            default = messages.DEFAULT_SUBJECT if key == "subject" else messages.DEFAULT_BODY
            if value.replace("\r\n", "\n") == default:
                value = ""
            await store.save(session, f"email.{code}.{key}", value[:4000], secret=False, actor=who)
        msg = "Message saved"
    else:
        errors = []
        port = f.text(form, "port") or ""
        if port and not port.isdigit():
            errors.append("the port must be a number")
        for key in ("from", "bcc", "user"):
            v = f.text(form, key)
            if v and key != "user" and not f.EMAIL.match(v):
                errors.append(f"{key} is not an email address")
        if errors:
            return await _page(request, session, company, 422, error="; ".join(errors).capitalize())
        for name, _, kind in store.SMTP:
            value = f.text(form, name) or ""
            if kind == "secret" and not value:
                continue  # blank = keep the saved one
            await store.save(
                session, f"smtp.{code}.{name}", value, secret=kind == "secret", actor=who
            )
        msg = "Email account saved. Send a test email to check it."
    await session.commit()
    await request.app.state.runtime.reload_settings()
    return redirect(f"/admin/email/{company.id}", msg, request)


@router.post("/email/{company_id:int}/test", dependencies=OWNER)
async def email_test(request: Request, company_id: int, session: DB) -> Response:
    form = await posted(request)
    company = await _company(session, company_id)
    settings = request.app.state.settings
    to = f.text(form, "to") or ""
    if not f.EMAIL.match(to):
        return redirect(
            f"/admin/email/{company.id}", "Enter the address to send the test to", request
        )
    account = settings.smtp_for(store.env_code(company.code))
    inv, client = await _sample(session, company)
    try:
        await send_email(
            account,
            sender_name=company.legal_name or company.name,
            to=to,
            subject=f"[TEST] {messages.subject(inv, company, settings)}",
            text=messages.body(inv, company, client, None, settings),
            html=messages.html(inv, company, client, None, settings),
            reply_to=company.email_from,
        )
    except Exception as e:  # noqa: BLE001 - shown to the owner so they can fix the settings
        audit(
            session, actor(), "email.test_failed", f"company:{company.id}", {"error": str(e)[:200]}
        )
        await session.commit()
        return await _page(
            request, session, company, 400, error=f"The test failed: {type(e).__name__}: {e}"[:400]
        )
    audit(session, actor(), "email.tested", f"company:{company.id}", {"to": to})
    await session.commit()
    return redirect(
        f"/admin/email/{company.id}",
        f"Test email sent to {to}. Check the inbox (and spam).",
        request,
    )
