"""Learn from the previous invoice to the same client.

When a new draft goes to a client we invoiced before, the last issued invoice is the best
guide: its line wording, a percentage fee line (e.g. "Service Fee (2%)"), its note and payment
terms and VAT. For invoices made here the lines are in the database. For imported invoices
only the total is stored, so the original PDF is read once by Claude and the result is cached
in the invoice's snapshot (`snapshot["original"]`). Nothing is applied by itself: the bot only
offers it with buttons.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Invoice, InvoiceSource, InvoiceStatus
from app.invoices import service as svc

log = logging.getLogger(__name__)
CENT = Decimal("0.01")
_PCT = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")


@dataclass
class PastLine:
    description: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal


@dataclass
class Pattern:
    invoice_id: int
    number: str
    lines: list[PastLine] = field(default_factory=list)
    fee_percent: Decimal | None = None
    fee_line: PastLine | None = None
    base_line: PastLine | None = None
    notes: str | None = None
    terms_days: int | None = None
    vat_rate: Decimal | None = None

    @property
    def useful(self) -> bool:
        return bool(self.fee_percent or self.notes or self.terms_days is not None or self.lines)


def _money(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def detect_fee(lines: list[PastLine]) -> tuple[PastLine, PastLine, Decimal] | None:
    """A line that is p% of the other lines (e.g. a 2% service fee on an ad spend)."""
    if len(lines) < 2:
        return None
    for fee in reversed(lines):
        others = [ln for ln in lines if ln is not fee]
        base = sum((ln.amount for ln in others), Decimal(0))
        if base <= 0 or fee.amount <= 0:
            continue
        pct = fee.amount / base * 100
        printed = _PCT.search(fee.description)
        if printed:
            stated = Decimal(printed.group(1).replace(",", "."))
            if abs(pct - stated) <= Decimal("0.05"):
                return fee, max(others, key=lambda x: x.amount), stated.normalize()
            continue
        rounded = (pct * 4).quantize(Decimal(1), rounding=ROUND_HALF_UP) / 4  # nearest 0.25
        if Decimal("0.1") <= rounded <= Decimal("30") and abs(pct - rounded) <= Decimal("0.01"):
            return fee, max(others, key=lambda x: x.amount), rounded.normalize()
    return None


async def previous_invoice(
    session: AsyncSession, issuer_id: int, client_id: int, exclude_id: int | None = None
) -> Invoice | None:
    q = (
        select(Invoice)
        .where(
            Invoice.issuer_id == issuer_id,
            Invoice.counterparty_id == client_id,
            Invoice.kind == "invoice",
            Invoice.number.is_not(None),
            Invoice.status.not_in((InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED)),
        )
        .order_by(Invoice.issue_date.desc().nulls_last(), Invoice.id.desc())
        .limit(1)
    )
    if exclude_id:
        q = q.where(Invoice.id != exclude_id)
    return await session.scalar(q)


def _from_cache(raw: dict[str, Any]) -> tuple[list[PastLine], str | None, int | None, Any]:
    lines = [
        PastLine(
            x["description"], Decimal(x["quantity"]), Decimal(x["unit_price"]), Decimal(x["amount"])
        )
        for x in raw.get("lines", [])
    ]
    vat = raw.get("vat_rate")
    return lines, raw.get("notes"), raw.get("terms_days"), Decimal(vat) if vat else None


async def _read_original(parser, inv: Invoice) -> dict[str, Any] | None:  # noqa: ANN001
    """Read an imported invoice's PDF once (Claude); None when it can't be read."""
    from app.llm.parser import Attachment, ParserError

    if parser is None or not getattr(parser, "available", False) or not inv.pdf_path:
        return None
    path = Path(inv.pdf_path)
    if not await asyncio.to_thread(path.is_file):
        return None
    data = await asyncio.to_thread(path.read_bytes)
    try:
        doc = await parser.read_document(
            "Our own earlier invoice: read its line items, note and payment terms.",
            (Attachment("application/pdf", data),),
        )
    except ParserError as e:
        log.warning("could not read %s: %s", inv.number, e)
        return None
    lines = []
    for ln in doc.lines:
        amount = ln.amount
        qty = ln.quantity or Decimal(1)
        price = ln.unit_price if ln.unit_price is not None else amount
        if amount is None and price is not None:
            amount = _money(qty * price)
        if not ln.description or amount is None or price is None:
            continue
        lines.append(
            {
                "description": ln.description,
                "quantity": str(qty),
                "unit_price": str(price),
                "amount": str(_money(amount)),
            }
        )
    terms = doc.payment_terms_days
    if terms is None and doc.issue_date and doc.due_date:
        terms = (doc.due_date - doc.issue_date).days
    return {
        "recipient": doc.recipient.filled() if doc.recipient else {},
        "lines": lines,
        "notes": doc.notes,
        "terms_days": terms,
        "vat_rate": str(doc.vat_rate) if doc.vat_rate is not None else None,
    }


async def pattern_of(session: AsyncSession, inv: Invoice, parser=None) -> Pattern:  # noqa: ANN001
    """What the invoice looked like (lines, fee, note, terms). Caches an imported PDF's
    reading in the snapshot (the caller commits)."""
    if inv.source == InvoiceSource.IMPORT:
        cached = (inv.snapshot or {}).get("original")
        if cached is None:
            cached = await _read_original(parser, inv)
            if cached is not None:
                inv.snapshot = {**(inv.snapshot or {}), "original": cached}
        lines, notes, terms, vat = _from_cache(cached or {})
    else:
        b = await svc.load_bundle(session, inv.id)
        lines = [
            PastLine(ln.description, ln.quantity, ln.unit_price, ln.amount)
            for ln in sorted(b.invoice.lines, key=lambda x: x.position)
        ]
        notes = inv.notes
        terms = (inv.due_date - inv.issue_date).days if inv.due_date and inv.issue_date else None
        vat = inv.vat_rate
    p = Pattern(inv.id, inv.number or "", lines, notes=notes, terms_days=terms, vat_rate=vat)
    found = detect_fee(lines)
    if found:
        p.fee_line, p.base_line, p.fee_percent = found
    elif lines:
        p.base_line = max(lines, key=lambda x: x.amount)
    return p


MODES = ("on_top", "included", "terms", "split")


def split_pro_rata(amount: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Share `amount` in the proportions of `weights`; the cents add up exactly."""
    total = sum(weights, Decimal(0))
    if total <= 0:
        return [_money(amount)] + [Decimal("0.00")] * (len(weights) - 1)
    parts = [_money(amount * w / total) for w in weights]
    parts[-1] += _money(amount) - sum(parts, Decimal(0))
    return parts


def lines_for(p: Pattern, amount: Decimal, mode: str) -> list[svc.LineInput]:
    """New lines for `amount` following the pattern.

    on_top: amount is the base, the fee is added on top (120,000 + 2% = 122,400).
    included: amount is the total, split into base and fee (120,000 = 117,647.06 + 2,352.94).
    terms: one line with the previous main line's wording, for the amount."""
    base_text = p.base_line.description if p.base_line else "Services"
    if mode == "split":
        parts = [ln for ln in p.lines if ln is not p.fee_line] or p.lines
        shares = split_pro_rata(amount, [ln.amount for ln in parts])
        return [
            svc.LineInput(ln.description, Decimal(1), share)
            for ln, share in zip(parts, shares, strict=True)
        ]
    if mode in ("on_top", "included") and p.fee_percent and p.fee_line:
        rate = p.fee_percent / 100
        if mode == "on_top":
            base, fee = _money(amount), _money(amount * rate)
        else:
            base = _money(amount / (1 + rate))
            fee = _money(amount) - base
        return [
            svc.LineInput(base_text, Decimal(1), base),
            svc.LineInput(p.fee_line.description, Decimal(1), fee),
        ]
    return [svc.LineInput(base_text, Decimal(1), _money(amount))]


def offer_text(p: Pattern, client_name: str, amount: Decimal, currency: str) -> str:
    from html import escape

    def m(v: Decimal) -> str:
        return f"{v:,.2f}"

    rows = []
    for ln in p.lines[:5]:
        rows.append(f"• {escape(ln.description.splitlines()[0][:60])} — {m(ln.amount)}")
    parts = [
        f"💡 Your last invoice to <b>{escape(client_name)}</b> was <b>{escape(p.number)}</b>:",
        *rows,
    ]
    extra = []
    if p.terms_days is not None:
        extra.append(f"{p.terms_days} days to pay")
    if p.vat_rate is not None:
        extra.append(f"VAT {p.vat_rate.normalize()}%")
    if p.notes:
        extra.append("its note")
    if extra:
        parts.append("Also: " + ", ".join(extra) + ".")
    if p.fee_percent:
        fee = _money(amount * p.fee_percent / 100)
        parts.append(
            f"\nShould this one have the same <b>{p.fee_percent}% fee</b>? "
            f"{m(amount)} + {m(fee)} = <b>{m(amount + fee)} {currency}</b>, "
            f"or {m(amount)} including the fee."
        )
    elif len(p.lines) > 1:
        parts.append(
            "\nUse the same lines for this one (the amount split in the same proportions) or "
            "one line? Or press Edit on the draft and write the split you want."
        )
    else:
        parts.append("\nUse the same wording, terms and note for this one?")
    return "\n".join(parts)


# --- client details from history ----------------------------------------------------------

_COUNTRY_HINTS = (
    ("england", "United Kingdom"),
    ("scotland", "United Kingdom"),
    ("wales", "United Kingdom"),
    ("northern ireland", "United Kingdom"),
    ("united kingdom", "United Kingdom"),
    ("bulgaria", "Bulgaria"),
    ("българия", "Bulgaria"),
)


def country_from_address(*parts: str | None) -> str | None:
    """A country that is written in the address itself ("London, England, EC2A 4NE")."""
    text = " ".join(p for p in parts if p).lower()
    for word, country in _COUNTRY_HINTS:
        if re.search(rf"\b{re.escape(word)}\b", text):
            return country
    return None


async def fill_client_from_history(
    session: AsyncSession,
    client,
    parser=None,  # noqa: ANN001
) -> tuple[list[str], str | None]:
    """Fill the client's empty fields from its latest invoices: the details printed on our own
    invoices (snapshot) or on imported ones (read once from the PDF, cached). As a last resort
    the country written in the address. Returns (changed attributes, where from). Never
    overwrites a filled field. The caller commits."""
    from app.invoices import completeness as comp
    from app.llm.parser import PartyDetails

    invoices = (
        await session.scalars(
            select(Invoice)
            .where(
                Invoice.counterparty_id == client.id,
                Invoice.number.is_not(None),
                Invoice.status != InvoiceStatus.DRAFT,
            )
            .order_by(Invoice.issue_date.desc().nulls_last(), Invoice.id.desc())
            .limit(5)
        )
    ).all()
    for inv in invoices:
        snap = inv.snapshot or {}
        found: dict[str, str] = {}
        if inv.source == InvoiceSource.IMPORT:
            original = snap.get("original")
            if original is None or "recipient" not in original:
                read = await _read_original(parser, inv)
                if read is not None:
                    original = {**(original or {}), **read}
                    inv.snapshot = {**snap, "original": original}
            found = dict((original or {}).get("recipient") or {})
        else:
            cust = snap.get("customer") or {}
            found = {
                "name": cust.get("name"),
                "company_number": cust.get("eik"),
                "vat_id": cust.get("vat_id"),
                "address": cust.get("address"),
                "city": cust.get("city"),
                "country": cust.get("country"),
            }
        found.pop("name", None)  # the legal name on the profile is never replaced from here
        changed = comp.apply_details(
            client, PartyDetails.model_validate({k: v for k, v in found.items() if v})
        )
        if changed:
            return changed, inv.number
    if not (client.country or "").strip():
        guess = country_from_address(client.city, client.address)
        if guess:
            client.country = guess
            return ["country"], "the address"
    return [], None
