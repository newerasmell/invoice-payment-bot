"""All user-facing bot strings live here."""

from decimal import Decimal
from html import escape

from app.bank.base import Balance, Transfer
from app.db.models import Company, TransferDirection
from app.money import fmt_money
from app.redact import redact_iban

START = (
    "<b>Invoice &amp; Payment Bot</b>\n"
    "Hi {name}, you are signed in as <b>{role}</b>.\n"
    "Send /help to see what I can do."
)

HELP = (
    "<b>Invoices</b>\n"
    "Just write what to invoice, e.g. <i>Invoice Client Ltd 1200 EUR from Z, consulting</i>.\n"
    "I prepare a draft PDF for approval; nothing is sent without your click.\n"
    "Send a photo or PDF (another invoice, a supplier's invoice to pay, a company card) and "
    "choose what to do with it.\n\n"
    "<b>Commands</b>\n"
    "/invoices - recent invoices\n"
    "/payments - recent bank transfers\n"
    "/instructions - payments we have to make\n"
    "/rules - automatic invoicing rules\n"
    "/companies - company profiles\n"
    "/balance &lt;company&gt; - account balance\n"
    "/report [last|30|year|YYYY-MM] - money in/out, owed, to pay\n"
    "/requests - client invoice requests waiting\n"
    "/inbox - supplier invoices received by email\n"
    "/credit &lt;number&gt; [reason] - credit note for an issued invoice\n"
    "/cancel - stop the current edit or question\n"
    "/help - this message"
)

HELP_DEV = (
    "\n\n<b>Dev (mock bank only)</b>\n"
    "/dev_simulate_incoming &lt;company&gt; &lt;amount&gt; &lt;payer&gt; [reference]\n"
    "/dev_simulate_outgoing &lt;company&gt; &lt;amount&gt; &lt;beneficiary&gt; [iban] [reference]\n"
    'Use quotes for names with spaces: "Client Ltd".'
)

NO_COMPANIES = "No companies yet. Add them to config/companies.yaml and restart."
COMPANY_NOT_FOUND = "Unknown company <code>{key}</code>. Known: {known}"
NO_BANK_ACCOUNT = "Company <b>{name}</b> has no bank account linked to the bank API."
BALANCE_USAGE = "Usage: /balance &lt;company&gt;"
BANK_ERROR = "Could not reach the bank: {error}"
DEV_USAGE_IN = (
    "Usage: /dev_simulate_incoming &lt;company&gt; &lt;amount&gt; &lt;payer&gt; [reference]"
)
DEV_USAGE_OUT = (
    "Usage: /dev_simulate_outgoing &lt;company&gt; &lt;amount&gt; &lt;beneficiary&gt; "
    "[iban] [reference]"
)
BAD_AMOUNT = "Invalid amount: <code>{value}</code>"
BAD_ARGS = "Could not parse the arguments: {error}"


def companies(items: list[Company]) -> str:
    lines = ["<b>Companies</b>"]
    for c in items:
        ids = " · ".join(x for x in (c.eik and f"EIK {c.eik}", c.vat_id and f"VAT {c.vat_id}") if x)
        lines.append(f"\n<b>{escape(c.code)}</b> - {escape(c.legal_name or c.name)}")
        if ids:
            lines.append(escape(ids))
        for a in c.bank_accounts:
            star = " (default)" if a.is_default else ""
            iban = escape(redact_iban(a.iban))
            lines.append(f"  {escape(a.currency)}: <code>{iban}</code>{star}")
    return "\n".join(lines)


def balance(company: Company, bal: Balance) -> str:
    return (
        f"<b>{escape(company.name)}</b> - account <code>{escape(bal.account)}</code>\n"
        f"Balance: <b>{fmt_money(bal.balance, bal.currency)}</b>\n"
        f"Available: {fmt_money(bal.available, bal.currency)}"
    )


def simulated(t: Transfer) -> str:
    arrow = "Incoming" if t.direction == TransferDirection.INCOMING else "Outgoing"
    return (
        f"<b>[MOCK] {arrow} transfer created</b>\n"
        f"ID: <code>{escape(t.external_id)}</code>\n"
        f"Amount: <b>{fmt_money(t.amount, t.currency)}</b>\n"
        f"Payer: {escape(t.payer_name or '-')}\n"
        f"Beneficiary: {escape(t.beneficiary_name or '-')}\n"
        f"Reference: {escape(t.reference or '-')}\n"
        f"Status: {escape(t.status)}"
    )


# --- invoices -------------------------------------------------------------------------

PARSER_DISABLED = (
    "Free-text invoices are off: ANTHROPIC_API_KEY is not set. Ask an admin to add it."
)
READING = "Reading your request…"
NOT_AN_INVOICE = (
    "I can prepare invoices from a message like:\n"
    "<i>Invoice Client Ltd 1200 EUR from Z for consulting services</i>\n\nSend /help for commands."
)
DEFAULT_LINE = "Services"
NO_DESCRIPTION = (
    'No description of the service was given, so the line says "Services". Tap Edit to change it'
)
NEED_AMOUNT = "I need at least one item with an amount to draft an invoice."
NO_COMPANIES_FOR_USER = "No companies are available to you. Create one in the admin panel first."
PICK_ISSUER = "Which of our companies issues this invoice?"
PICK_CLIENT = "Who is the client{hint}?"
CREATE_CLIENT = "➕ New client “{name}”"
CANCEL = "✖ Cancel"
CANCELLED = "Cancelled."
FLOW_EXPIRED = "This request has expired. Please send it again."
EDIT_PROMPT = (
    "What should change? E.g. <i>make it 1500 EUR</i>, <i>add a line Hosting 2 × 50</i>, "
    "<i>VAT 0%</i>, <i>due in 30 days</i>. Send /cancel to stop editing."
)
EDIT_STOPPED = "That draft is no longer editable (approved or rejected), so I left edit mode."
EDIT_FAILED_CLIENT = "I couldn't match that client; the draft keeps {name}."
ONLY_APPROVERS = "Only approvers can approve invoices."
NO_SECOND_APPROVER = (
    "⚠️ No other approver has access to this company. Add one (AllowedUser, role approver) "
    "so the second approval can be given."
)


def first_approval_done(what: str, amount, currency: str, limit) -> str:  # noqa: ANN001
    return (
        f"☑️ First approval recorded for {what} ({fmt_money(amount, currency)}). It is above "
        f"the limit of {limit:,.2f}, so a <b>second approver</b> must approve it too. "
        "I've asked the other approvers."
    )


def second_approval_request(what: str, by: str) -> str:
    return f"✍️ <b>Second approval needed</b> for {what}, already approved by {escape(by)}."


NOT_YOUR_COMPANY = "You are not allowed to act for this company."
PDF_UNAVAILABLE = "(PDF engine unavailable on the server: {error})"
NOT_NOW = "OK. Use /invoices to send it later."
NO_INVOICES = "No invoices yet."

BTN_APPROVE, BTN_EDIT, BTN_REJECT = "✅ Approve", "✏️ Edit", "❌ Reject"
BTN_NOTE, BTN_REMOVE_NOTE = "📝 Note", "✖ Remove the note"
PICK_NOTE = "📝 Pick a note for this invoice (it is added to the notes on the PDF):"
NO_NOTE_PRESETS = "No note presets yet. Add them in the admin panel → Note presets."
BTN_SEND, BTN_NOT_NOW = "📤 Send to client", "Not now"


def doc_label(inv) -> str:  # noqa: ANN001
    return "Credit note" if getattr(inv, "kind", "invoice") == "credit_note" else "Invoice"


CREDIT_USAGE = (
    "Usage: /credit &lt;invoice number&gt; [reason]\n"
    "Creates a draft credit note for the full amount of an issued invoice. When approved it "
    "gets the next number in the issuer's series and the invoice is cancelled (a paid one stays "
    "paid; refund it in the bank). Check the wording with your accountant."
)
CREDIT_NOT_FOUND = "No issued invoice with number <code>{number}</code>."
CREDIT_HEADER = "🧾 <b>Credit note</b> to invoice {number} of {date}"


def draft_caption(inv, issuer, client, warnings: list[str]) -> str:  # noqa: ANN001
    lines = [
        f"<b>Draft {doc_label(inv).lower()}</b> · {escape(issuer.code)} → {escape(client.name)}",
    ]
    for li in inv.lines[:8]:
        qty = f"{li.quantity.normalize():f}"
        lines.append(
            f"• {escape(li.description[:60])} — {qty} × {li.unit_price:,.2f} = {li.amount:,.2f}"
        )
    if len(inv.lines) > 8:
        lines.append(f"… and {len(inv.lines) - 8} more")
    lines.append(
        f"Net {inv.amount_net:,.2f} · VAT {inv.vat_rate.normalize():f}% {inv.amount_vat:,.2f}"
    )
    lines.append(f"<b>Total {fmt_money(inv.amount_gross, inv.currency)}</b>")
    if inv.due_date:
        lines.append(f"Due {inv.due_date:%d.%m.%Y} (counted from approval)")
    lines += [f"⚠️ {escape(w)}" for w in warnings]
    return "\n".join(lines)[:1000]


def approved_caption(inv, issuer, client, link: str | None) -> str:  # noqa: ANN001
    text = (
        f"✅ <b>{doc_label(inv)} {escape(inv.number)}</b> approved\n"
        f"{escape(issuer.legal_name or issuer.name)} → {escape(client.name)}\n"
        f"<b>{fmt_money(inv.amount_gross, inv.currency)}</b>"
    )
    if inv.due_date:
        text += f", due {inv.due_date:%d.%m.%Y}"
    if link:
        text += f"\nLink for the client: {escape(link)}"
    return text


def delivery_report(number: str, results, dry_run: bool) -> str:  # noqa: ANN001
    icons = {"sent": "✅", "dry_run": "🧪", "failed": "❗", "skipped": "➖"}
    head = f"<b>Invoice {escape(number)}</b>" + (
        " — DRY RUN, nothing reached the client" if dry_run else ""
    )
    rows = [
        f"{icons.get(r.status, '•')} {escape(r.channel)} → {escape(r.recipient)}: "
        + escape(r.status)
        + (f" ({escape(r.detail)})" if r.detail else "")
        for r in results
    ]
    return "\n".join([head, *rows])


def invoice_list(items) -> str:  # noqa: ANN001
    rows = ["<b>Recent invoices</b>"]
    for inv, issuer_code, client_name in items:
        num = inv.number or f"draft #{inv.id}"
        if getattr(inv, "kind", "invoice") == "credit_note":
            num = f"credit note {num}"
        rows.append(
            f"{escape(num)} · {escape(issuer_code)} → {escape(client_name)} · "
            f"{fmt_money(inv.amount_gross, inv.currency)} · {inv.status.value}"
            + (f" · {fmt_money(inv.remaining, inv.currency)} due" if inv.partially_paid else "")
        )
    return "\n".join(rows)


# --- payments -------------------------------------------------------------------------

NO_TRANSFERS = "No bank transfers seen yet."
NOT_A_PAYMENT = "Marked as not an invoice payment."
ONLY_APPROVERS_PAY = "Only approvers can confirm payments."
SYNC_RUNNING = "Checking the bank…"
SYNC_DONE = "Bank checked: {n} new payment event(s)."


def _payer(bt) -> str:  # noqa: ANN001
    who = escape(bt.payer_name or "unknown payer")
    if bt.payer_account:
        who += f" (<code>{escape(redact_iban(bt.payer_account))}</code>)"
    return who


def payment_paid(bt, company, inv) -> str:  # noqa: ANN001
    return (
        f"💰 <b>Received {fmt_money(bt.amount, bt.currency)}</b> from {_payer(bt)}\n"
        f"for invoice <b>{escape(inv.number)}</b>"
        + (f" ({escape(company.code)})" if company else "")
        + paid_state(inv)
        + (f"\nReason: {escape(bt.reference)}" if bt.reference else "")
    )


def paid_state(inv) -> str:  # noqa: ANN001
    if inv.status.value != "PAID":
        return (
            f" — <b>partial payment</b>: paid {fmt_money(inv.paid, inv.currency)} of "
            f"{fmt_money(inv.amount_gross, inv.currency)}, "
            f"<b>{fmt_money(inv.remaining, inv.currency)} still due</b>."
        )
    if inv.remaining < 0:
        return (
            f" — marked <b>PAID</b>, <b>overpaid by {fmt_money(-inv.remaining, inv.currency)}</b>."
        )
    return " — marked <b>PAID</b>."


def payment_review(bt, company, method: str, suggested) -> str:  # noqa: ANN001
    head = f"❓ <b>Incoming {fmt_money(bt.amount, bt.currency)}</b> from {_payer(bt)}" + (
        f" to {escape(company.code)}" if company else ""
    )
    lines = [head]
    if bt.reference:
        lines.append(f"Reason: {escape(bt.reference)}")
    if suggested is not None:
        lines.append(
            f"Possible match: invoice <b>{escape(suggested.number)}</b> "
            f"({_due_text(suggested)}) — {escape(method)}."
        )
    else:
        lines.append(f"No certain match ({escape(method)}).")
    lines.append("Which invoice does it pay?")
    return "\n".join(lines)


def _due_text(inv) -> str:  # noqa: ANN001
    total = fmt_money(inv.amount_gross, inv.currency)
    if inv.paid:
        return f"{total}, {fmt_money(inv.remaining, inv.currency)} still due"
    return total


def payment_confirmed(number: str, user_name: str) -> str:
    return f"✅ Confirmed as payment of invoice <b>{escape(number)}</b> by {escape(user_name)}."


def transfers_list(rows) -> str:  # noqa: ANN001
    out = ["<b>Recent bank transfers</b>"]
    for bt, code, match_number, needs_review in rows:
        arrow = {"incoming": "⬅️", "outgoing": "➡️"}.get(bt.direction.value, "🔁")
        other = bt.payer_name if bt.direction.value == "incoming" else bt.beneficiary_name
        when = f"{bt.booked_at:%d.%m %H:%M}" if bt.booked_at else ""
        if match_number:
            state = f"✅ {escape(match_number)}"
        elif needs_review:
            state = "❓ needs review"
        else:
            state = escape(bt.status)
        out.append(
            f"{arrow} {when} {escape(code or '?')} · {fmt_money(bt.amount, bt.currency)} · "
            f"{escape((other or '-')[:30])} · {state}"
        )
    return "\n".join(out)


# --- rules ----------------------------------------------------------------------------

NO_RULES = "No rules yet. Create them in the admin panel (Rules)."


def rule_draft_header(trigger: str, target: str, received, percent, amount, currency: str) -> str:  # noqa: ANN001
    return (
        f"🔁 <b>Rule</b>: {escape(trigger)} received {fmt_money(received, currency)} → "
        f"{escape(target)} invoices {escape(trigger)} {fmt_money(amount, currency)} "
        f"(−{percent.normalize():f}%)"
    )


def rules_list(rows) -> str:  # noqa: ANN001
    out = ["<b>Rules</b>"]
    for rule, trigger, target, description in rows:
        state = "✅" if rule.enabled else "⏸"
        p = rule.params or {}
        if rule.type.value == "PAYOUT_ON_RECEIPT":
            dest = escape(p.get("name") or "") if p.get("iban") else f"<b>{escape(target)}</b>"
            how = {
                "percent": f"{p.get('value')}% of it",
                "fixed": f"{p.get('value')}",
                "remainder": f"all but {p.get('value')}",
            }.get(p.get("mode"), "?")
            out.append(
                f"{state} When <b>{escape(trigger)}</b> receives a payment → pay {dest} "
                f"{escape(how)} (payment instruction)"
            )
            continue
        pct = p.get("percent", "1.5")
        out.append(
            f"{state} When <b>{escape(trigger)}</b> receives a payment → <b>{escape(target)}</b> "
            f"invoices {escape(trigger)} for the amount −{escape(str(pct))}%"
            + (f" ({escape(description[:40])})" if description else "")
        )
    return "\n".join(out)


# --- completeness & documents ---------------------------------------------------------

UNSUPPORTED_FILE = (
    "I can read photos, PNG/JPG/WebP images and PDF files. That file type isn't supported."
)
FILE_TOO_BIG = "That file is too big (max {mb} MB)."
COLLECT_NOTHING_FOUND = "I couldn't find that in your reply. {question}"


def issuer_incomplete(code: str, gaps: list[str], link: str | None) -> str:
    text = (
        f"⛔ <b>{escape(code)}</b> can't issue invoices yet. Its profile is missing: "
        f"<b>{escape(', '.join(gaps))}</b>.\nComplete it in the admin panel"
    )
    return text + (f": {escape(link)}" if link else ".")


def ask_client_details(name: str, missing: str, known: dict[str, str]) -> str:
    lines = [f"📋 To invoice <b>{escape(name)}</b> I still need: <b>{escape(missing)}</b>."]
    if known:
        lines.append("Known so far: " + escape("; ".join(f"{k}: {v}" for k, v in known.items())))
    lines.append(
        "Reply in text (e.g. <i>company no 12345678, 1 Main St, London, United Kingdom</i>) "
        "or send a photo/PDF with their details. /cancel to stop."
    )
    return "\n".join(lines)


def details_saved(name: str, fields: str) -> str:
    return f"✅ Saved for {escape(name)}: {escape(fields)}."


# --- documents ------------------------------------------------------------------------

DOC_MENU = "What should I do with this document?"
BTN_DOC_INVOICE = "📄 Issue a similar invoice"
BTN_DOC_CLIENT = "👤 Save as client"
BTN_DOC_COMPANY = "🏢 Create/update our company"
BTN_DOC_PAY = "💳 Invoice to pay"
BTN_DOC_IMPORT = "📥 Our past invoice (import)"
BTN_IMPORT_CONFIRM = "✅ Import"
PICK_IMPORT_ISSUER = "Which of our companies issued this invoice?"
ONLY_APPROVERS_IMPORT = "Only approvers can import invoices (it moves the numbering)."
IMPORT_FIX_HINT = (
    "Fix it in the admin panel → Invoices → Import past invoices, or send a clearer file"
)
READING_DOC = "Reading the document…"
NOT_A_DOCUMENT = "I couldn't find company or invoice details in that file."
PICK_PARTY = "Which company in the document do you mean?"
NO_PARTY = "I couldn't find that company's details in the document."
PICK_PAYER = "Which of our companies pays this invoice?"
BTN_CONFIRM = "✅ Confirm"


def party_line(p) -> str:  # noqa: ANN001
    bits = [p.name, p.company_number and f"no {p.company_number}", p.city, p.country]
    return escape(" · ".join(b for b in bits if b))


def client_saved(c, created: bool, changed: list[str], missing: str, link: str | None) -> str:  # noqa: ANN001
    head = "👤 New client saved" if created else "👤 Client updated"
    lines = [f"{head}: <b>{escape(c.name)}</b>"]
    details = [
        c.eik and f"Company no: {c.eik}",
        c.vat_id and f"VAT: {c.vat_id}",
        ", ".join(x for x in (c.address, c.city, c.country) if x),
        c.email and f"Email: {c.email}",
    ]
    lines += [escape(d) for d in details if d]
    if not created:
        lines.append(f"Filled: {escape(', '.join(changed))}" if changed else "Nothing new to add.")
    if missing:
        lines.append(f"⚠️ Still missing for invoicing: {escape(missing)}")
    if link:
        lines.append(f"Edit: {escape(link)}")
    return "\n".join(lines)


def company_proposal(code: str, fields: dict[str, str], bank: str | None, update: bool) -> str:
    head = (
        f"🏢 Update our company <b>{escape(code)}</b> with:"
        if update
        else f"🏢 Create our company <b>{escape(code)}</b>:"
    )
    lines = [head] + [f"• {escape(k)}: {escape(v)}" for k, v in fields.items()]
    if bank:
        lines.append(f"• bank account: {escape(bank)}")
    if update and not fields and not bank:
        lines.append("Nothing new to add.")
    lines.append("Confirm to save. You can change anything later in the admin panel.")
    return "\n".join(lines)


def company_saved(code: str, created: bool, link: str | None) -> str:
    text = f"✅ Company <b>{escape(code)}</b> {'created' if created else 'updated'}."
    return text + (f"\nCheck it, add the logo and templates: {escape(link)}" if link else "")


# --- payment instructions -----------------------------------------------------------------

BTN_APPROVE_PAYMENT, BTN_CANCEL_PAYMENT = "✅ Approve payment", "✖ Cancel"
ONLY_APPROVERS_PAYMENT = "Only approvers can approve payments."
NO_INSTRUCTIONS = "No open payment instructions."
INSTRUCTION_CANCELLED = "Payment instruction cancelled."


def instruction_card(i, payer) -> str:  # noqa: ANN001
    status = {
        "PROPOSED": "waiting for internal approval",
        "AWAITING_BANK": "approved, waiting for the bank",
        "EXECUTED": "executed ✅",
        "CANCELLED": "cancelled",
    }.get(i.status.value, i.status.value)
    lines = [
        f"💳 <b>Payment instruction #{i.id}</b> — {escape(status)}",
        f"From: <b>{escape(payer.code)}</b> ({escape(payer.legal_name or payer.name)})",
        f"To: <b>{escape(i.to_name)}</b>",
        f"IBAN: <code>{escape(i.to_iban)}</code>",
    ]
    if i.to_bic:
        lines.append(f"BIC: <code>{escape(i.to_bic)}</code>")
    if i.to_bank_name:
        lines.append(f"Bank: {escape(i.to_bank_name)}")
    lines.append(f"Amount: <code>{i.amount:.2f}</code> {escape(i.currency)}")
    if i.reference:
        lines.append(f"Reference: <code>{escape(i.reference)}</code>")
    if i.supplier_invoice_number:
        inv = f"Invoice {escape(i.supplier_invoice_number)}"
        if i.supplier_invoice_date:
            inv += f" of {i.supplier_invoice_date:%d.%m.%Y}"
        if i.due_date:
            inv += f", due <b>{i.due_date:%d.%m.%Y}</b>"
        lines.append(inv)
    if i.note:
        lines.append(escape(i.note))
    return "\n".join(lines)


def instruction_approved(i, payer) -> str:  # noqa: ANN001
    return (
        f"✅ Approved internally. Now make the transfer in the <b>Paynetics panel of "
        f"{escape(payer.code)}</b> with exactly these details and confirm it with SMS/push.\n"
        f"I'll mark instruction #{i.id} as executed when the bank shows the payment."
    )


def instruction_executed(i, payer) -> str:  # noqa: ANN001
    return (
        f"✅ <b>Payment executed</b>: {escape(payer.code)} → {escape(i.to_name)} "
        f"{fmt_money(i.amount, i.currency)}"
        + (f" (invoice {escape(i.supplier_invoice_number)})" if i.supplier_invoice_number else "")
        + f". Instruction #{i.id} closed."
    )


def instructions_list(rows) -> str:  # noqa: ANN001
    out = ["<b>Open payment instructions</b>"]
    for i, code in rows:
        due = f", due {i.due_date:%d.%m}" if i.due_date else ""
        out.append(
            f"#{i.id} {escape(code)} → {escape(i.to_name[:28])} · "
            f"{fmt_money(i.amount, i.currency)} · {escape(i.status.value)}{due}"
        )
    return "\n".join(out)


def reminder_invoice(inv, issuer, client, days: int) -> str:  # noqa: ANN001
    when = "1 day" if days == 1 else f"{days} days"
    due = (
        f"{fmt_money(inv.remaining, inv.currency)} of {fmt_money(inv.amount_gross, inv.currency)}"
        " still due"
        if inv.partially_paid
        else fmt_money(inv.amount_gross, inv.currency)
    )
    return (
        f"⏰ <b>Invoice {escape(inv.number or '')}</b> ({escape(issuer.code)} → "
        f"{escape(client.name)}, {due}) is "
        f"<b>overdue by {when}</b> (due {inv.due_date:%d.%m.%Y}) and is not fully paid."
    )


def overdue_summary(items, link: str | None) -> str:  # noqa: ANN001
    """One message for many overdue invoices of a company."""
    totals: dict[str, Decimal] = {}
    for r in items:
        totals[r.currency] = totals.get(r.currency, Decimal(0)) + (r.amount or 0)
    worst = sorted(items, key=lambda r: -r.days)[:5]
    lines = [
        f"⏰ <b>{len(items)} invoices are overdue</b> — still owed "
        + ", ".join(f"<b>{fmt_money(v, k)}</b>" for k, v in sorted(totals.items()))
        + f"; the oldest is {worst[0].days} days late.",
        "Longest overdue:",
    ]
    for r in worst:
        first = r.text.split("</b>", 1)[0].replace("⏰ <b>", "")
        lines.append(f"• {first}: {fmt_money(r.amount or 0, r.currency)}, {r.days} days")
    lines.append(("Full list: " + escape(link)) if link else "Full list: admin → Finance.")
    return "\n".join(lines)


def chase_unlinked(company, items, link: str | None) -> str:  # noqa: ANN001
    totals: dict[str, Decimal] = {}
    for bt in items:
        totals[bt.currency] = totals.get(bt.currency, Decimal(0)) + bt.amount
    return (
        f"💸 <b>{escape(company.code)}: {len(items)} received payment(s) are not tied to an "
        "invoice yet</b> ("
        + ", ".join(fmt_money(v, k) for k, v in sorted(totals.items()))
        + "). Link them in Finance → Suggestions, or mark them as not an invoice payment."
        + (f"\n{escape(link)}" if link else "")
    )


def reminder_instruction(i, payer, hours: int) -> str:  # noqa: ANN001
    return (
        f"⏰ <b>Payment instruction #{i.id}</b> ({escape(payer.code)} → {escape(i.to_name)}, "
        f"{fmt_money(i.amount, i.currency)}) was approved {hours} h ago, but the bank doesn't "
        f"show the transfer yet. Make it in the Paynetics panel of {escape(payer.code)}, "
        "or cancel the instruction if it is no longer needed."
    )


# --- client invoice requests -------------------------------------------------------------

BTN_REQUEST_DRAFT = "📄 Create draft"
BTN_REQUEST_DECLINE = "✖ Decline"
NO_REQUESTS = "No client invoice requests waiting."
REQUEST_DECLINED = "Request declined. The client sees it as declined on their request page."
REQUEST_DRAFT_HEADER = "📨 <b>From a client request</b>: check it, then approve."


def request_card(req, company, client, total) -> str:  # noqa: ANN001
    state = {
        "NEW": "📨 <b>New invoice request</b>",
        "DRAFTED": "📄 Invoice request → draft created",
        "DECLINED": "✖ Invoice request declined",
    }[req.status.value]
    lines = [
        f"{state} #{req.id}",
        f"Client: <b>{escape(client.name)}</b>",
        f"Invoice from: <b>{escape(company.code)}</b> "
        f"({escape(company.legal_name or company.name)})",
    ]
    for li in req.lines[:10]:
        lines.append(
            f"• {escape(li['description'][:60])} — {escape(li['quantity'])} × "
            f"{Decimal(li['unit_price']):,.2f}"
        )
    lines.append(f"Total excl. VAT: <b>{fmt_money(total, req.currency)}</b>")
    if req.note:
        lines.append(f"Note: {escape(req.note[:300])}")
    if req.contact:
        lines.append(f"Contact: {escape(req.contact)}")
    return "\n".join(lines)


# --- /report ----------------------------------------------------------------------------

REPORT_USAGE = (
    "Usage: /report [last | 30 | year | YYYY-MM]\n"
    "No argument = this month. The full picture is in the admin panel → Finance."
)


def report(title: str, period, totals, receivables, open_summary, payables, tips, link) -> str:  # noqa: ANN001, PLR0913
    out = [f"📊 <b>{escape(title)}</b> · {escape(period.label)}"]
    currencies = sorted(set(totals) | set(receivables) | set(open_summary.by_bucket))
    if not currencies and not payables:
        out.append("No transfers or invoices.")
    for cur in currencies:
        out.append("")
        if cur in totals:
            t = totals[cur]
            out.append(
                f"💶 <b>{cur}</b> in {t.incoming:,.2f} · out {t.outgoing:,.2f} · "
                f"net <b>{t.net:,.2f}</b>"
            )
        if cur in receivables:
            r = receivables[cur]
            out.append(
                f"🧾 Invoiced {r.issued + r.credited:,.2f} ({r.count}) · paid {r.paid:,.2f} · "
                f"still due {r.outstanding:,.2f}"
            )
        if cur in open_summary.by_bucket:
            b = open_summary.by_bucket[cur]
            owed = sum(b.values())
            late = owed - b["Not due"]
            out.append(
                f"📥 Owed to us now <b>{owed:,.2f}</b>"
                + (f", of which <b>{late:,.2f} late</b>" if late else "")
            )
    if open_summary.partial:
        out.append(f"\n{open_summary.partial} invoice(s) partly paid.")
    if payables:
        total: dict[str, Decimal] = {}
        for i, _ in payables:
            total[i.currency] = total.get(i.currency, Decimal(0)) + i.amount
        out.append(
            "📤 We still have to pay: "
            + ", ".join(f"{v:,.2f} {k}" for k, v in sorted(total.items()))
            + f" ({len(payables)} instruction(s), /instructions)"
        )
    if tips.count:
        out.append(f"💡 {tips.count} suggestion(s) waiting in Finance.")
    if link:
        out.append(f"\n{escape(link)}")
    return "\n".join(out)


# --- supplier invoices by email -------------------------------------------------------------

BTN_MAIL_READ = "📄 Read & prepare payment"
BTN_MAIL_IGNORE = "✖ Ignore"
NO_MAIL = "No supplier invoices waiting from email."
MAIL_UNVERIFIED_NOTE = (
    "⚠️ From an email that could not be verified: confirm the IBAN with the supplier by phone "
    "before paying."
)


def mail_card(m, company, known: str | None) -> str:  # noqa: ANN001
    auth = {
        "pass": "✅ verified sender (SPF/DKIM)",
        "fail": "❌ <b>failed SPF/DKIM checks</b> — possibly forged, be careful",
    }.get(m.auth, "⚠️ sender not verified")
    lines = [
        f"📧 <b>Invoice by email</b> to <b>{escape(company.code)}</b>",
        f"From: {escape(m.sender or '?')} · {auth}",
        f"Known as: <b>{escape(known)}</b>" if known else "Unknown sender",
    ]
    if m.subject:
        lines.append(f"Subject: {escape(m.subject[:150])}")
    lines.append("Files: " + ", ".join(escape(f["name"]) for f in m.attachments))
    if m.status.value == "FAILED" and m.detail:
        lines.append(f"Last try: {escape(m.detail[:200])}")
    return "\n".join(lines)[:1000]


# --- importing past invoices -------------------------------------------------------------


def import_card(company, data: dict, mismatch: bool, exists: bool) -> str:  # noqa: ANN001
    def v(key: str) -> str:
        return escape(data.get(key) or "—")

    lines = [
        f"📥 <b>Import as a past invoice of {escape(company.code)}</b>",
        f"Number: <b>{v('number')}</b> · issued {v('issue_date')} · due {v('due_date')}",
        f"Client: <b>{v('client_name')}</b> (ID {v('client_number')})",
        f"Total: <b>{v('total')} {v('currency')}</b>",
        "It becomes a sent invoice with this file as its PDF; payments already in the bank "
        "with its number are matched.",
    ]
    if mismatch:
        lines.append(f"⚠️ The document names <b>{v('issuer_name')}</b> as the issuer.")
    if exists:
        lines.append(f"⚠️ {escape(company.code)} already has invoice {v('number')}.")
    return "\n".join(lines)


def imported(inv, company, next_number: str | None, matched: list) -> str:  # noqa: ANN001
    text = (
        f"✅ Imported invoice <b>{escape(inv.number)}</b> of {escape(company.code)} "
        f"({fmt_money(inv.amount_gross, inv.currency)})."
    )
    if next_number:
        text += (
            f"\nThe next new invoice of {escape(company.code)} gets number <b>{next_number}</b>."
        )
    if matched:
        text += (
            f"\n💰 {len(matched)} payment(s) with its number found in the bank: paid "
            f"{fmt_money(inv.paid, inv.currency)}"
            + (
                " — <b>fully paid</b>."
                if inv.status.value == "PAID"
                else f", <b>{fmt_money(inv.remaining, inv.currency)} still due</b>."
            )
        )
    else:
        text += "\nNo payment with its number in the bank yet; Finance shows what is still owed."
    return text


# --- team invites --------------------------------------------------------------------------

INVITE_INVALID = "This invite link is not valid any more (used or expired). Ask for a new one."


def invite_welcome(name: str, role: str) -> str:
    return (
        f"Welcome, {escape(name)}! You are on the team as <b>{escape(role)}</b>.\n"
        "Send /help to see what I can do."
    )


# --- learning from the previous invoice to the same client --------------------------------
BTN_SAME_NO_FEE = "Same wording and terms, no fee"
BTN_SAME_TERMS = "Same wording, terms and note"
BTN_KEEP = "Keep it as it is"


def reading_previous(number: str | None) -> str:
    return f"🔎 Reading your last invoice to this client ({number}) to follow its format…"


def btn_fee_on_top(pct, total) -> str:  # noqa: ANN001
    return f"+ {pct}% fee → {total:,.2f}"


def btn_fee_included(pct, amount) -> str:  # noqa: ANN001
    return f"{amount:,.2f} including the {pct}% fee"


def learned_header(number: str) -> str:
    return f"✏️ Updated like {number}"


def numbering_warning(code: str, latest: str, would_be: str, should_be: str) -> str:
    return (
        f"Numbering: {code}'s latest invoice is {latest}, but this one would get {would_be}. "
        f"Press “Continue {should_be}” below before approving."
    )


def btn_continue_numbering(example: str) -> str:
    return f"🔢 Continue {example}"


def filled_from_history(labels: str, source: str | None) -> str:
    where = f"invoice {source}" if source and source != "the address" else (source or "history")
    return f"📋 Took {labels} from {where}."


BTN_ONE_LINE = "One line, same terms and note"


def btn_split(n: int) -> str:
    return f"Same {n} lines, split pro rata"
