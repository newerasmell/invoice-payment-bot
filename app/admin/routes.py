import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.datastructures import FormData, UploadFile

from app import invites
from app import settings_store as store
from app.admin import forms as f
from app.admin.auth import (
    actor,
    check_csrf,
    csrf_token,
    require_admin,
)
from app.audit import audit
from app.bank.base import BankError
from app.bank.paynetics import PayneticsClient
from app.companies import counterparty_for_company, default_bank_account
from app.config import Settings
from app.db.models import (
    AllowedUser,
    AuditLog,
    BankTransfer,
    Company,
    CompanyBankAccount,
    Contract,
    Counterparty,
    FeeRuleType,
    Invoice,
    InvoiceRequest,
    InvoiceStatus,
    InvoiceTemplate,
    NotePreset,
    Rule,
    RuleRun,
    RuleType,
    UserRole,
)
from app.invoices import service as inv_svc
from app.invoices.options import FONTS, LAYOUTS, TemplateOptions
from app.invoices.render import render_invoice_html
from app.invoices.view import sample_invoice
from app.redact import redact_iban
from app.rules.engine import PAYOUT_MODES

log = logging.getLogger(__name__)
LOGO_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/svg+xml": ".svg"}
MAX_LOGO_BYTES = 1_000_000

STATIC_DIR = Path(__file__).parent / "static"
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["redact_iban"] = redact_iban
templates.env.globals["LAYOUTS"] = LAYOUTS
templates.env.globals["FONTS"] = FONTS
templates.env.globals["PAYOUT_MODES"] = PAYOUT_MODES
templates.env.filters["env_code"] = lambda code: (code or "").upper().replace("-", "_")


def _today():  # noqa: ANN202
    from datetime import date

    return date.today()


def _asset_version() -> str:
    import hashlib

    h = hashlib.sha256()
    for name in ("admin.css", "admin.js"):
        h.update((STATIC_DIR / name).read_bytes())
    return h.hexdigest()[:10]


templates.env.globals["ASSET_V"] = _asset_version()
templates.env.filters["money"] = lambda v: "" if v is None else f"{v:,.2f}"

public = APIRouter(prefix="/admin")
router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.db.session() as s:
        yield s


DB = Annotated[AsyncSession, Depends(get_session)]
Cfg = Annotated[Settings, Depends(get_settings)]


def _mailbox_status(settings: Settings, code: str) -> dict[str, Any]:
    from app.inbox.service import STATUS

    key = _env_code(code)
    st = STATUS.get(key)
    return {
        "configured": key in settings.imap_mailboxes(),
        "checked_at": st.checked_at if st else None,
        "error": st.error if st else None,
    }


def render(request: Request, name: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("flash", request.session.pop("flash", None))
    ctx["csrf"] = csrf_token(request)
    ctx.setdefault("me", getattr(request.state, "user", None))
    ctx.setdefault("mailbox_status", lambda code: _mailbox_status(request.app.state.settings, code))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def redirect(url: str, flash: str | None = None, request: Request | None = None) -> Response:
    if flash and request is not None:
        request.session["flash"] = flash
    return RedirectResponse(url, status_code=303)


async def posted(request: Request) -> FormData:
    form = await request.form()
    check_csrf(request, form)
    return form


async def load_company(session: AsyncSession, company_id: int) -> Company:
    company = await session.scalar(
        select(Company)
        .options(selectinload(Company.bank_accounts), selectinload(Company.templates))
        .where(Company.id == company_id)
    )
    if company is None:
        raise HTTPException(404, "Company not found")
    return company


# --- auth -----------------------------------------------------------------------


# --- companies ------------------------------------------------------------------


async def all_companies(session: AsyncSession) -> list[Company]:
    return list(
        (
            await session.scalars(
                select(Company)
                .options(selectinload(Company.bank_accounts), selectinload(Company.templates))
                .order_by(Company.code)
            )
        ).all()
    )


@router.get("/companies")
async def companies_index(request: Request, session: DB) -> Response:
    return render(request, "companies.html", companies=await all_companies(session))


async def _checklist(request: Request, session: DB, companies: list) -> list[dict] | None:
    """Setup steps for a new installation; None once everything is done."""
    from app.invoices import completeness as comp

    settings: Settings = request.app.state.settings
    runtime = request.app.state.runtime
    user = getattr(request.state, "user", None)
    creds = settings.paynetics_credentials()
    team = await session.scalar(select(func.count(AllowedUser.id)))
    steps = [
        ("Your account", user is not None, "/admin/account"),
        ("Two-step sign-in (2FA)", bool(user and user.totp_enabled), "/admin/account#2fa"),
        (
            "Company profile complete",
            any(not comp.missing_issuer(c, c.default_currency) for c in companies),
            "/admin/companies/new" if not companies else f"/admin/companies/{companies[0].id}",
        ),
        (
            "Bank connected",
            any(store.env_code(c.code) in creds for c in companies)
            or settings.bank_provider.value == "mock",
            "/admin/settings#paynetics",
        ),
        ("Telegram bot", runtime.bot_username is not None, "/admin/settings#telegram"),
        ("Team invited", (team or 0) > 0, "/admin/team#invite"),
    ]
    out = [{"label": a, "done": b, "url": c} for a, b, c in steps]
    return None if all(x["done"] for x in out) else out


_PROFILE_TEXT = (
    "name",
    "legal_name",
    "eik",
    "vat_id",
    "address",
    "city",
    "country",
    "manager",
    "phone",
    "website",
    "email_from",
    "no_vat_note",
)


def _parse_company(form: FormData, errors: f.FormErrors) -> dict[str, Any]:
    data: dict[str, Any] = {k: f.text(form, k) for k in _PROFILE_TEXT}
    if not data["name"]:
        errors["name"] = "Required"
    data["code"] = f.company_code(f.text(form, "code"), errors)
    data["invoice_prefix"] = f.text(form, "invoice_prefix") or ""
    data["invoice_next_number"] = f.integer(form, "invoice_next_number", errors, minimum=1)
    raw_digits = f.text(form, "invoice_number_digits")
    data["invoice_number_digits"] = None
    if raw_digits:
        digits = f.integer(form, "invoice_number_digits", errors, minimum=1)
        if digits is not None and digits > 12:
            errors["invoice_number_digits"] = "At most 12"
        data["invoice_number_digits"] = None if digits == 10 else digits
    if len(data["invoice_prefix"]) > 16:
        errors["invoice_prefix"] = "At most 16 characters"
    data["default_currency"] = f.currency(
        f.text(form, "default_currency"), errors, "default_currency"
    )
    data["default_vat_rate"] = f.percent(form, "default_vat_rate", errors)
    data["default_payment_terms_days"] = f.integer(form, "default_payment_terms_days", errors)
    return data


@router.get("/companies/new")
async def company_new(request: Request) -> Response:
    blank = Company(
        invoice_next_number=1,
        default_currency="EUR",
        default_vat_rate=20,
        default_payment_terms_days=14,
        invoice_prefix="",
    )
    return render(request, "company_form.html", company=blank, values={}, errors={})


@router.post("/companies/new")
async def company_create(request: Request, session: DB) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_company(form, errors)
    if not errors and await session.scalar(select(Company.id).where(Company.code == data["code"])):
        errors["code"] = "Another company already uses this code"
    if errors:
        return render(
            request, "company_form.html", 422, company=Company(), values=dict(form), errors=errors
        )
    company = Company(**data)
    session.add(company)
    await session.flush()
    audit(session, actor(), "company.created", f"company:{company.id}", {"code": company.code})
    await session.commit()
    return redirect(f"/admin/companies/{company.id}", "Company created", request)


@router.get("/companies/{company_id}")
async def company_edit(request: Request, company_id: int, session: DB) -> Response:
    from app.invoices import numbering

    company = await load_company(session, company_id)
    return render(
        request,
        "company_form.html",
        company=company,
        values={},
        errors={},
        numbering=await numbering.suggestion(session, company),
        next_label=inv_svc.number_for(company, company.invoice_next_number),
    )


@router.post("/companies/{company_id}/numbering")
async def company_numbering(request: Request, company_id: int, session: DB) -> Response:
    """Continue the series of the company's latest issued (e.g. imported) invoice."""
    from app.invoices import numbering

    await posted(request)
    company = await load_company(session, company_id)
    sug = await numbering.suggestion(session, company)
    if sug is None:
        return redirect(
            f"/admin/companies/{company.id}", "Numbering is already up to date", request
        )
    numbering.apply(company, sug, actor(), session)
    await session.commit()
    return redirect(
        f"/admin/companies/{company.id}", f"The next invoice will be {sug.example}", request
    )


@router.post("/companies/{company_id}")
async def company_update(request: Request, company_id: int, session: DB) -> Response:
    company = await load_company(session, company_id)
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_company(form, errors)
    if (
        not errors
        and data["code"] != company.code
        and await session.scalar(select(Company.id).where(Company.code == data["code"]))
    ):
        errors["code"] = "Another company already uses this code"
    if errors:
        return render(
            request, "company_form.html", 422, company=company, values=dict(form), errors=errors
        )
    changed = {k: str(v) for k, v in data.items() if getattr(company, k) != v}
    for k, v in data.items():
        setattr(company, k, v)
    audit(session, actor(), "company.updated", f"company:{company.id}", changed)
    await session.commit()
    return redirect(f"/admin/companies/{company.id}", "Profile saved", request)


@router.post("/companies/{company_id}/logo")
async def company_logo_upload(
    request: Request, company_id: int, session: DB, settings: Cfg
) -> Response:
    company = await load_company(session, company_id)
    form = await posted(request)
    upload = form.get("logo")
    url = f"/admin/companies/{company.id}"
    if not isinstance(upload, UploadFile) or not upload.filename:
        return redirect(url, "Choose an image file first", request)
    ext = LOGO_TYPES.get(upload.content_type or "")
    if ext is None:
        return redirect(url, "Logo must be PNG, JPG or SVG", request)
    content = await upload.read(MAX_LOGO_BYTES + 1)
    if len(content) > MAX_LOGO_BYTES:
        return redirect(url, "Logo must be under 1 MB", request)
    folder = settings.uploads_dir / "logos"
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    path = folder / f"company-{company.id}-{secrets.token_hex(4)}{ext}"
    await asyncio.to_thread(path.write_bytes, content)
    old = company.logo_path
    company.logo_path = str(path)
    audit(session, actor(), "company.logo_uploaded", f"company:{company.id}", {"path": str(path)})
    await session.commit()
    if old:
        await asyncio.to_thread(Path(old).unlink, missing_ok=True)
    return redirect(url, "Logo updated", request)


@router.post("/companies/{company_id}/logo/delete")
async def company_logo_delete(request: Request, company_id: int, session: DB) -> Response:
    company = await load_company(session, company_id)
    await posted(request)
    old, company.logo_path = company.logo_path, None
    audit(session, actor(), "company.logo_removed", f"company:{company.id}")
    await session.commit()
    if old:
        await asyncio.to_thread(Path(old).unlink, missing_ok=True)
    return redirect(f"/admin/companies/{company.id}", "Logo removed", request)


@router.get("/companies/{company_id}/logo")
async def company_logo(company_id: int, session: DB) -> Response:
    company = await load_company(session, company_id)
    if not company.logo_path or not await asyncio.to_thread(Path(company.logo_path).is_file):
        raise HTTPException(404)
    return FileResponse(company.logo_path)


# --- bank accounts ----------------------------------------------------------------


def _parse_account(form: FormData, errors: f.FormErrors) -> dict[str, Any]:
    label = f.text(form, "label")
    if not label:
        errors["label"] = "Required"
    return {
        "label": label,
        "currency": f.currency(f.text(form, "currency"), errors),
        "iban": f.iban(f.text(form, "iban"), errors),
        "bic": f.bic(f.text(form, "bic"), errors),
        "bank_name": f.text(form, "bank_name"),
        "bank_account_ref": f.text(form, "bank_account_ref"),
        "is_default": f.checkbox(form, "is_default"),
    }


def _apply_default(company: Company, account: CompanyBankAccount) -> None:
    """Only one default account per currency."""
    if account.is_default:
        for other in company.bank_accounts:
            if other is not account and other.currency == account.currency:
                other.is_default = False


@router.get("/companies/{company_id}/accounts/new")
async def account_new(request: Request, company_id: int, session: DB) -> Response:
    company = await load_company(session, company_id)
    account = CompanyBankAccount(
        currency=company.default_currency, is_default=not company.bank_accounts
    )
    return render(
        request, "account_form.html", company=company, account=account, values={}, errors={}
    )


@router.post("/companies/{company_id}/accounts/new")
async def account_create(request: Request, company_id: int, session: DB) -> Response:
    company = await load_company(session, company_id)
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_account(form, errors)
    if errors:
        return render(
            request,
            "account_form.html",
            422,
            company=company,
            account=CompanyBankAccount(),
            values=dict(form),
            errors=errors,
        )
    account = CompanyBankAccount(**data)
    company.bank_accounts.append(account)
    _apply_default(company, account)
    await session.flush()
    audit(
        session,
        actor(),
        "bank_account.created",
        f"bank_account:{account.id}",
        {"company": company.code, "iban": redact_iban(account.iban)},
    )
    await session.commit()
    return redirect(f"/admin/companies/{company.id}#accounts", "Bank account added", request)


def _find_account(company: Company, account_id: int) -> CompanyBankAccount:
    account = next((a for a in company.bank_accounts if a.id == account_id), None)
    if account is None:
        raise HTTPException(404, "Bank account not found")
    return account


@router.get("/companies/{company_id}/accounts/{account_id}")
async def account_edit(request: Request, company_id: int, account_id: int, session: DB) -> Response:
    company = await load_company(session, company_id)
    account = _find_account(company, account_id)
    return render(
        request, "account_form.html", company=company, account=account, values={}, errors={}
    )


@router.post("/companies/{company_id}/accounts/{account_id}")
async def account_update(
    request: Request, company_id: int, account_id: int, session: DB
) -> Response:
    company = await load_company(session, company_id)
    account = _find_account(company, account_id)
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_account(form, errors)
    if errors:
        return render(
            request,
            "account_form.html",
            422,
            company=company,
            account=account,
            values=dict(form),
            errors=errors,
        )
    for k, v in data.items():
        setattr(account, k, v)
    _apply_default(company, account)
    audit(
        session,
        actor(),
        "bank_account.updated",
        f"bank_account:{account.id}",
        {"company": company.code, "iban": redact_iban(account.iban)},
    )
    await session.commit()
    return redirect(f"/admin/companies/{company.id}#accounts", "Bank account saved", request)


@router.post("/companies/{company_id}/accounts/{account_id}/delete")
async def account_delete(
    request: Request, company_id: int, account_id: int, session: DB
) -> Response:
    company = await load_company(session, company_id)
    account = _find_account(company, account_id)
    await posted(request)
    await session.delete(account)
    audit(
        session,
        actor(),
        "bank_account.deleted",
        f"bank_account:{account_id}",
        {"company": company.code, "iban": redact_iban(account.iban)},
    )
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return redirect(
            f"/admin/companies/{company_id}#accounts",
            "This account is used by existing invoices and cannot be deleted",
            request,
        )
    return redirect(f"/admin/companies/{company_id}#accounts", "Bank account deleted", request)


# --- invoice templates -------------------------------------------------------------


def _options_from_form(form: FormData) -> tuple[str, TemplateOptions | None, dict[str, str]]:
    layout = f.text(form, "layout") or "classic"
    raw = {
        "accent_color": f.text(form, "accent_color") or "",
        "font": f.text(form, "font") or "",
        "title": f.text(form, "title") or "INVOICE",
        "logo_position": f.text(form, "logo_position") or "left",
        "header_note": f.text(form, "header_note") or "",
        "footer_note": f.text(form, "footer_note") or "",
        "subtitle": f.text(form, "subtitle") or "",
        **{
            k: f.checkbox(form, k)
            for k in (
                "show_bank_details",
                "show_vat_breakdown",
                "show_signature",
                "show_due_date",
                "show_line_numbers",
                "show_amount_in_words",
                "show_company_footer",
            )
        },
    }
    errors: dict[str, str] = {}
    if layout not in LAYOUTS:
        errors["layout"] = "Unknown layout"
    try:
        options = TemplateOptions.model_validate(raw)
    except ValidationError as e:
        for err in e.errors():
            errors[str(err["loc"][0])] = err["msg"].removeprefix("Value error, ")
        options = None
    return layout, options, errors


async def _load_template(session: AsyncSession, template_id: int) -> InvoiceTemplate:
    tpl = await session.get(InvoiceTemplate, template_id)
    if tpl is None:
        raise HTTPException(404, "Template not found")
    return tpl


@router.post("/companies/{company_id}/templates/new")
async def template_create(request: Request, company_id: int, session: DB) -> Response:
    company = await load_company(session, company_id)
    form = await posted(request)
    base_name = f.text(form, "name") or "New template"
    names = {t.name for t in company.templates}
    name, n = base_name, 2
    while name in names:
        name, n = f"{base_name} ({n})", n + 1
    tpl = InvoiceTemplate(name=name, layout="classic", options=TemplateOptions().model_dump())
    company.templates.append(tpl)
    await session.flush()
    if company.default_template_id is None:
        company.default_template_id = tpl.id
    audit(session, actor(), "template.created", f"template:{tpl.id}", {"company": company.code})
    await session.commit()
    return redirect(f"/admin/templates/{tpl.id}")


@router.get("/templates/{template_id}")
async def template_edit(request: Request, template_id: int, session: DB) -> Response:
    tpl = await _load_template(session, template_id)
    company = await load_company(session, tpl.company_id)
    options = TemplateOptions.parse_lenient(tpl.options)
    return render(request, "template_editor.html", company=company, tpl=tpl, o=options, errors={})


@router.post("/templates/{template_id}")
async def template_update(request: Request, template_id: int, session: DB) -> Response:
    tpl = await _load_template(session, template_id)
    company = await load_company(session, tpl.company_id)
    form = await posted(request)
    name = f.text(form, "name")
    layout, options, errors = _options_from_form(form)
    if not name:
        errors["name"] = "Required"
    elif any(t.name == name and t.id != tpl.id for t in company.templates):
        errors["name"] = "This company already has a template with this name"
    if errors or options is None:
        shown = options or TemplateOptions.parse_lenient(dict(form))
        return render(
            request, "template_editor.html", 422, company=company, tpl=tpl, o=shown, errors=errors
        )
    tpl.name, tpl.layout, tpl.options = name, layout, options.model_dump()
    if f.checkbox(form, "make_default"):
        company.default_template_id = tpl.id
    audit(
        session,
        actor(),
        "template.updated",
        f"template:{tpl.id}",
        {"layout": layout, "options": tpl.options},
    )
    await session.commit()
    return redirect(f"/admin/templates/{tpl.id}", "Template saved", request)


@router.post("/templates/{template_id}/duplicate")
async def template_duplicate(request: Request, template_id: int, session: DB) -> Response:
    tpl = await _load_template(session, template_id)
    company = await load_company(session, tpl.company_id)
    await posted(request)
    names = {t.name for t in company.templates}
    name, n = f"{tpl.name} (copy)", 2
    while name in names:
        name, n = f"{tpl.name} (copy {n})", n + 1
    copy = InvoiceTemplate(name=name, layout=tpl.layout, options=dict(tpl.options))
    company.templates.append(copy)
    await session.flush()
    audit(session, actor(), "template.duplicated", f"template:{copy.id}", {"from": tpl.id})
    await session.commit()
    return redirect(f"/admin/templates/{copy.id}", f"Copied as “{name}”", request)


@router.post("/templates/{template_id}/archive")
async def template_archive(request: Request, template_id: int, session: DB) -> Response:
    tpl = await _load_template(session, template_id)
    company = await load_company(session, tpl.company_id)
    await posted(request)
    tpl.archived = not tpl.archived
    if tpl.archived and company.default_template_id == tpl.id:
        company.default_template_id = next(
            (t.id for t in company.templates if not t.archived and t.id != tpl.id), None
        )
    audit(
        session,
        actor(),
        "template.archived" if tpl.archived else "template.restored",
        f"template:{tpl.id}",
    )
    await session.commit()
    return redirect(
        f"/admin/companies/{company.id}#templates",
        "Template archived" if tpl.archived else "Template restored",
        request,
    )


@router.post("/templates/{template_id}/default")
async def template_make_default(request: Request, template_id: int, session: DB) -> Response:
    tpl = await _load_template(session, template_id)
    company = await load_company(session, tpl.company_id)
    await posted(request)
    company.default_template_id = tpl.id
    audit(session, actor(), "template.made_default", f"template:{tpl.id}")
    await session.commit()
    return redirect(f"/admin/companies/{company.id}#templates", "Default template set", request)


@router.get("/templates/{template_id}/preview")
async def template_preview(request: Request, template_id: int, session: DB) -> Response:
    """Renders a sample invoice. Query params override the saved options (live preview)."""
    tpl = await _load_template(session, template_id)
    company = await load_company(session, tpl.company_id)
    layout, options = tpl.layout, TemplateOptions.parse_lenient(tpl.options)
    if request.query_params.get("live"):
        layout, live, _ = _options_from_form(FormData(request.query_params.multi_items()))
        options = live or TemplateOptions.parse_lenient(dict(request.query_params))
    currency = request.query_params.get("currency")
    bank = default_bank_account(company, currency)
    logo = f"/admin/companies/{company.id}/logo" if company.logo_path else None
    inv = sample_invoice(company, bank, logo)
    return HTMLResponse(render_invoice_html(inv, layout, options))


# --- note presets -----------------------------------------------------------------


@router.get("/notes")
async def notes_index(request: Request, session: DB) -> Response:
    notes = (await session.scalars(select(NotePreset).order_by(NotePreset.title))).all()
    companies = (await session.scalars(select(Company).order_by(Company.code))).all()
    return render(
        request,
        "notes.html",
        notes=notes,
        companies=companies,
        by_id={c.id: c for c in companies},
        edit=None,
        values={},
        errors={},
    )


def _parse_note(form: FormData, errors: f.FormErrors) -> dict[str, Any]:
    title, body = f.text(form, "title"), f.text(form, "text")
    if not title:
        errors["title"] = "Required"
    if not body:
        errors["text"] = "Required"
    company_raw = f.text(form, "company_id")
    return {"title": title, "text": body, "company_id": int(company_raw) if company_raw else None}


@router.post("/notes")
async def note_save(request: Request, session: DB) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_note(form, errors)
    note_id = f.text(form, "id")
    if errors:
        notes = (await session.scalars(select(NotePreset).order_by(NotePreset.title))).all()
        companies = (await session.scalars(select(Company).order_by(Company.code))).all()
        return render(
            request,
            "notes.html",
            422,
            notes=notes,
            companies=companies,
            by_id={c.id: c for c in companies},
            edit=note_id,
            values=dict(form),
            errors=errors,
        )
    if note_id:
        note = await session.get(NotePreset, int(note_id))
        if note is None:
            raise HTTPException(404)
        for k, v in data.items():
            setattr(note, k, v)
        action = "note.updated"
    else:
        note = NotePreset(**data)
        session.add(note)
        action = "note.created"
    await session.flush()
    audit(session, actor(), action, f"note:{note.id}", {"title": note.title})
    await session.commit()
    return redirect("/admin/notes", "Note saved", request)


@router.post("/notes/{note_id}/delete")
async def note_delete(request: Request, note_id: int, session: DB) -> Response:
    await posted(request)
    note = await session.get(NotePreset, note_id)
    if note is None:
        raise HTTPException(404)
    await session.delete(note)
    audit(session, actor(), "note.deleted", f"note:{note_id}", {"title": note.title})
    await session.commit()
    return redirect("/admin/notes", "Note deleted", request)


# --- clients ------------------------------------------------------------------------


_CLIENT_TEXT = (
    "name",
    "eik",
    "vat_id",
    "address",
    "city",
    "country",
    "contact_name",
    "email",
    "phone",
    "iban",
    "notes",
)


def _parse_client(form: FormData, errors: f.FormErrors) -> dict[str, Any]:
    data: dict[str, Any] = {k: f.text(form, k) for k in _CLIENT_TEXT}
    if not data["name"]:
        errors["name"] = "Required"
    if data["email"] and not f.EMAIL.match(data["email"]):
        errors["email"] = "Not a valid email address"
    if data["iban"]:
        data["iban"] = f.iban(data["iban"], errors)
    chat = f.text(form, "telegram_chat_id")
    data["telegram_chat_id"] = None
    if chat:
        try:
            data["telegram_chat_id"] = int(chat)
        except ValueError:
            errors["telegram_chat_id"] = "Telegram chat ids are numbers, e.g. 123456789 or -100…"
    channels = [ch for ch in ("email", "telegram") if f.checkbox(form, f"channel_{ch}")]
    if "email" in channels and not data["email"]:
        errors["channel_email"] = "Add an email address to deliver by email"
    if "telegram" in channels and data["telegram_chat_id"] is None:
        errors["channel_telegram"] = "Add a Telegram chat id to deliver by Telegram"
    data["delivery_channels"] = channels
    company_raw = f.text(form, "company_id")
    data["company_id"] = int(company_raw) if company_raw else None
    data["archived"] = f.checkbox(form, "archived")
    return data


async def _companies(session: AsyncSession) -> list[Company]:
    return list((await session.scalars(select(Company).order_by(Company.code))).all())


@router.get("/clients")
async def clients_index(request: Request, session: DB) -> Response:
    from app import clients as cl

    show = request.query_params.get("show") or "active"
    q = (request.query_params.get("q") or "").strip()
    query = select(Counterparty).order_by(Counterparty.name)
    if show == "archived":
        query = query.where(Counterparty.archived.is_(True))
    elif show != "all":
        query = query.where(Counterparty.archived.is_(False))
    if q:
        like = f"%{q}%"
        query = query.where(
            Counterparty.name.ilike(like)
            | Counterparty.eik.ilike(like)
            | Counterparty.email.ilike(like)
        )
    items = (await session.scalars(query)).all()
    owed: dict[int, dict[str, Decimal]] = {}
    counts: dict[int, int] = {}
    for inv in (
        await session.scalars(
            select(Invoice).where(
                Invoice.kind == "invoice",
                Invoice.status.not_in((InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)),
            )
        )
    ).all():
        counts[inv.counterparty_id] = counts.get(inv.counterparty_id, 0) + 1
        if inv.remaining:
            cur = owed.setdefault(inv.counterparty_id, {})
            cur[inv.currency] = cur.get(inv.currency, Decimal("0.00")) + inv.remaining
    archived = await session.scalar(
        select(func.count(Counterparty.id)).where(Counterparty.archived.is_(True))
    )
    return render(
        request,
        "clients.html",
        clients=items,
        owed=owed,
        counts=counts,
        show=show,
        q=q,
        archived_count=archived or 0,
        duplicates=await cl.duplicates(session),
    )


@router.get("/clients/new")
async def client_new(request: Request, session: DB) -> Response:
    return render(
        request,
        "client_form.html",
        client=Counterparty(delivery_channels=["email"]),
        values={},
        errors={},
        companies=await _companies(session),
    )


@router.post("/clients/new")
async def client_create(request: Request, session: DB) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_client(form, errors)
    if errors:
        return render(
            request,
            "client_form.html",
            422,
            client=Counterparty(),
            values=dict(form),
            errors=errors,
            companies=await _companies(session),
        )
    client = Counterparty(**data)
    session.add(client)
    await session.flush()
    audit(session, actor(), "client.created", f"client:{client.id}", {"name": client.name})
    await session.commit()
    return redirect(f"/admin/clients/{client.id}", "Client created", request)


@router.get("/clients/{client_id}")
async def client_edit(request: Request, client_id: int, session: DB) -> Response:
    client = await session.get(Counterparty, client_id)
    if client is None:
        raise HTTPException(404, "Client not found")
    from app.admin.client_pages import client_page

    return await client_page(request, session, client)


async def _request_ctx(request: Request, session: DB, client: Counterparty) -> dict[str, Any]:
    from app.invoices import requests as reqs

    settings: Settings = request.app.state.settings
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    rows = (
        await session.execute(
            select(InvoiceRequest, Company.code)
            .join(Company, Company.id == InvoiceRequest.company_id)
            .where(InvoiceRequest.counterparty_id == client.id)
            .order_by(InvoiceRequest.id.desc())
            .limit(20)
        )
    ).all()
    return {
        "request_link": f"{base}/r/{client.request_token}" if client.request_token else None,
        "requests": rows,
        "req_total": reqs.total,
    }


@router.post("/clients/{client_id}/request-link")
async def client_request_link(request: Request, client_id: int, session: DB) -> Response:
    from app.invoices import requests as reqs

    form = await posted(request)
    client = await session.get(Counterparty, client_id)
    if client is None:
        raise HTTPException(404, "Client not found")
    do = request.query_params.get("do")
    if do in ("enable", "rotate"):
        client.request_token, msg = reqs.new_token(), "Request link ready"
    elif do == "disable":
        client.request_token, msg = None, "Request link disabled"
    elif do == "companies":
        known = {c.code for c in await _companies(session)}
        client.request_companies = sorted(
            c for c in form.getlist("companies") if isinstance(c, str) and c in known
        )
        msg = "Saved"
    else:
        raise HTTPException(400)
    audit(session, actor(), f"client.request_link.{do}", f"client:{client.id}")
    await session.commit()
    return redirect(f"/admin/clients/{client.id}", msg, request)


@router.post("/clients/{client_id}")
async def client_update(request: Request, client_id: int, session: DB) -> Response:
    client = await session.get(Counterparty, client_id)
    if client is None:
        raise HTTPException(404, "Client not found")
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_client(form, errors)
    if errors:
        from app.admin.client_pages import client_page

        return await client_page(request, session, client, 422, values=dict(form), errors=errors)
    changed = {k: str(v) for k, v in data.items() if getattr(client, k) != v}
    for k, v in data.items():
        setattr(client, k, v)
    audit(session, actor(), "client.updated", f"client:{client.id}", changed)
    await session.commit()
    return redirect(f"/admin/clients/{client.id}", "Client saved", request)


# --- team (Telegram whitelist) -----------------------------------------------------


async def _team_page(request: Request, session: DB, status: int = 200, **ctx: Any) -> HTMLResponse:  # noqa: ANN401
    users = (await session.scalars(select(AllowedUser).order_by(AllowedUser.id))).all()
    companies = (await session.scalars(select(Company).order_by(Company.code))).all()
    settings: Settings = request.app.state.settings
    ctx = {"edit": None, "values": {}, "errors": {}, **ctx}
    return render(
        request,
        "team.html",
        status,
        users=users,
        companies=companies,
        bootstrap=set(settings.bootstrap_approver_ids),
        invites=[
            (i, invites.link(request.app.state.runtime.bot_username, i))
            for i in await invites.pending(session)
        ],
        bot_username=request.app.state.runtime.bot_username,
        **ctx,
    )


@router.post("/team/invite")
async def team_invite(request: Request, session: DB) -> Response:
    form = await posted(request)
    if f.text(form, "revoke"):
        from app.db.models import TeamInvite

        inv = await session.get(TeamInvite, int(f.text(form, "revoke") or 0))
        if inv is not None and inv.used_at is None:
            await session.delete(inv)
            audit(session, actor(), "team.invite_revoked", f"invite:{inv.id}")
            await session.commit()
        return redirect("/admin/team#invite", "Invite revoked", request)
    role_raw = f.text(form, "role") or "operator"
    if role_raw not in {r.value for r in UserRole}:
        return redirect("/admin/team#invite", "Pick a role", request)
    known = {c.code for c in (await session.scalars(select(Company))).all()}
    codes = sorted(c for c in form.getlist("companies") if isinstance(c, str) and c in known)
    await invites.create(
        session, name=f.text(form, "name"), role=UserRole(role_raw), companies=codes, actor=actor()
    )
    await session.commit()
    return redirect("/admin/team#invite", "Invite link created: send it to the person", request)


@router.get("/team")
async def team_index(request: Request, session: DB) -> Response:
    return await _team_page(request, session)


@router.post("/team")
async def team_save(request: Request, session: DB) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    user_id = f.text(form, "id")
    raw_tg = f.text(form, "telegram_id")
    tg_id = None
    try:
        tg_id = int(raw_tg)
        if tg_id <= 0:
            raise ValueError
    except ValueError:
        errors["telegram_id"] = "A Telegram user id is a positive number (ask @userinfobot)"
    role_raw = f.text(form, "role")
    if role_raw not in {r.value for r in UserRole}:
        errors["role"] = "Pick a role"
    known = {c.code for c in (await session.scalars(select(Company))).all()}
    codes = [c for c in form.getlist("companies") if isinstance(c, str) and c in known]
    if tg_id is not None and not errors.get("telegram_id"):
        clash = await session.scalar(
            select(AllowedUser.id).where(
                AllowedUser.telegram_id == tg_id,
                AllowedUser.id != (int(user_id) if user_id else 0),
            )
        )
        if clash:
            errors["telegram_id"] = "This Telegram user is already on the team"
    if errors:
        return await _team_page(
            request, session, 422, edit=user_id, values=dict(form), errors=errors
        )
    if user_id:
        user = await session.get(AllowedUser, int(user_id))
        if user is None:
            raise HTTPException(404)
        action = "user.updated"
    else:
        user = AllowedUser()
        session.add(user)
        action = "user.added"
    user.telegram_id, user.role = tg_id, UserRole(role_raw)
    user.display_name = f.text(form, "display_name") or None
    user.companies = sorted(codes)
    await session.flush()
    audit(
        session,
        actor(),
        action,
        f"tg:{tg_id}",
        {"role": role_raw, "companies": user.companies or "all", "name": user.display_name},
    )
    await session.commit()
    return redirect("/admin/team", "Team member saved", request)


@router.post("/team/{user_id}/delete")
async def team_delete(request: Request, user_id: int, session: DB) -> Response:
    await posted(request)
    user = await session.get(AllowedUser, user_id)
    if user is None:
        raise HTTPException(404)
    await session.delete(user)
    audit(session, actor(), "user.removed", f"tg:{user.telegram_id}", {"role": user.role.value})
    await session.commit()
    return redirect("/admin/team", "Removed from the team", request)


# --- finance ------------------------------------------------------------------------


async def _balances(request: Request, session: DB, company_id: int | None) -> list[dict]:
    bank = request.app.state.bank
    q = (
        select(CompanyBankAccount, Company.code)
        .join(Company, Company.id == CompanyBankAccount.company_id)
        .where(CompanyBankAccount.bank_account_ref.is_not(None))
        .order_by(Company.code)
    )
    if company_id:
        q = q.where(CompanyBankAccount.company_id == company_id)
    rows = (await session.execute(q)).all()

    async def one(acc: CompanyBankAccount, code: str) -> dict:
        try:
            bal = await asyncio.wait_for(bank.get_balance(acc.bank_account_ref), timeout=15)
            return {"code": code, "account": acc, "balance": bal, "error": None}
        except Exception as e:  # one failing account must not hide the others
            return {"code": code, "account": acc, "balance": None, "error": str(e)[:200]}

    return list(await asyncio.gather(*(one(a, c) for a, c in rows)))


def _finance_filters(request: Request) -> tuple[Any, int | None, str | None, str]:
    from datetime import date as _date

    from app import reports

    qp = request.query_params
    preset = qp.get("preset") or ("custom" if qp.get("from") or qp.get("to") else "this_month")
    period = reports.period_for(preset, qp.get("from"), qp.get("to"), _date.today())
    company_id = int(qp["company"]) if (qp.get("company") or "").isdigit() else None
    currency = (qp.get("currency") or "").upper()[:3] or None
    return period, company_id, currency, preset


@router.get("/finance")
async def finance(request: Request, session: DB) -> Response:
    from datetime import date as _date

    from app import reports, suggestions

    period, company_id, currency, preset = _finance_filters(request)
    rows, totals = await reports.transfers(session, period, company_id, currency)
    query = urlencode(
        {
            k: v
            for k, v in {
                "from": period.start.isoformat(),
                "to": period.end.isoformat(),
                "company": company_id or "",
                "currency": currency or "",
            }.items()
            if v
        }
    )
    return render(
        request,
        "finance.html",
        period=period,
        preset=preset,
        presets=reports.PRESETS,
        company_id=company_id,
        currency=currency,
        companies=await _companies(session),
        currencies=sorted(
            set((await session.scalars(select(CompanyBankAccount.currency).distinct())).all())
        ),
        balances=await _balances(request, session, company_id),
        rows=rows[:500],
        row_count=len(rows),
        totals=totals,
        receivables=await reports.receivables(session, period, company_id, currency),
        open=await reports.open_invoices(session, _date.today(), company_id, currency),
        buckets=reports.BUCKETS,
        payables=await reports.payables(session, company_id, currency),
        history=_history_state(request),
        csv_query=query,
        tips=await suggestions.build(session, _date.today(), company_id),
        ignored=await _ignored_payers(session),
        days_known=await _days_known(request, session),
        today=_date.today(),
        back=str(request.url.path) + ("?" + str(request.url.query) if request.url.query else ""),
    )


@router.post("/finance/link")
async def finance_link(request: Request, session: DB) -> Response:
    from app.payments import sync as psync

    form = await posted(request)
    back = f.text(form, "back") or "/admin/finance"
    if not back.startswith("/admin/finance"):
        back = "/admin/finance"
    invoice = await session.get(Invoice, int(f.text(form, "invoice") or 0))
    ids = [int(x) for x in form.getlist("transfer") if isinstance(x, str) and x.isdigit()]
    if invoice is None or not ids:
        raise HTTPException(404)
    try:
        for tid in ids:
            bt = await session.get(BankTransfer, tid)
            if bt is None:
                raise HTTPException(404)
            await session.refresh(invoice)
            await psync.link_transfer(session, bt, invoice, actor())
        await session.commit()
    except psync.LinkError as e:
        await session.rollback()
        return redirect(back, f"Not linked: {e}", request)
    state = "paid" if invoice.status.value == "PAID" else f"{invoice.remaining:,.2f} still due"
    return redirect(back, f"Linked to invoice {invoice.number} ({state})", request)


def _back(form: FormData, default: str = "/admin/finance") -> str:
    back = f.text(form, "back") or default
    return back if back.startswith("/admin/finance") else default


@router.get("/finance/transfer/{transfer_id}")
async def finance_transfer(request: Request, transfer_id: int, session: DB) -> Response:
    from app.db.models import InvoiceStatus, PaymentMatch
    from app.payments.matching import payer_matches

    bt = await session.get(BankTransfer, transfer_id)
    if bt is None or bt.company_id is None:
        raise HTTPException(404)
    company = await session.get(Company, bt.company_id)
    match = await session.scalar(select(PaymentMatch).where(PaymentMatch.transfer_id == bt.id))
    current = await session.get(Invoice, match.invoice_id) if match and match.invoice_id else None
    rows = (
        await session.execute(
            select(Invoice, Counterparty)
            .join(Counterparty, Counterparty.id == Invoice.counterparty_id)
            .where(
                Invoice.issuer_id == bt.company_id,
                Invoice.currency == bt.currency,
                Invoice.kind == "invoice",
                Invoice.status.in_(
                    (InvoiceStatus.APPROVED, InvoiceStatus.SENT, InvoiceStatus.PAID)
                ),
            )
        )
    ).all()
    groups: dict[int, dict[str, Any]] = {}
    for inv, client in rows:
        g = groups.setdefault(
            client.id,
            {
                "client": client,
                "invoices": [],
                "likely": payer_matches(client, bt.payer_name, bt.payer_account),
            },
        )
        g["invoices"].append(inv)
    for g in groups.values():
        g["invoices"].sort(key=lambda i: (i.issue_date is None, i.issue_date, i.number or ""))
        g["owed"] = sum((max(i.remaining, Decimal(0)) for i in g["invoices"]), Decimal(0))
    ordered = sorted(groups.values(), key=lambda g: (not g["likely"], -g["owed"], g["client"].name))
    return render(
        request,
        "finance_transfer.html",
        bt=bt,
        company=company,
        match=match,
        current=current,
        groups=ordered,
        back=request.query_params.get("back") or "/admin/finance",
    )


@router.post("/finance/transfer/{transfer_id}")
async def finance_transfer_save(request: Request, transfer_id: int, session: DB) -> Response:
    from app.payments import sync as psync

    form = await posted(request)
    bt = await session.get(BankTransfer, transfer_id)
    if bt is None:
        raise HTTPException(404)
    here = f"/admin/finance/transfer/{bt.id}"
    action = f.text(form, "action") or ""
    try:
        if action == "unlink":
            await psync.unlink_transfer(session, bt, actor())
            msg = "Payment unlinked; the client's account was recalculated"
        elif action == "dismiss":
            if await _is_linked(session, bt):  # a wrong link: untie it first
                await psync.unlink_transfer(session, bt, actor())
            await psync.dismiss_transfer(session, bt, actor())
            msg = "Marked as not an invoice payment"
            if f.checkbox(form, "always") and bt.payer_name:
                from app.payments.reconcile import ignore_payer

                n = await ignore_payer(session, bt.company_id, bt.payer_name, actor())
                msg = f"{bt.payer_name} is never an invoice payment from now on" + (
                    f"; {n} more of its payments filed too" if n else ""
                )
        else:
            raw = f.text(form, "invoice") or ""
            invoice = await session.get(Invoice, int(raw)) if raw.isdigit() else None
            if invoice is None:
                return redirect(here, "Choose an invoice", request)
            await psync.link_transfer(session, bt, invoice, actor(), move=True)
            msg = (
                f"Linked to {invoice.number}. Applied to the client's invoices oldest first: "
                f"{invoice.number} is now "
                + ("paid" if invoice.status.value == "PAID" else f"{invoice.remaining:,.2f} due")
            )
        await session.commit()
    except psync.LinkError as e:
        await session.rollback()
        return redirect(here, str(e), request)
    return redirect(here, msg, request)


async def _is_linked(session: DB, bt: BankTransfer) -> bool:
    from app.db.models import PaymentMatch

    return bool(
        await session.scalar(
            select(PaymentMatch.invoice_id).where(PaymentMatch.transfer_id == bt.id)
        )
    )


@router.get("/finance/account")
async def finance_account(request: Request, session: DB) -> Response:
    from app.payments.accounts import AccountKey, load_account

    qp = request.query_params
    try:
        key = AccountKey(
            int(qp["issuer"]), int(qp["client"]), (qp.get("currency") or "EUR").upper()
        )
    except (KeyError, ValueError) as e:
        raise HTTPException(404) from e
    acc = await load_account(session, key)
    company = await session.get(Company, key.issuer_id)
    if company is None or acc.client is None:
        raise HTTPException(404)
    numbers = {i.id: i.number for i in acc.invoices}
    return render(
        request,
        "finance_account.html",
        acc=acc,
        company=company,
        numbers=numbers,
        here=str(request.url.path) + "?" + str(request.url.query),
    )


@router.post("/finance/account/recalculate")
async def finance_account_recalculate(request: Request, session: DB) -> Response:
    from app.payments.accounts import AccountKey, recompute_account, recompute_all

    form = await posted(request)
    if f.text(form, "all"):
        n = await recompute_all(session, actor())
        await session.commit()
        return redirect(
            "/admin/finance",
            f"Applied payments oldest invoice first for {n} client account(s)",
            request,
        )
    key = AccountKey(
        int(f.text(form, "issuer") or 0),
        int(f.text(form, "client") or 0),
        (f.text(form, "currency") or "EUR").upper(),
    )
    acc = await recompute_account(session, key, actor(), "recalculated by hand")
    await session.commit()
    return redirect(
        f"/admin/finance/account?issuer={key.issuer_id}&client={key.counterparty_id}"
        f"&currency={key.currency}",
        f"Recalculated: {acc.balance:,.2f} {key.currency} still owed",
        request,
    )


@router.post("/finance/ignored/{ignored_id}/delete")
async def finance_ignored_delete(request: Request, ignored_id: int, session: DB) -> Response:
    from app.db.models import IgnoredPayer

    await posted(request)
    row = await session.get(IgnoredPayer, ignored_id)
    if row is None:
        raise HTTPException(404)
    await session.delete(row)
    audit(
        session, actor(), "payer.unignored", f"company:{row.company_id}", {"payer": row.payer_name}
    )
    await session.commit()
    return redirect(
        "/admin/finance#history", f"{row.payer_name} will be asked about again", request
    )


@router.post("/finance/dismiss")
async def finance_dismiss(request: Request, session: DB) -> Response:
    from app.payments import sync as psync

    form = await posted(request)
    back = f.text(form, "back") or "/admin/finance"
    if not back.startswith("/admin/finance"):
        back = "/admin/finance"
    bt = await session.get(BankTransfer, int(f.text(form, "transfer") or 0))
    if bt is None:
        raise HTTPException(404)
    try:
        await psync.dismiss_transfer(session, bt, actor())
        await session.commit()
    except psync.LinkError as e:
        return redirect(back, str(e), request)
    return redirect(back, "Marked as not an invoice payment", request)


@router.post("/finance/close-remainder")
async def finance_close_remainder(request: Request, session: DB) -> Response:
    from app.payments import sync as psync

    form = await posted(request)
    invoice = await session.get(Invoice, int(f.text(form, "invoice") or 0))
    if invoice is None:
        raise HTTPException(404)
    try:
        await psync.close_remainder(session, invoice, actor())
        await session.commit()
    except psync.LinkError as e:
        return redirect("/admin/finance", str(e), request)
    return redirect("/admin/finance", f"Invoice {invoice.number} closed as paid", request)


@router.get("/finance/transfers.csv")
async def finance_csv(request: Request, session: DB) -> Response:
    import csv
    import io

    from app import reports

    period, company_id, currency, _ = _finance_filters(request)
    rows, _ = await reports.transfers(session, period, company_id, currency)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "date",
            "company",
            "direction",
            "counterparty",
            "account",
            "reference",
            "amount",
            "currency",
            "status",
            "linked_to",
            "bank_id",
        ]
    )
    for r in reversed(rows):
        incoming = r.bt.direction.value == "incoming"
        w.writerow(
            [
                r.when.isoformat(),
                r.company,
                r.bt.direction.value,
                _csv_cell(r.counterparty),
                _csv_cell(r.bt.payer_account if incoming else r.bt.beneficiary_account),
                _csv_cell(r.bt.reference),
                f"{r.signed:.2f}",
                r.bt.currency,
                r.bt.status,
                _csv_cell(f"{r.link} {r.label}".strip()),
                _csv_cell(r.bt.external_id),
            ]
        )
    name = f"transfers-{period.start:%Y%m%d}-{period.end:%Y%m%d}.csv"
    return Response(
        buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


async def _ignored_payers(session: DB) -> list[tuple]:
    from app.db.models import IgnoredPayer

    return list(
        (
            await session.execute(
                select(IgnoredPayer, Company.code)
                .join(Company, Company.id == IgnoredPayer.company_id)
                .order_by(Company.code, IgnoredPayer.payer_name)
            )
        ).all()
    )


async def _days_known(request: Request, session: DB) -> tuple:
    from sqlalchemy import func as _func

    from app.db.models import BankDay

    return (
        await session.execute(
            select(
                _func.min(BankDay.day),
                _func.max(BankDay.day),
                _func.count(_func.distinct(BankDay.day)),
            ).where(BankDay.provider == request.app.state.bank.name)
        )
    ).one()


def _history_state(request: Request):  # noqa: ANN202
    from app.payments.history import HistoryState

    state = getattr(request.app.state, "history", None)
    if state is None:
        state = request.app.state.history = HistoryState()
    return state


@router.post("/finance/history")
async def finance_history(request: Request, session: DB) -> Response:
    from datetime import date as _date
    from datetime import timedelta as _td

    from app.payments.history import MAX_DAYS, load_history

    form = await posted(request)
    state = _history_state(request)
    if state.running:
        return redirect("/admin/finance", "Bank history is already loading", request)
    try:
        since = _date.fromisoformat(f.text(form, "since"))
    except ValueError:
        return redirect("/admin/finance", "Pick a start date", request)
    since = max(since, _date.today() - _td(days=MAX_DAYS))
    task = asyncio.create_task(
        load_history(
            request.app.state.db, request.app.state.bank, request.app.state.settings, since, state
        )
    )
    request.app.state.history_task = task  # keep a reference so it isn't garbage-collected
    return redirect("/admin/finance", f"Loading bank history since {since:%d.%m.%Y}…", request)


# --- audit log ----------------------------------------------------------------------

AUDIT_PAGE = 100


def _audit_query(params: Any) -> tuple[Any, dict[str, str]]:  # noqa: ANN401
    """Filters shared by the page and the CSV export."""
    from datetime import date, datetime, time, timedelta

    q = select(AuditLog)
    flt = {k: (params.get(k) or "").strip() for k in ("action", "entity", "actor", "from", "to")}
    if flt["action"]:
        q = q.where(AuditLog.action.contains(flt["action"]))
    if flt["entity"]:
        q = q.where(AuditLog.entity.contains(flt["entity"]))
    if flt["actor"]:
        q = q.where(AuditLog.actor.contains(flt["actor"]))
    for key, op in (("from", "ge"), ("to", "lt")):
        try:
            d = date.fromisoformat(flt[key]) if flt[key] else None
        except ValueError:
            flt[key] = ""
            continue
        if d is not None:
            bound = datetime.combine(d + timedelta(days=1 if op == "lt" else 0), time.min)
            q = q.where(AuditLog.ts >= bound if op == "ge" else AuditLog.ts < bound)
    return q, flt


@router.get("/audit")
async def audit_index(request: Request, session: DB) -> Response:
    q, flt = _audit_query(request.query_params)
    try:
        page = max(1, int(request.query_params.get("page") or 1))
    except ValueError:
        page = 1
    rows = (
        await session.scalars(
            q.order_by(AuditLog.id.desc()).offset((page - 1) * AUDIT_PAGE).limit(AUDIT_PAGE + 1)
        )
    ).all()
    actions = (
        await session.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action))
    ).all()
    return render(
        request,
        "audit.html",
        rows=rows[:AUDIT_PAGE],
        more=len(rows) > AUDIT_PAGE,
        page=page,
        flt=flt,
        actions=actions,
        query=urlencode({k: v for k, v in flt.items() if v}),
    )


def _csv_cell(v: object) -> str:
    """Text for a CSV cell; spreadsheet formulas are neutralised (CSV injection)."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@router.get("/audit.csv")
async def audit_csv(request: Request, session: DB) -> Response:
    import csv
    import io
    import json

    q, _ = _audit_query(request.query_params)
    rows = (await session.scalars(q.order_by(AuditLog.id).limit(100_000))).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "time_utc", "actor", "action", "entity", "payload"])
    for r in rows:
        w.writerow(
            [
                r.id,
                r.ts.strftime("%Y-%m-%d %H:%M:%S"),
                _csv_cell(r.actor),
                _csv_cell(r.action),
                _csv_cell(r.entity),
                _csv_cell(json.dumps(r.payload or {}, ensure_ascii=False, sort_keys=True)),
            ]
        )
    return Response(
        buf.getvalue().encode("utf-8-sig"),  # BOM: Excel opens UTF-8 correctly
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="audit-log.csv"'},
    )


# --- invoices -----------------------------------------------------------------------


@router.get("/invoices")
async def invoices_index(request: Request, session: DB) -> Response:
    status = (request.query_params.get("status") or "").upper()
    q = (request.query_params.get("q") or "").strip()
    query = (
        select(Invoice, Company.code, Counterparty.name)
        .join(Company, Company.id == Invoice.issuer_id)
        .join(Counterparty, Counterparty.id == Invoice.counterparty_id)
        .order_by(Invoice.id.desc())
        .limit(300)
    )
    if status in InvoiceStatus.__members__:
        query = query.where(Invoice.status == InvoiceStatus(status))
    else:
        status = ""
    if q:
        like = f"%{q}%"
        query = query.where(Invoice.number.ilike(like) | Counterparty.name.ilike(like))
    rows = (await session.execute(query)).all()
    counts = dict(
        (await session.execute(select(Invoice.status, func.count()).group_by(Invoice.status))).all()
    )
    settings: Settings = request.app.state.settings
    return render(
        request,
        "invoices.html",
        rows=rows,
        status=status,
        q=q,
        counts={k.value: v for k, v in counts.items()},
        today=_today(),
        link=lambda inv: inv_svc.public_url(settings, inv),
    )


# --- import of old invoices ----------------------------------------------------------

IMPORT_TYPES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
MAX_IMPORT_FILES = 50
MAX_IMPORT_BYTES = 10 * 1024 * 1024


async def _read_imports(app: Any, ids: list[int]) -> None:  # noqa: ANN401
    """Background: let Claude read each uploaded file, one at a time."""
    from app.db.models import ImportStatus, InvoiceImport
    from app.invoices import importer
    from app.llm.parser import ParserError

    db, parser = app.state.db, app.state.parser
    for row_id in ids:
        async with db.session() as s:
            row = await s.get(InvoiceImport, row_id)
            company = await s.get(Company, row.company_id)
            try:
                if not parser.available:
                    raise ParserError("ANTHROPIC_API_KEY is not set")
                data = await asyncio.to_thread(Path(row.path).read_bytes)
                row.data = await importer.read_file(parser, company, data, row.media_type)
                row.status, row.error = ImportStatus.READY, None
            except ParserError as e:
                row.status, row.error = ImportStatus.FAILED, str(e)[:300]
            except Exception as e:  # one bad file must not stop the batch
                log.exception("reading import %s failed", row_id)
                row.status, row.error = ImportStatus.FAILED, f"{type(e).__name__}: {e}"[:300]
            await s.commit()


@router.get("/invoices/import")
async def invoices_import(request: Request, session: DB) -> Response:
    from app.db.models import ImportStatus, InvoiceImport
    from app.invoices import importer

    rows = (
        await session.scalars(
            select(InvoiceImport)
            .where(
                InvoiceImport.status.in_(
                    (ImportStatus.READING, ImportStatus.READY, ImportStatus.FAILED)
                )
            )
            .order_by(InvoiceImport.id)
        )
    ).all()
    companies = await _companies(session)
    by_id = {c.id: c for c in companies}
    existing = {
        (i, n)
        for i, n in (
            await session.execute(
                select(Invoice.issuer_id, Invoice.number).where(Invoice.number.is_not(None))
            )
        ).all()
    }
    warnings = {}
    for r in rows:
        w = []
        if r.status == ImportStatus.READY:
            if importer.issuer_mismatch(by_id[r.company_id], r.data):
                w.append(f"the document names {r.data.get('issuer_name')} as the issuer")
            if (r.company_id, r.data.get("number")) in existing:
                w.append("this number already exists")
            for key, what in (
                ("number", "number"),
                ("total", "total"),
                ("issue_date", "date"),
                ("client_name", "client"),
            ):
                if not r.data.get(key):
                    w.append(f"no {what} found")
        warnings[r.id] = w
    return render(
        request,
        "invoice_import.html",
        rows=rows,
        companies=companies,
        by_id=by_id,
        warnings=warnings,
        reading=sum(r.status == ImportStatus.READING for r in rows),
        last_numbers=await importer.last_numbers(session),
        number_for=inv_svc.number_for,
        parser_ok=request.app.state.parser.available,
    )


@router.post("/invoices/import")
async def invoices_import_upload(request: Request, session: DB) -> Response:
    from app.db.models import ImportStatus, InvoiceImport

    form = await request.form(max_files=MAX_IMPORT_FILES + 1, max_fields=200)
    check_csrf(request, form)
    company_raw = f.text(form, "company_id") or ""
    company = await session.get(Company, int(company_raw)) if company_raw.isdigit() else None
    if company is None:
        return redirect("/admin/invoices/import", "Choose the company that issued them", request)
    uploads = [u for u in form.getlist("files") if isinstance(u, UploadFile) and u.filename]
    if not uploads:
        return redirect("/admin/invoices/import", "Choose at least one PDF", request)
    batch = secrets.token_hex(6)
    folder = request.app.state.settings.uploads_dir / "imports" / batch
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    ids, skipped = [], []
    for i, up in enumerate(uploads[:MAX_IMPORT_FILES]):
        data = await up.read(MAX_IMPORT_BYTES + 1)
        media = up.content_type or ""
        if media not in IMPORT_TYPES and (up.filename or "").lower().endswith(".pdf"):
            media = "application/pdf"
        if media not in IMPORT_TYPES or len(data) > MAX_IMPORT_BYTES or not data:
            skipped.append(up.filename)
            continue
        if media == "application/pdf" and not data.startswith(b"%PDF"):
            skipped.append(up.filename)
            continue
        path = folder / f"{i:03d}{IMPORT_TYPES[media]}"
        await asyncio.to_thread(path.write_bytes, data)
        row = InvoiceImport(
            batch=batch,
            company_id=company.id,
            filename=(up.filename or path.name)[:255],
            path=str(path),
            media_type=media,
            status=ImportStatus.READING,
            data={},
        )
        session.add(row)
        await session.flush()
        ids.append(row.id)
    audit(
        session,
        actor(),
        "import.uploaded",
        f"company:{company.id}",
        {"files": len(ids), "skipped": len(skipped)},
    )
    await session.commit()
    task = asyncio.create_task(_read_imports(request.app, ids))
    tasks = getattr(request.app.state, "import_tasks", None)
    if tasks is None:
        tasks = request.app.state.import_tasks = set()
    tasks.add(task)  # keep a reference until it finishes
    task.add_done_callback(tasks.discard)
    msg = f"Reading {len(ids)} file(s)…"
    if skipped:
        msg += f" Skipped (not a PDF/image or over 10 MB): {', '.join(skipped[:5])}"
    if len(uploads) > MAX_IMPORT_FILES:
        msg += f" Only the first {MAX_IMPORT_FILES} files were taken."
    return redirect("/admin/invoices/import", msg, request)


@router.get("/invoices/import/{row_id}/file")
async def invoices_import_file(row_id: int, session: DB) -> Response:
    from app.db.models import InvoiceImport

    row = await session.get(InvoiceImport, row_id)
    if row is None:
        raise HTTPException(404)
    return FileResponse(row.path, media_type=row.media_type, headers={"Cache-Control": "no-store"})


@router.post("/invoices/import/confirm")
async def invoices_import_confirm(request: Request, session: DB) -> Response:
    from app.db.models import ImportStatus, InvoiceImport
    from app.invoices import importer
    from app.payments.reconcile import auto_reconcile

    form = await posted(request)
    settings: Settings = request.app.state.settings
    discard = f.text(form, "discard") or ""
    if discard.isdigit():
        row = await session.get(InvoiceImport, int(discard))
        if row is not None:
            row.status = ImportStatus.SKIPPED
            await session.commit()
        return redirect("/admin/invoices/import", "Discarded", request)
    picked = [int(x) for x in form.getlist("pick") if isinstance(x, str) and x.isdigit()]
    done, failed, moved, companies = [], [], {}, set()
    for row_id in picked:
        row = await session.get(InvoiceImport, row_id)
        if row is None or row.status != ImportStatus.READY:
            continue
        data = {k: f.text(form, f"{k}_{row_id}") or "" for k in importer.FIELDS}
        row.data = {**row.data, **data}
        company = await session.get(Company, row.company_id)
        try:
            async with session.begin_nested():
                result = await importer.import_invoice(
                    session, settings, company, data, row.path, actor()
                )
        except importer.ImportError_ as e:
            row.error = str(e)
            failed.append(f"{row.filename}: {e}")
            continue
        row.status, row.invoice_id, row.error = ImportStatus.IMPORTED, result.invoice.id, None
        done.append(result.invoice.number)
        companies.add(company.id)
        if result.numbering_moved_to:
            moved[company.code] = inv_svc.number_for(company, result.numbering_moved_to)
    reconciled = []
    for cid in companies:
        reconciled += await auto_reconcile(session, cid, actor())
    await session.commit()
    parts = [f"Imported {len(done)} invoice(s)."]
    if moved:
        parts.append(
            "Next number: " + ", ".join(f"{code} {num}" for code, num in moved.items()) + "."
        )
    if reconciled:
        parts.append(f"{len(reconciled)} payment(s) already in the bank matched by number.")
    if failed:
        parts.append("Not imported: " + "; ".join(failed[:3]))
    return redirect("/admin/invoices/import", " ".join(parts), request)


async def _delete_ctx(session: DB, inv: Invoice) -> dict[str, Any]:
    from sqlalchemy import func as _func

    from app.db.models import PaymentMatch
    from app.invoices import cleanup

    issuer = await session.get(Company, inv.issuer_id)
    payments = await session.scalar(
        select(_func.count(PaymentMatch.id)).where(PaymentMatch.invoice_id == inv.id)
    )
    return {
        "inv": inv,
        "issuer": issuer,
        "client": await session.get(Counterparty, inv.counterparty_id),
        "what": cleanup.label(inv),
        "token": inv.number or str(inv.id),
        "payments": payments or 0,
        "latest": bool(
            inv.number and inv.number == inv_svc.number_for(issuer, issuer.invoice_next_number - 1)
        ),
    }


@router.get("/invoices/{invoice_id}/delete")
async def invoice_delete_form(request: Request, invoice_id: int, session: DB) -> Response:
    inv = await session.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404)
    return render(request, "invoice_delete.html", error=None, **await _delete_ctx(session, inv))


@router.post("/invoices/{invoice_id}/delete")
async def invoice_delete(request: Request, invoice_id: int, session: DB) -> Response:
    from app.invoices import cleanup

    form = await posted(request)
    inv = await session.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404)
    ctx = await _delete_ctx(session, inv)
    if f.text(form, "confirm") != ctx["token"]:
        return render(
            request, "invoice_delete.html", 422, error=f"Type {ctx['token']} to confirm", **ctx
        )
    try:
        done = await cleanup.delete_invoice(session, inv, actor())
    except cleanup.DeleteError as e:
        return render(request, "invoice_delete.html", 422, error=str(e), **ctx)
    await session.commit()
    extra = " Numbering stepped back." if done.numbering_rolled_back else ""
    return redirect("/admin/invoices", f"Deleted {done.label}.{extra}", request)


@router.post("/companies/{company_id}/clear-invoices")
async def company_clear_invoices(request: Request, company_id: int, session: DB) -> Response:
    from app.invoices import cleanup

    form = await posted(request)
    company = await load_company(session, company_id)
    if f.text(form, "confirm") != company.code:
        return redirect(
            f"/admin/companies/{company.id}#danger", "Not deleted: type the code", request
        )
    raw = f.text(form, "next_number") or "1"
    if not raw.isdigit() or int(raw) < 1:
        return redirect(
            f"/admin/companies/{company.id}#danger", "Next number must be 1 or more", request
        )
    n = await cleanup.clear_company(session, company, int(raw), actor())
    await session.commit()
    return redirect(
        f"/admin/companies/{company.id}",
        f"Deleted {n} invoice(s) of {company.code}; the next one gets number "
        f"{inv_svc.number_for(company, int(raw))}",
        request,
    )


@router.get("/invoices/{invoice_id}/pdf")
async def invoice_pdf(invoice_id: int, session: DB) -> Response:
    try:
        b = await inv_svc.load_bundle(session, invoice_id)
        pdf = (
            await inv_svc.stored_pdf(session, b)
            if b.invoice.number
            else await inv_svc.render_bundle_pdf(session, b)
        )
    except inv_svc.InvoiceError as e:
        raise HTTPException(404, str(e)) from e
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{inv_svc.pdf_filename(b.invoice)}"',
            "Cache-Control": "no-store",  # the look of an issued invoice can be updated
        },
    )


# --- bank API (Paynetics) ---------------------------------------------------------------


async def outbound_ip() -> str:
    """The public IP this server's outgoing requests come from (what Paynetics allow-lists)."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            return (await client.get("https://api.ipify.org")).text.strip()[:45]
    except httpx.HTTPError:
        return "unknown"


def _env_code(code: str) -> str:
    return code.upper().replace("-", "_")


@router.post("/companies/{company_id}/imap-test")
async def company_imap_test(
    request: Request, company_id: int, session: DB, settings: Cfg
) -> Response:
    from app.inbox import mail

    company = await load_company(session, company_id)
    await posted(request)
    box = settings.imap_mailboxes().get(_env_code(company.code))
    result: dict[str, Any] = {}
    if box is None:
        result["error"] = "No IMAP settings for this company in the environment."
    else:
        try:
            result = {"key": box.key, "count": await asyncio.to_thread(mail.check_login, box)}
        except mail.MailError as e:
            result["error"] = str(e)
        audit(
            session,
            actor(),
            "inbox.tested",
            f"company:{company.id}",
            {"ok": "error" not in result},
        )
        await session.commit()
    return render(
        request, "company_form.html", company=company, values={}, errors={}, imap_test=result
    )


@router.post("/companies/{company_id}/bank-test")
async def company_bank_test(
    request: Request, company_id: int, session: DB, settings: Cfg
) -> Response:
    company = await load_company(session, company_id)
    await posted(request)
    creds = settings.paynetics_credentials().get(_env_code(company.code))
    result: dict[str, Any] = {"outbound_ip": await outbound_ip()}
    if creds is None:
        result["error"] = "No credentials configured for this company."
    else:
        client = PayneticsClient(company.code, settings.paynetics_base_url, *creds)
        try:
            profile = await client.profile()
            accounts = await client.accounts()
            linked = {a.bank_account_ref for a in company.bank_accounts if a.bank_account_ref}
            result = {
                "outbound_ip": result["outbound_ip"],
                "profile": profile,
                "accounts": [(a, a.account in linked) for a in accounts],
            }
            audit(
                session,
                actor(),
                "bank.tested",
                f"company:{company.id}",
                {"ok": True, "accounts": len(accounts)},
            )
        except Exception as e:  # never a 500 page: show what went wrong
            if not isinstance(e, BankError):
                log.exception("bank test for %s failed", company.code)
                e = BankError(f"Unexpected response from Paynetics ({type(e).__name__}: {e})")
            result["error"] = str(e)
            result["outbound_ip"] = await outbound_ip()
            audit(
                session,
                actor(),
                "bank.tested",
                f"company:{company.id}",
                {"ok": False, "error": str(e)[:200]},
            )
        finally:
            await client.aclose()
        await session.commit()
    return render(
        request, "company_form.html", company=company, values={}, errors={}, bank_test=result
    )


# --- rules ------------------------------------------------------------------------------


def _parse_rule(form: FormData, errors: f.FormErrors) -> dict[str, Any]:
    def company_id(key: str, required: bool = True) -> int | None:
        raw = f.text(form, key)
        if not raw or not raw.isdigit():
            if required:
                errors[key] = "Required"
            return None
        return int(raw)

    kind = f.text(form, "type") or "invoice"
    data: dict[str, Any] = {
        "type": RuleType.PAYOUT_ON_RECEIPT if kind == "payout" else RuleType.INVOICE_ON_RECEIPT,
        "trigger_company_id": company_id("trigger_company_id"),
        "enabled": f.checkbox(form, "enabled"),
    }
    if kind == "payout":
        data["mode"] = f.text(form, "mode") or "percent"
        if data["mode"] not in PAYOUT_MODES:
            errors["mode"] = "Choose how the payout is computed"
        raw = (f.text(form, "value") or "").replace(",", ".")
        try:
            data["value"] = Decimal(raw)
            if data["value"] < 0 or (data["mode"] == "percent" and data["value"] > 100):
                raise InvalidOperation
        except InvalidOperation:
            errors["value"] = "A number (0-100 for a percentage)"
        data["target_company_id"] = company_id("target_company_id", required=False)
        data["iban"] = f.text(form, "iban")
        data["name"] = f.text(form, "name")
        if data["iban"]:
            data["iban"] = f.iban(data["iban"], errors)
            if not data["name"]:
                errors["name"] = "Required with an IBAN"
        elif not data["target_company_id"]:
            errors["target_company_id"] = "Choose one of our companies or enter an IBAN"
        data["reference_template"] = f.text(form, "reference_template") or "Payout {date}"
        data["from_company_id"] = company_id("from_company_id", required=False)
    else:
        data["target_company_id"] = company_id("target_company_id")
        data["percent"] = f.percent(form, "percent", errors)
        data["service_description"] = f.text(form, "service_description")
        data["payment_terms_days"] = f.integer(form, "payment_terms_days", errors)
        data["include_internal"] = f.checkbox(form, "include_internal")
        if not data["service_description"]:
            errors["service_description"] = "Required: printed as the invoice line"
    if data["trigger_company_id"] and data["trigger_company_id"] == data["target_company_id"]:
        errors["target_company_id"] = "Must be a different company"
    return data


async def _save_rule(session: AsyncSession, rule: Rule, data: dict[str, Any]) -> None:
    trigger = await session.get(Company, data["trigger_company_id"])
    if trigger is None:
        raise HTTPException(400, "Unknown company")
    rule.type, rule.trigger_company_id = data["type"], trigger.id
    rule.enabled = data["enabled"]
    if data["type"] == RuleType.PAYOUT_ON_RECEIPT:
        # target_company_id is NOT NULL in the schema; with an external IBAN it points at the
        # paying company itself and is ignored by the engine.
        rule.target_company_id = data["target_company_id"] or trigger.id
        rule.params = {
            "mode": data["mode"],
            "value": str(data["value"]),
            "iban": data["iban"] if data["iban"] else None,
            "name": data["name"] if data["iban"] else None,
            "reference_template": data["reference_template"],
            "from_company_id": data["from_company_id"],
        }
        return
    if await session.get(Company, data["target_company_id"]) is None:
        raise HTTPException(400, "Unknown company")
    client = await counterparty_for_company(session, trigger)
    contract_id = (rule.params or {}).get("contract_id")
    contract = await session.get(Contract, contract_id) if contract_id else None
    if contract is None:
        contract = Contract(
            company_id=data["target_company_id"], counterparty_id=client.id, service_description=""
        )
        session.add(contract)
    contract.company_id, contract.counterparty_id = data["target_company_id"], client.id
    contract.service_description = data["service_description"]
    contract.fee_rule, contract.fee_value = FeeRuleType.PERCENT, data["percent"]
    contract.payment_terms_days = data["payment_terms_days"]
    await session.flush()
    rule.target_company_id = data["target_company_id"]
    rule.params = {
        "percent": str(data["percent"]),
        "contract_id": contract.id,
        "include_internal": data["include_internal"],
    }


async def _rule_form(
    request: Request,
    session: AsyncSession,
    rule: Rule,
    status: int = 200,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
) -> Response:
    contract_id = (rule.params or {}).get("contract_id")
    contract = await session.get(Contract, contract_id) if contract_id else None
    runs = []
    if rule.id:
        runs = (
            await session.execute(
                select(RuleRun, BankTransfer, Invoice)
                .join(BankTransfer, BankTransfer.id == RuleRun.transfer_id)
                .outerjoin(Invoice, Invoice.id == RuleRun.invoice_id)
                .where(RuleRun.rule_id == rule.id)
                .order_by(RuleRun.id.desc())
                .limit(20)
            )
        ).all()
    return render(
        request,
        "rule_form.html",
        status,
        rule=rule,
        contract=contract,
        companies=await _companies(session),
        values=values or {},
        errors=errors or {},
        runs=runs,
    )


@router.get("/rules")
async def rules_index(request: Request, session: DB) -> Response:
    rules = (await session.scalars(select(Rule).order_by(Rule.id))).all()
    companies = {c.id: c for c in await _companies(session)}
    contracts = {c.id: c for c in (await session.scalars(select(Contract))).all()}
    return render(request, "rules.html", rules=rules, companies=companies, contracts=contracts)


@router.get("/rules/new")
async def rule_new(request: Request, session: DB) -> Response:
    kind = request.query_params.get("type")
    rule = (
        Rule(
            enabled=True,
            type=RuleType.PAYOUT_ON_RECEIPT,
            params={"mode": "percent", "value": "100", "reference_template": "Payout {date}"},
        )
        if kind == "payout"
        else Rule(enabled=True, type=RuleType.INVOICE_ON_RECEIPT, params={"percent": "1.5"})
    )
    return await _rule_form(request, session, rule)


@router.post("/rules/new")
async def rule_create(request: Request, session: DB) -> Response:
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_rule(form, errors)
    rule = Rule(params={}, type=data["type"])
    if errors:
        return await _rule_form(request, session, rule, 422, dict(form), errors)
    await _save_rule(session, rule, data)
    session.add(rule)
    await session.flush()
    audit(session, actor(), "rule.created", f"rule:{rule.id}", rule.params)
    await session.commit()
    return redirect(f"/admin/rules/{rule.id}", "Rule created", request)


@router.get("/rules/{rule_id}")
async def rule_edit(request: Request, rule_id: int, session: DB) -> Response:
    rule = await session.get(Rule, rule_id)
    if rule is None:
        raise HTTPException(404, "Rule not found")
    return await _rule_form(request, session, rule)


@router.post("/rules/{rule_id}")
async def rule_update(request: Request, rule_id: int, session: DB) -> Response:
    rule = await session.get(Rule, rule_id)
    if rule is None:
        raise HTTPException(404, "Rule not found")
    form = await posted(request)
    errors = f.FormErrors()
    data = _parse_rule(form, errors)
    if errors:
        return await _rule_form(request, session, rule, 422, dict(form), errors)
    await _save_rule(session, rule, data)
    audit(
        session,
        actor(),
        "rule.updated",
        f"rule:{rule.id}",
        {**rule.params, "enabled": rule.enabled},
    )
    await session.commit()
    return redirect(f"/admin/rules/{rule.id}", "Rule saved", request)
