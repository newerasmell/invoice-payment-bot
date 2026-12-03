"""Invoice number series: prefix (may contain {year}) + zero-padded sequence.

Examples: prefix "" and 10 digits → 0000000042; prefix "INV-{year}-" and 3 digits →
INV-2026-007. With {year} the sequence starts again at 1 in a new year. A company's series
can be taken over from its imported invoices, so numbering continues where the real
invoices left off.
"""

import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.models import Company, Invoice, InvoiceSource, InvoiceStatus

DEFAULT_DIGITS = 10
_TAIL = re.compile(r"^(.*?)(\d+)$")


@dataclass(frozen=True)
class Series:
    prefix: str  # as stored on the company, e.g. "INV-{year}-"
    digits: int
    n: int


def digits_of(company: Company) -> int:
    return company.invoice_number_digits or DEFAULT_DIGITS


def format_number(prefix: str, digits: int, n: int, year: int) -> str:
    return f"{prefix.replace('{year}', str(year))}{n:0{digits}d}"


def parse(number: str, year: int | None = None) -> Series | None:
    """Split "INV-2026-006" into prefix "INV-{year}-" (when 2026 is the invoice's year), 3, 6."""
    m = _TAIL.match((number or "").strip())
    if not m or len(m.group(1)) > 16:
        return None
    prefix = m.group(1)
    if year and str(year) in prefix:
        prefix = prefix.replace(str(year), "{year}", 1)
    return Series(prefix, len(m.group(2)), int(m.group(2)))


def in_series(company: Company, number: str, year: int | None) -> int | None:
    """The sequence number if `number` belongs to the company's current series."""
    s = parse(number, year)
    if s is None or s.prefix != (company.invoice_prefix or ""):
        return None
    return s.n if s.digits == digits_of(company) else None


@dataclass
class Suggestion:
    prefix: str
    digits: int
    next_n: int
    latest: str
    example: str


def _year(inv: Invoice) -> int | None:
    return inv.issue_date.year if inv.issue_date else None


async def suggestion(
    session: AsyncSession, company: Company, today: date | None = None
) -> Suggestion | None:
    """If the company's latest issued invoice uses another series than the company is set to,
    propose that series and the next number in it."""
    today = today or date.today()
    invoices = (
        await session.scalars(
            select(Invoice).where(
                Invoice.issuer_id == company.id,
                Invoice.number.is_not(None),
                Invoice.status != InvoiceStatus.DRAFT,
            )
        )
    ).all()
    if not invoices:
        return None
    latest = max(invoices, key=lambda i: (i.issue_date or date.min, i.id))
    s = parse(latest.number, _year(latest))
    if s is None or in_series(company, latest.number, _year(latest)) is not None:
        return None
    yearly = "{year}" in s.prefix
    same = [
        p.n
        for i in invoices
        if (p := parse(i.number, _year(i)))
        and p.prefix == s.prefix
        and p.digits == s.digits
        and (not yearly or _year(i) == today.year)
    ]
    next_n = (max(same) + 1) if same else 1
    return Suggestion(
        s.prefix,
        s.digits,
        next_n,
        latest.number,
        format_number(s.prefix, s.digits, next_n, today.year),
    )


def apply(company: Company, sug: Suggestion, actor: str, session: AsyncSession) -> None:
    old = (company.invoice_prefix, digits_of(company), company.invoice_next_number)
    company.invoice_prefix = sug.prefix
    company.invoice_number_digits = sug.digits
    company.invoice_next_number = sug.next_n
    company.invoice_number_year = date.today().year if "{year}" in sug.prefix else None
    audit(
        session,
        actor,
        "company.numbering",
        f"company:{company.id}",
        {"from": f"{old[0]}·{old[1]}·{old[2]}", "to": sug.example, "after": sug.latest},
    )


async def auto_adopt(session: AsyncSession, company: Company, actor: str) -> Suggestion | None:
    """Take over the imported series automatically while this system has issued no invoices
    of its own for the company (nothing to conflict with). Otherwise the admin proposes it."""
    own = await session.scalar(
        select(Invoice.id).where(
            Invoice.issuer_id == company.id,
            Invoice.number.is_not(None),
            Invoice.source != InvoiceSource.IMPORT,
        )
    )
    if own is not None:
        return None
    sug = await suggestion(session, company)
    if sug is not None:
        apply(company, sug, actor, session)
    return sug
