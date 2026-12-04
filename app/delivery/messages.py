"""Texts sent to clients together with an invoice. Plain English; the subject and message
can be changed per company (Admin → Settings → Email), with placeholders."""

from html import escape

from app.config import Settings
from app.db.models import Company, Counterparty, Invoice
from app.money import fmt_money

DEFAULT_SUBJECT = "{document} {number} from {company}"
DEFAULT_BODY = """{greeting}

Please find attached {document_lower} {number} from {company} for {amount}{due_text}.

Kind regards,
{company}"""
PLACEHOLDERS = {
    "{client}": "client's legal name",
    "{contact}": "contact person (or empty)",
    "{greeting}": "“Dear <contact>,” or “Hello,”",
    "{number}": "invoice number",
    "{amount}": "total with currency",
    "{due_date}": "due date",
    "{company}": "our company's legal name",
    "{document}": "Invoice / Credit note",
    "{link}": "link to view the invoice",
}


def _label(inv: Invoice) -> str:
    return "Credit note" if inv.kind == "credit_note" else "Invoice"


def values(inv: Invoice, issuer: Company, client: Counterparty, link: str | None) -> dict[str, str]:
    doc = _label(inv)
    return {
        "client": client.name,
        "contact": client.contact_name or "",
        "greeting": f"Dear {client.contact_name}," if client.contact_name else "Hello,",
        "number": inv.number or "",
        "amount": fmt_money(inv.amount_gross, inv.currency),
        "due_date": f"{inv.due_date:%d.%m.%Y}" if inv.due_date else "",
        "due_text": f", due on {inv.due_date:%d.%m.%Y}" if inv.due_date else "",
        "company": issuer.legal_name or issuer.name,
        "document": doc,
        "document_lower": doc.lower(),
        "link": link or "",
    }


def _fill(template: str, vals: dict[str, str]) -> str:
    out = template
    for k, v in vals.items():
        out = out.replace("{" + k + "}", v)
    return out


def templates_for(settings: Settings | None, issuer: Company) -> tuple[str, str]:
    from app.settings_store import env_code

    code = env_code(issuer.code)
    subject = (settings.ui_value(f"email.{code}.subject") if settings else None) or DEFAULT_SUBJECT
    body = (settings.ui_value(f"email.{code}.body") if settings else None) or DEFAULT_BODY
    return subject, body


def subject(inv: Invoice, issuer: Company, settings: Settings | None = None) -> str:
    tpl, _ = templates_for(settings, issuer)
    return _fill(tpl, values(inv, issuer, Counterparty(name=""), None)).strip()


def _payment(inv: Invoice) -> dict[str, str] | None:
    bank = (inv.snapshot or {}).get("bank") or {}
    if not bank.get("iban") or inv.kind == "credit_note":
        return None
    return {"IBAN": bank["iban"], "BIC": bank.get("bic") or "", "Reference": inv.number or ""}


def body(
    inv: Invoice,
    issuer: Company,
    client: Counterparty,
    link: str | None,
    settings: Settings | None = None,
) -> str:
    """Plain-text version (always sent, with the HTML one)."""
    _, tpl = templates_for(settings, issuer)
    vals = values(inv, issuer, client, link)
    text = _fill(tpl, vals).strip()
    extra = []
    pay = _payment(inv)
    if pay:
        extra += ["", "Payment details:"] + [f"{k}: {v}" for k, v in pay.items() if v]
    if link and "{link}" not in tpl:
        extra += ["", f"View or download the {vals['document_lower']}: {link}"]
    return text + ("\n" + "\n".join(extra) if extra else "")


def html(
    inv: Invoice,
    issuer: Company,
    client: Counterparty,
    link: str | None,
    settings: Settings | None = None,
) -> str:
    """A simple, mail-client-safe HTML version: the message, a summary card, payment details
    and a button to the invoice."""
    _, tpl = templates_for(settings, issuer)
    vals = values(inv, issuer, client, link)
    paragraphs = [p.strip() for p in _fill(tpl, vals).strip().split("\n\n") if p.strip()]
    body_html = "".join(
        f'<p style="margin:0 0 14px">{escape(p).replace(chr(10), "<br>")}</p>' for p in paragraphs
    )
    rows = [("Number", vals["number"]), ("Amount", vals["amount"])]
    if vals["due_date"]:
        rows.append(("Due date", vals["due_date"]))
    pay = _payment(inv)
    if pay:
        rows += [(k, v) for k, v in pay.items() if v]
    table = "".join(
        '<tr><td style="padding:6px 16px 6px 0;color:#555d66;width:110px;white-space:nowrap">'
        f"{escape(k)}</td>"
        f'<td style="padding:6px 0;font-weight:600">{escape(v)}</td></tr>'
        for k, v in rows
    )
    button = (
        f'<p style="margin:22px 0 0"><a href="{escape(link)}" style="display:inline-block;'
        f"background:#16191d;color:#ffffff;text-decoration:none;padding:11px 20px;"
        f'border-radius:999px;font-weight:600">View {escape(vals["document_lower"])}</a></p>'
        if link
        else ""
    )
    return f"""<!doctype html><html><body style="margin:0;background:#f6f7f8;padding:24px 12px;
font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.55;color:#16191d">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px;
background:#ffffff;border:1px solid #e3e6e9;border-radius:12px"><tr><td style="padding:28px">
<div style="font-weight:700;font-size:17px;margin-bottom:18px">{escape(vals["company"])}</div>
{body_html}
<table role="presentation" cellspacing="0" cellpadding="0" style="width:100%;margin-top:6px;
border-top:1px solid #e3e6e9;padding-top:8px">{table}</table>
{button}
<p style="margin:22px 0 0;color:#555d66;font-size:13px">The {escape(vals["document_lower"])} is
attached as a PDF.</p>
</td></tr></table></td></tr></table></body></html>"""


def telegram_caption(inv: Invoice, issuer: Company, link: str | None) -> str:
    text = (
        f"{_label(inv)} {inv.number} from {issuer.legal_name or issuer.name}\n"
        f"Amount: {fmt_money(inv.amount_gross, inv.currency)}"
    )
    if inv.due_date:
        text += f"\nDue: {inv.due_date:%d.%m.%Y}"
    if link:
        text += f"\n{link}"
    return text
