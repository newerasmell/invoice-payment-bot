"""Re-render issued invoices with a company's current template.

Only the look changes: the layout, the template options and the company logo. Everything an
invoice says (number, dates, parties, bank account, lines, amounts, notes) stays exactly as it
was frozen at approval. The previous PDF is kept under ``previous/`` next to the new one.
Imported invoices are never re-rendered: their original PDF is the legal document.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.config import Settings
from app.db.models import Company, Invoice, InvoiceSource, InvoiceStatus, InvoiceTemplate
from app.invoices import service as svc


class RestyleError(svc.InvoiceError):
    pass


def can_restyle(inv: Invoice) -> str:
    """Empty string when the invoice can get the current look, else the reason it can't."""
    if inv.status == InvoiceStatus.DRAFT or not inv.number:
        return "Drafts always use the current template."
    if inv.source == InvoiceSource.IMPORT:
        return "Imported invoices keep their original PDF."
    return ""


async def template_for(
    session: AsyncSession, company: Company, template_id: int | None
) -> InvoiceTemplate:
    tid = template_id or company.default_template_id
    tpl = await session.get(InvoiceTemplate, tid) if tid else None
    if tpl is None or tpl.company_id != company.id:
        raise RestyleError(f"{company.code} has no such template")
    return tpl


def _keep_previous(path: Path, number: str) -> None:
    if not path.is_file():
        return
    old = path.parent / "previous"
    old.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path.replace(old / f"{number}-{stamp}.pdf")


async def restyle(
    session: AsyncSession,
    settings: Settings,
    b: svc.InvoiceBundle,
    template: InvoiceTemplate,
    actor: str,
) -> None:
    """Give one issued invoice the look of ``template``; the caller commits."""
    inv = b.invoice
    if reason := can_restyle(inv):
        raise RestyleError(reason)
    before = dict(inv.snapshot or {})
    if not before:  # very old invoices: freeze today's data once, as approval would have
        bank = next((a for a in b.issuer.bank_accounts if a.id == inv.bank_account_id), None)
        before = svc.snapshot_for(b.issuer, b.client, bank, None)
    inv.snapshot = {
        **before,
        "layout": template.layout,
        "options": dict(template.options or {}),
        "logo_path": b.issuer.logo_path,
    }
    inv.template_id = template.id
    pdf = await svc.render_bundle_pdf(session, b)
    folder = settings.uploads_dir / "invoices" / b.issuer.code
    path = folder / f"{inv.number}.pdf"
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    if inv.pdf_path:
        await asyncio.to_thread(_keep_previous, Path(inv.pdf_path), inv.number)
    await asyncio.to_thread(path.write_bytes, pdf)
    inv.pdf_path = str(path)
    audit(
        session,
        actor,
        "invoice.restyled",
        f"invoice:{inv.id}",
        {
            "number": inv.number,
            "template": template.name,
            "layout": template.layout,
            "previous_layout": before.get("layout"),
        },
    )


async def restyle_company(
    session: AsyncSession,
    settings: Settings,
    company: Company,
    template: InvoiceTemplate,
    actor: str,
) -> int:
    """All issued (non-imported) invoices of ``company``; commits after each one."""
    ids = (
        await session.scalars(
            select(Invoice.id)
            .where(
                Invoice.issuer_id == company.id,
                Invoice.number.is_not(None),
                Invoice.status != InvoiceStatus.DRAFT,
                Invoice.source != InvoiceSource.IMPORT,
            )
            .order_by(Invoice.id)
        )
    ).all()
    for invoice_id in ids:
        b = await svc.load_bundle(session, invoice_id)
        await restyle(session, settings, b, template, actor)
        await session.commit()
    return len(ids)
