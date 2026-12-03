from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit import audit
from app.db.models import (
    AllowedUser,
    Company,
    CompanyBankAccount,
    Counterparty,
    InvoiceTemplate,
    UserRole,
)

_COMPANY_FIELDS = {
    "code",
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
    "logo_path",
    "email_from",
    "mail_config_ref",
    "invoice_prefix",
    "invoice_next_number",
    "default_currency",
    "default_vat_rate",
    "no_vat_note",
    "default_payment_terms_days",
}


def load_companies_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


async def seed_companies(session: AsyncSession, data: dict[str, Any]) -> list[str]:
    """Insert companies that don't exist yet. Returns the codes that were created."""
    created: list[str] = []
    for spec in data.get("companies", []):
        code = str(spec["code"]).upper()
        if await session.scalar(select(Company.id).where(Company.code == code)):
            continue
        company = Company(**{k: v for k, v in spec.items() if k in _COMPANY_FIELDS})
        if "default_vat_rate" in spec:
            company.default_vat_rate = Decimal(str(spec["default_vat_rate"]))
        company.code = code
        session.add(company)
        company.bank_accounts = [CompanyBankAccount(**acc) for acc in spec.get("bank_accounts", [])]
        templates = [InvoiceTemplate(**tpl) for tpl in spec.get("templates", [])]
        company.templates = templates
        await session.flush()
        if templates:
            company.default_template_id = templates[0].id
        audit(session, "system", "company.seeded", f"company:{company.id}", {"code": code})
        created.append(code)
    await session.commit()
    return created


async def seed_approvers(session: AsyncSession, telegram_ids: list[int]) -> None:
    for tg_id in telegram_ids:
        if await session.scalar(select(AllowedUser.id).where(AllowedUser.telegram_id == tg_id)):
            continue
        session.add(AllowedUser(telegram_id=tg_id, role=UserRole.APPROVER))
        audit(session, "system", "user.bootstrapped", f"tg:{tg_id}", {"role": "approver"})
    await session.commit()


async def list_companies(session: AsyncSession) -> list[Company]:
    return list(
        (
            await session.scalars(
                select(Company).options(selectinload(Company.bank_accounts)).order_by(Company.code)
            )
        ).all()
    )


async def find_company(session: AsyncSession, key: str) -> Company | None:
    """Look a company up by code (X) or exact name, case-insensitively."""
    key = key.strip()
    return await session.scalar(
        select(Company)
        .options(selectinload(Company.bank_accounts))
        .where(
            (func.upper(Company.code) == key.upper()) | (func.lower(Company.name) == key.lower())
        )
    )


def default_bank_account(
    company: Company, currency: str | None = None
) -> CompanyBankAccount | None:
    accounts = company.bank_accounts
    if currency:
        same = [a for a in accounts if a.currency == currency]
        accounts = same or accounts
    return next((a for a in accounts if a.is_default), accounts[0] if accounts else None)


async def _has_invoices(session: AsyncSession, client_id: int) -> bool:
    from app.db.models import Invoice

    return (
        await session.scalar(select(Invoice.id).where(Invoice.counterparty_id == client_id))
    ) is not None


async def _client_twin(session: AsyncSession, company: Company) -> Counterparty | None:
    """A client profile (not linked to any of our companies) for the same legal entity: same
    company number, or the same legal name. The one with invoices wins."""
    from app.payments.matching import norm_company_name

    eik = (company.eik or "").strip().upper()
    names = {norm_company_name(n) for n in (company.legal_name, company.name) if n} - {""}
    found = []
    for c in (
        await session.scalars(select(Counterparty).where(Counterparty.company_id.is_(None)))
    ).all():
        same_eik = bool(eik) and (c.eik or "").strip().upper() == eik
        if same_eik or norm_company_name(c.name) in names:
            found.append(c)
    if not found:
        return None
    scored = [(await _has_invoices(session, c.id), c.id, c) for c in found]
    return max(scored, key=lambda x: (x[0], -x[1]))[2]


async def counterparty_for_company(session: AsyncSession, company: Company) -> Counterparty:
    """The client profile that represents one of our own companies (created on first use)."""
    cp = await session.scalar(
        select(Counterparty).where(Counterparty.company_id == company.id).order_by(Counterparty.id)
    )
    twin = await _client_twin(session, company)
    if twin is not None:
        # The same legal entity already exists as a client (e.g. from imported invoices): use
        # it, so all invoices to this company stay on one client account.
        if cp is not None:
            if await _has_invoices(session, cp.id):
                return cp  # both have invoices: leave it to a human (Clients → Merge)
            from app.clients import merge_clients

            await merge_clients(session, cp, twin, "system")
        twin.company_id = company.id
        audit(
            session,
            "system",
            "client.linked_to_company",
            f"client:{twin.id}",
            {"name": twin.name, "company": company.code},
        )
        await session.flush()
        return twin
    if cp is None:
        cp = Counterparty(
            name=company.legal_name or company.name,
            eik=company.eik,
            vat_id=company.vat_id,
            address=company.address,
            city=company.city,
            country=company.country,
            contact_name=company.manager,
            email=company.email_from,
            company_id=company.id,
        )
        session.add(cp)
        await session.flush()
        audit(
            session,
            "system",
            "client.created",
            f"client:{cp.id}",
            {"name": cp.name, "from_company": company.code},
        )
    return cp
