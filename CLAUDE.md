# Project: Invoice & Payment Flow Bot (MVP)

Telegram bot + backend that automates an invoicing and payment cycle between related companies (X, Z, G), using the Paynetics read-only API for money movement detection. **Goal of this phase: a fast, testable prototype that shows how far we can get with what exists today.**

Docs for the bank API: `docs/openapi-paynetics.yaml` (read it before writing the Paynetics client; do not guess schemas).

Language: **everything is in English** — code, comments, commit messages, Telegram messages, invoice PDFs and emails. (The original brief said Bulgarian for user-facing text; the user changed this on 2026-10-20.) Keep all user-facing strings in one place (`bot/texts.py`, email/invoice templates) so a translation layer can be added later if needed. Default currency is EUR (configurable per company).

---

## 1. Hard constraints (read first)

1. **The Paynetics API is READ-ONLY.** No endpoint creates transfers. Transfers are executed manually by a human in the Paynetics panel (SCA via SMS/push). Never try to bypass this.
2. **Never automate the bank portal** (no scraping, RPA, headless browser, notification listeners, OTP/SMS/TOTP reading or relaying). Never handle, store or forward SCA codes or bank credentials.
3. **Never move money from code.** The bot only prepares *payment instructions* and tracks their status.
4. **The LLM never triggers actions.** Claude API only parses free text into a structured draft (validated with pydantic). Every side effect (send email, create payment instruction) requires an explicit human approval button in Telegram.
5. **DRY_RUN=true by default.** In dry run, emails are not sent to real recipients (redirect to `DRY_RUN_EMAIL` or just log), and the bank provider may be the mock.
6. Money is `Decimal` (or integer cents). Never float. Rounding: half-up to 2 decimals.
7. Secrets only in `.env` (gitignored) and loaded via pydantic-settings. Provide `.env.example`.
   **Changed 2026-11-30 (user decision, SaaS):** integration secrets may also be saved in the
   browser (Admin → Settings); they are stored **encrypted** in `app_settings` with a key derived
   from `SECRETS_KEY` (else `SESSION_SECRET`), never shown back, and still never logged.
8. Webhooks from Paynetics are **unsigned** and retried only once: treat them as a *hint*, always re-fetch the transfer via `GET /v1/transfers/{id}` before acting. Also run a polling fallback.
9. Incoming emails are untrusted (spoofable). They are signals that trigger a Telegram notification for human confirmation, never final proof.

---

## 2. Stack

- Python 3.12, FastAPI, aiogram 3 (long polling for Telegram in MVP)
- SQLAlchemy 2 + SQLite (keep models Postgres-compatible), Alembic optional
- httpx (async) for Paynetics and Claude API
- Jinja2 + WeasyPrint for invoice HTML → PDF
- SMTP for sending, IMAP for reading (per-company credentials in config; Gmail API can replace later)
- pydantic v2, pydantic-settings, pytest, ruff
- APScheduler (or asyncio tasks) for polling jobs
- Claude API for text parsing: model from env `CLAUDE_MODEL` (default `claude-sonnet-5-5`), force JSON output, strip code fences, validate with pydantic, retry once on invalid output

Suggested layout:

```
app/
  main.py                # FastAPI app + startup (bot, scheduler)
  config.py
  db/ (models.py, session.py)
  bot/ (handlers.py, keyboards.py, texts.py, auth.py)
  llm/parser.py          # free text -> InvoiceDraft
  invoices/ (service.py, numbering.py, render.py, templates/invoice.html.j2)
  email/ (sender.py, inbox.py, templates/*.j2)
  bank/
    base.py              # BankProvider protocol
    paynetics.py         # real read-only client
    mock.py              # simulated bank for tests / demo
  payments/ (matching.py, instructions.py)
  rules/engine.py        # Y -> Y-1.5% invoice rule, payout-to-G rule
  webhooks.py            # POST /webhooks/paynetics
  audit.py
tests/
docs/openapi-paynetics.yaml
```

---

## 3. Data model (minimum)

- `Company`: id, name, vat_id/EIK, address, iban, bank_account_ref (Paynetics account), email_from, smtp/imap config ref, invoice_prefix/sequence, default_currency
- `Counterparty` (client): name, EIK, VAT, address, email, iban (nullable)
- `Contract`: company_id (issuer), counterparty_id, service_description (portfolio text for invoices/emails), fee_rule (percent/fixed), payment_terms_days
- `Invoice`: number, issuer_id, client (counterparty or company), amount_net, vat_rate, amount_gross, currency, issue_date, due_date, status (`DRAFT → APPROVED → SENT → PAID | CANCELLED`), pdf_path, source (`manual`/`rule`), related_payment_id
- `BankTransfer` (cached from bank): external_id, direction, status, amount, currency, payer/beneficiary name + IBAN, reason/reference, booked_at, raw_json
- `PaymentMatch`: transfer_id, invoice_id, confidence (`HIGH/MEDIUM/LOW`), method, confirmed_by_user
- `PaymentInstruction`: id, from_company, to_iban, to_name, amount, currency, reference, linked_invoice_id / linked_rule, status (`PROPOSED → APPROVED → AWAITING_BANK → EXECUTED | CANCELLED`), matched_transfer_id
- `Rule`: type (`INVOICE_ON_RECEIPT`, `PAYOUT_ON_RECEIPT`), trigger_company, target_company, params JSON (percent, fixed, remainder), enabled
- `AuditLog`: ts, actor (telegram user id / system), action, entity, payload JSON
- `AllowedUser`: telegram_id, role (`operator`/`approver`), companies allowed

---

## 4. Bank provider abstraction

```python
class BankProvider(Protocol):
    async def get_balance(self, account: str) -> Balance: ...
    async def list_transfers(self, since: datetime, direction: str | None = None) -> list[BankTransfer]: ...
    async def get_transfer(self, transfer_id: str) -> BankTransfer: ...
    async def get_statement(self, account: str, date_from, date_to) -> list[BankTransfer]: ...
    # Not supported by Paynetics today:
    async def create_transfer(self, instr: PaymentInstruction) -> None:
        raise NotSupported  # -> falls back to ManualExecution (Telegram card)
```

- `PayneticsProvider`: base URL `https://api.paynetics.online/v1`, headers `Access-Token` and `Secret-Key`. Implement from the OpenAPI file: `/profile`, `/accounts/{account}`, `/transfers`, `/transfers/{transferId}`, `/statements/{account}/`. Respect real parameter names/enums from the spec. Handle 401, 429/5xx with backoff.
- **Facts from the spec (v1.2.0) that differ from what the brief assumed** — code to these, not to the brief:
  - `GET /v1/transfers` has no "since"/date-range or account filter. Query params are only `type` (`all|incoming|outgoing|internal`), `status` (`all|new|pending|processed|canceled|reversed`), `date` (a single day, `YYYY-MM-DD`), `amount`, `page`. So `list_transfers(since=...)` must iterate day by day and page by page. It returns transfers for every account the token can see.
  - List response: `{"data": {"status", "transfers": [...], "pagination": {...}}}`. Empty result comes back as **HTTP 404** `{"message": "No account found"}` / "No transfers found" — treat as empty, not as an error.
  - Detail response: `{"status": "success", "transfer-details": [ {transfer} ]}` (array, one element).
  - Transfer fields: `transferId, transferType, payer, payerAccount, beneficiary, beneficiaryAccount, amount (string), currency, paymentDetails, transferStatus, created, updated`. There is no separate IBAN or reference field: `*Account` may be an internal account number (`41411111111`) or an IBAN; `paymentDetails` is the payment reason/reference. The `created`/`updated` format is undocumented — confirm from a real response before relying on it.
  - Balance: `GET /v1/accounts/{account}` → `data.account {accountNumber, accountName, currency, balance, availableBalance, freezeStatus}` (amounts are strings).
  - Statements: `GET /v1/statements/{account}/?dateStart&dateEnd&page` (range ≤ 1 year) → `statements[] {debit, credit, currency, paymentDetails, accountHolder, accountNumber, transferId, orderDate, processedDate}` + `totals`.
  - Errors: 400, 401 (no reason in body), 403, 404, 502. 429 is not documented — still back off on 429/5xx.
  - Webhook `POST` body: `{payer, amount, currency, transferId, beneficiary, payerAccount, transferStatus, beneficiaryAccount}`, unsigned, retried once.
  - Ignore `/v1/register*`, `/v1/cards*` (returns card PAN/CVV — never call it), `/v1/rates`.
- `MockBankProvider`: in-memory/SQLite, plus Telegram dev command `/dev_simulate_incoming <company> <amount> <payer> [reference]` and `/dev_simulate_outgoing ...` to run the full flow with no bank.
- Select with `BANK_PROVIDER=mock|paynetics`.

When the bank later adds "transfer waiting for confirmation" via API, only `create_transfer` needs to be implemented; the rest of the flow stays.

---

## 5. Flows to implement

### Flow A: Issue invoice (manual command)
1. Operator writes, e.g. "Issue an invoice to Client Ltd for 1200 EUR from Company Z, service: consulting services".
2. `llm/parser.py` returns `InvoiceDraft` (issuer, client, amount, vat?, description, currency, due date). If a field is ambiguous or unknown (company not found), ask the operator in Telegram with buttons rather than guessing.
3. Bot renders PDF from the approved template and sends it back with buttons **[Approve] [Edit] [Reject]**.
4. On approve → status APPROVED; then bot asks "Send it now?" **[Send] [Not now]**.
5. On send → email from the issuer's mailbox with English subject/body templates, PDF attached; status SENT. Audit log everything.

### Flow B: Incoming payment detection
1. Poll `list_transfers` (incoming, last N hours) every `POLL_INTERVAL_SECONDS` (default 120) and handle `/webhooks/paynetics` as a hint (then refetch).
2. Matching order: invoice number found in reason → exact amount + payer IBAN/name vs client → exact amount among open invoices of that issuer → ambiguous.
3. HIGH confidence: mark invoice PAID and notify "Received X from Y for invoice N". MEDIUM/LOW: ask in Telegram to choose the invoice or mark as unmatched.
4. Idempotent: the same transfer is never processed twice.

### Flow C: Rule "X receives Y → Z invoices X for Y − 1.5%"
1. After an incoming payment to company X is confirmed, check enabled `INVOICE_ON_RECEIPT` rules.
2. Compute `amount = Y * (1 - percent)` (percent configurable, default 1.5%), create a DRAFT invoice from Z to X using the `Contract` service description, and send it for approval (same buttons as Flow A).
3. After approval, Z sends it by email to X.

### Flow D: X receives Z's invoice → payment instruction
1. IMAP poll on X's mailbox. If an email with an invoice (PDF) from Z's known address arrives, notify in Telegram: "Invoice received from Z for N". Extract amount/number with the LLM parser (validate against the invoice Z issued if it exists in our DB).
2. Operator confirms **[Confirm invoice]**.
3. Bot creates a `PaymentInstruction` (X → Z): IBAN, amount, reference = invoice number. Telegram card shows all fields in copyable monospace plus a **[Approved internally]** button, then "Execute it in the Paynetics panel and confirm via SMS/push". Optional: export a CSV for panel import if supported.
4. Polling detects the outgoing transfer (match by IBAN + amount + reference) → instruction EXECUTED, notify. If not seen in `INSTRUCTION_TIMEOUT_HOURS`, remind.

### Flow E: Z receives payment → payout to account G
1. When Z's incoming payment from X is confirmed, check `PAYOUT_ON_RECEIPT` rules (params: percent / fixed / remainder, destination IBAN G, reference template).
2. Create a `PaymentInstruction` (Z → G), same manual flow as Flow D step 3–4.

### Telegram commands
`/start`, `/help`, `/companies`, `/invoices` (list by status), `/payments` (recent transfers + match status), `/instructions` (open payment instructions), `/rules`, `/balance <company>`, `/dev_*` (only in mock mode).

---

## 6. Invoice template and rules
- HTML/Jinja2 template in `invoices/templates/invoice.html.j2`, styled for A4, English labels (Invoice, Supplier, Customer, Company ID (EIK), VAT number, Description, Taxable amount, VAT, Total due, Bank account, Due date).
- Sequential numbering per issuer, 10 digits, no gaps (**verify requirements with the client's accountant; do not hardcode legal claims**). VAT rate configurable per company/contract; support "no VAT" with a configurable legal note.
- The client will provide the approved template later; keep the template swappable (path in config).

---

## 7. Safety, limits, audit
- Telegram whitelist (`AllowedUser`); ignore everyone else silently.
- Amount limits in config: `MAX_INVOICE_AMOUNT`, `MAX_PAYMENT_INSTRUCTION_AMOUNT`. Above the limit require a second approver.
- Every state change writes `AuditLog`.
- Idempotency keys for invoice sending and for processing bank transfers.
- Log without secrets. Redact IBANs partially in logs.
- Verify SPF/DKIM results in incoming email headers when present; otherwise mark "unverified".

---

## 8. Milestones (build in this order, each one runnable)

1. **M1 Skeleton + mock bank**: config, DB, Telegram bot with whitelist, `/dev_*` commands. *Done when:* bot starts, whitelisted user gets replies.
2. **M2 Invoices**: parser, template, PDF, approve buttons, send via SMTP (dry run). *Done when:* the Flow A text command produces a PDF for approval and a logged email.
3. **M3 Paynetics read-only**: real provider, `/balance`, polling, transfer cache, matching, webhook hint endpoint. *Done when:* `/payments` shows real or mock transfers and a simulated incoming payment flips an invoice to PAID.
4. **M4 Rules**: Flow C (Y − 1.5%) with contract descriptions. *Done when:* a simulated payment to X generates a draft invoice from Z for the right amount.
5. **M5 Inbox + payment instructions**: Flows D and E, outgoing-transfer detection. *Done when:* the full cycle X → Z → G runs end to end in mock mode, and against the real Paynetics API for detection with manual execution.
6. **M6 Hardening**: limits, reminders, audit export, README with run instructions.

Write pytest tests for: amount math (1.5% rounding), matching logic (HIGH/MEDIUM/LOW/ambiguous), idempotency, LLM output validation failures, instruction state machine, and an end-to-end mock scenario.

---

## 9. Assumptions and open questions (do not block on them; make configurable)
- Currency EUR; VAT handling per accountant.
- Which mailboxes (Gmail/Microsoft/other) → SMTP/IMAP first.
- Invoice template and contract/portfolio texts will be provided by the client.
- Whether the Paynetics panel supports payment file import or deep links (asked the bank); until known, use copyable cards.
- Related-party invoicing between X, Z, G needs accountant sign-off for real use.

## 10. When starting
1. Read `docs/openapi-paynetics.yaml`.
2. Plan briefly, then build M1 and M2 first and show how to run them.
3. Ask me before adding anything not in this brief, and before touching real credentials or sending real emails.

## 10b. Product decisions made after the brief (2026-10-20)
- **Company profiles and invoice templates are managed in a web admin panel** (`/admin`, FastAPI +
  Jinja2, password from `ADMIN_PASSWORD`, signed session cookie, CSRF on every POST). Profiles hold
  everything printed on invoices; each company has several bank accounts (picked by invoice
  currency, one default per currency) and several templates (base layout + options JSON, one
  default). Template options are validated by `invoices/options.py::TemplateOptions`.
- Invoices have line items (`InvoiceLine`), not just a single amount. Note presets
  (`NotePreset`) are reusable invoice notes.
- **Client invoice requests:** a client can request an invoice through a public link/form
  (choose which of our companies bills them, currency/account, lines). The request is received
  and approved **only internally** (Telegram, our agents). Telegram is internal-only.
- **Delivery to the client after approval:** when an agent approves in the bot, the invoice (PDF
  and/or a secure unguessable link) is sent to the client company together with a message,
  using the contact channels stored on the client's profile (email, Telegram chat id, others
  later). Respect DRY_RUN. Note: a bot can only message a Telegram user/group that has started
  the bot or added it. Agents can also just send the link/PDF themselves.

## 10b2. M2 implementation notes
- Invoice numbers are assigned only in `invoices/service.py::approve` (atomic UPDATE…RETURNING,
  per-issuer asyncio lock, commit/rollback inside), so rejected drafts or failed PDF renders never
  leave gaps. Approval freezes issuer/client/bank/template data into `Invoice.snapshot`; issued
  PDFs are stored under `UPLOADS_DIR/invoices/<code>/` and served by `/i/<public_token>`.
- Claude (`llm/parser.py`) uses the official `anthropic` SDK with structured output
  (`output_config.format` json_schema, amounts as strings), effort `low`, server-side
  `fallbacks: "default"`; it only returns a draft. Issuer/client are resolved in our code; when
  unclear the bot asks with buttons.
- PDF: WeasyPrint 70 (needs Pango). It is imported lazily; `/health` → `pdf` shows whether the
  engine works on the host. Only `file://` and Google Fonts may be fetched (fonts cached).
- Delivery (`delivery/service.py`) honours DRY_RUN (email → DRY_RUN_EMAIL or log; Telegram →
  the operator with a `[DRY RUN]` prefix) and records every attempt in `InvoiceDelivery`.

## 10b3. M3 implementation notes
- Each company has its own Paynetics account and token: `PAYNETICS_<CODE>_ACCESS_TOKEN` /
  `_SECRET_KEY` (Settings.paynetics_credentials()). One `PayneticsClient` per company inside
  `PayneticsProvider`. A transfer between two of our companies appears in both accounts, so
  `BankTransfer.external_id` is `"<CODE>:<transferId>"` for Paynetics (one row per company's view).
- `payments/sync.py` is the single path for polling, webhook (always re-fetch) and
  `/dev_simulate_*`; guarded by a lock; idempotent via `processed_at` + one `PaymentMatch` per
  transfer. Only HIGH matches are applied automatically.
- Verified against the live API: invalid keys → `401 {"message":"Unauthenticated."}`. Still
  unverified until real keys: the `created`/`updated` format and the exact `transferType` values
  (parser is defensive and infers direction from our account numbers).

## 10b4. M4 implementation notes
- `rules/engine.py::run_receipt_rules` runs inside `payments/sync.process_transfer` the first time
  an incoming transfer to the trigger company is processed. It only creates a DRAFT (source
  `rule`) from target → trigger company; the client profile for our own company comes from
  `companies.counterparty_for_company`. `RuleRun` (unique rule+transfer) makes it fire once and
  records skipped/failed runs. Payments from our own companies are skipped unless the rule's
  `include_internal` is set (prevents X → Z → G loops). Rule params live in `Rule.params`
  (`percent`, `contract_id`, `include_internal`); the invoice line is `Contract.service_description`.
- Amounts with VAT: rule drafts use `include_vat=True`, so the gross equals Y − p%; with a
  non-zero VAT rate the gross can differ by 0.01 because VAT is rounded on the net.

## 10b5. Required data before an invoice exists (user requirement, 2026-10-21)
- No draft is created and nothing can be approved unless the issuer has legal name, company
  number, street address, city, country and a bank account in the invoice currency, and the
  client has full legal name, company number, street address, city and country
  (`invoices/completeness.py`; `service.approve` re-checks). Missing client data is collected in
  the chat (Flow.collecting: text, photo or PDF → `parser.extract_party`); missing issuer data
  must be fixed in the admin panel.
- A client typed by a short name/abbreviation is never trusted as the legal name: a new client
  without an extracted legal name gets "full legal name" asked first.
- Our own companies can be clients (by code, e.g. "NSOL", or name) via
  `companies.counterparty_for_company`; the parser gets all our companies and known clients.
- Telegram photos and documents (JPEG/PNG/WebP/GIF/PDF, ≤ 10 MB) are passed to Claude as
  image/document blocks; effort is `medium` when attachments are present.

## 10b6. Documents and payment instructions (2026-10-22)
- A photo/PDF without a caption opens a menu (`bot/documents_flow.py`); with a caption the draft
  parser's `intent` (`invoice|pay|client|company|other`) routes it. `parser.read_document` returns
  `DocumentRead` (issuer, recipient, IBAN/BIC, number, dates, total, reference).
- "Create/update our company" always shows a proposal and needs Confirm; updates fill blanks
  only. "Save as client" never touches our companies.
- Payment instructions (`payments/instructions.py`): PROPOSED → AWAITING_BANK (approver,
  "approved internally") → EXECUTED (outgoing transfer matched in `sync.process_transfer`:
  same payer company, currency and amount, plus beneficiary IBAN or reference) | CANCELLED.
  Supplier documents are stored under `UPLOADS_DIR/documents/`. Nothing moves money.
- Admin "Test connection" shows the server's outbound IP (what Paynetics allow-lists).

## 10b7. Flow E payout rules (2026-10-22)
- `PAYOUT_ON_RECEIPT` (`rules/engine.py::run_payout_rules`, called from `sync.process_transfer`
  after receipt rules): params `mode` (`percent|fixed|remainder`), `value`, optional external
  `iban`/`name` (otherwise the target company's default account in the currency),
  `reference_template` (`{date} {payer} {amount} {currency} {reference}`), optional
  `from_company_id` (only payments from that company). It only *proposes* a
  `PaymentInstruction` (`instructions.propose_payout`, limit-checked); `RuleRun.instruction_id`
  records it. Approval and execution follow the normal instruction flow; nothing moves money.
- `tests/test_payout.py::test_full_cycle_x_z_g` is the M5 end-to-end check in mock mode.

## 10b8. M6 hardening (2026-10-22)
- Amount limits never block a draft or instruction. Above `MAX_INVOICE_AMOUNT` /
  `MAX_PAYMENT_INSTRUCTION_AMOUNT`, `service.approve` / `instructions.approve` record the
  first approval (`first_approved_by/at`, no number assigned) and require a different approver
  for the second; `bot/approvals.ask_second_approver` sends the item to the other approvers of
  that company. Editing a draft clears a pending first approval.
- `app/reminders.py` (task started in `main.lifespan`): overdue APPROVED/SENT invoices and
  AWAITING_BANK instructions older than `INSTRUCTION_TIMEOUT_HOURS`; `reminded_at` limits
  repeats to `REMINDER_REPEAT_HOURS`.
- Admin: **Team** (`/admin/team`, the `AllowedUser` whitelist; read on every update, so changes
  apply at once; `BOOTSTRAP_APPROVER_IDS` are re-added on restart) and **Audit log**
  (`/admin/audit`, `/admin/audit.csv` with formula-injection-safe cells).

## 10b9. Credit notes (2026-10-22)
- `Invoice.kind` = `invoice|credit_note`, `credited_invoice_id` (plain int). `/credit <number>
  [reason]` → `service.create_credit_note` (full amount, negated lines, DRAFT); approval numbers
  it in the same series, reuses the original's frozen parties and sets the original CANCELLED
  (PAID stays PAID). Credit notes are never matched to incoming payments, can't be edited, and
  render as "CREDIT NOTE" with a "To invoice" row and no payment block.
- Bot edit mode ends when its draft is approved/rejected, or on the next message if it is no
  longer a draft; `/cancel` and `/stop` always leave it.

## 10b10. Client invoice requests (2026-10-22)
- `Counterparty.request_token` (secret, rotatable) → public `/r/<token>` form (`app/public.py`,
  `public_templates/request.html`; noindex, no-referrer). `invoices/requests.py` validates
  (≤ 20 lines, positive numbers, only companies in `request_companies` or all with a bank
  account in the currency, ≤ 5 NEW per client) and stores an `InvoiceRequest`. Nothing is
  drafted automatically: `bot/requests_flow.py` notifies the company's users with
  Create draft / Decline (`to_draft` re-checks issuer and client completeness).

## 10b11. Finance, partial payments, suggestions, /report (2026-10-23)
- `Invoice.amount_paid` (nullable; migration backfills PAID = gross). `Invoice.paid`,
  `.remaining`, `.partially_paid` are the only way to read it. "Partly paid" is derived: the
  invoice stays APPROVED/SENT until `sync.mark_paid` brings the remainder to 0 (then PAID;
  negative remainder = overpaid). Matching compares with `remaining`; invoice number in the
  reason + amount below the remainder is a HIGH partial match, above it is MEDIUM.
- `app/reports.py` (read-only figures) feeds Admin → Finance and `/report`; `app/suggestions.py`
  proposes links (score ≥ 3: number in reason 3, amount = remainder 2, payer 2, within 2% 1),
  2–3 payments adding up to a remainder, small remainders (≤ max(1.00, 0.5%)) and payables due
  in 7 days. Actions are human clicks: `sync.link_transfer`, `sync.close_remainder` (audited).
- `payments/history.load_history` (Finance → Load bank history, background task, ≤ 366 days)
  stores old transfers marked processed without matching/rules/notifications; the polling
  window is left to the poller.
- Weekly digest: `reminders.maybe_weekly_digest` (once per ISO week, claimed via AuditLog
  `digest.sent`) → `bot/report_flow.send_weekly_digest` to approvers.

## 10b12. Supplier invoices by email (Flow D, 2026-10-23)
- Mailboxes come only from env: `IMAP_<CODE>_HOST/_USER/_PASSWORD[/_PORT/_FOLDER]`
  (`Settings.imap_mailboxes()`); the mailbox belongs to that company (it is the payer).
- `inbox/mail.py`: IMAP opened read-only (EXAMINE, `BODY.PEEK[]`), new UIDs after the last
  stored one per UIDVALIDITY (first run: `IMAP_LOOKBACK_DAYS`), ≤ 50 per run, ≤ 25 MB per email;
  attachments: PDF (must start with `%PDF`) or attached images ≥ 20 KB (inline/signature images
  skipped), ≤ 10 MB, ≤ 5. SPF/DKIM/DMARC verdict only from the **topmost**
  Authentication-Results header.
- `inbox/service.py` stores each email once (`InboxMessage`, unique mailbox+uidvalidity+uid) and
  `bot/inbox_flow.py` sends the notice. Claude reads the files only after "Read & prepare
  payment"; the result is a PROPOSED instruction via `instructions.create_from_document`
  (unverified email → IBAN warning in the note). Tests run against `tests/fake_imap.py`.

## 10b13. Deleting, importing past invoices, reconciliation (2026-11-26)
- `invoices/cleanup.py`: `delete_invoice` (typed confirmation in the admin) unlinks
  PaymentMatch (method "unlinked …"), requests, rule runs and instructions, removes lines,
  deliveries and the PDF, restores the original when a credit note is deleted, refuses while a
  credit note exists, and steps `invoice_next_number` back only for the latest number.
  `clear_company` (Danger zone) deletes all of a company's invoices and sets the next number.
- `invoices/importer.py` + `InvoiceImport` (Admin → Invoices → Import, background reading via
  `app.state.parser`; Telegram document menu "import", approvers only): SENT invoice,
  `source=import`, one line "As per the original invoice" with the printed total and VAT 0 (the
  original PDF is the legal document; photos are converted to a one-page PDF), client found by
  EIK/name or created, numbering moved past the highest imported number of the series.
- `payments/reconcile.auto_reconcile` links only certain matches (invoice number in the reason,
  amount ≤ remainder); run after imports and after `load_history`. `sync.dismiss_transfer`
  ("not an invoice" in Finance). Reminders: > 3 overdue invoices of one company → one summary;
  unlinked receipts older than a day → one nudge per company per day (AuditLog
  `chase.unlinked`, stamped with the run time).

## 10b14. Client accounts, oldest first (user decision, 2026-11-28)
- Payments are applied per account (issuer, client, currency) from the oldest invoice forward
  (`payments/accounts.recompute_account` is the only writer of `Invoice.amount_paid`); the
  invoice a PaymentMatch points at only says which account the payment belongs to. Unpaid
  differences sit on the latest invoices; leftover money is overpaid on the latest one.
  `Invoice.amount_adjusted` = settled without a payment (closed remainder, legacy PAID; the
  migration backfills it) and is kept by every recalculation.
- `sync.mark_paid` / `link_transfer(move=True)` / `unlink_transfer` / `close_remainder` all
  recalculate the affected accounts. A reason quoting an invoice the account already counts as
  paid still identifies the client (`sync._paid_by_number`, `reconcile.auto_reconcile`).
- Admin: `/admin/finance/transfer/<id>` (tie / move / unlink / not an invoice),
  `/admin/finance/account?issuer&client&currency`, "Apply oldest first to all clients".
- Fixed: Paynetics `GET /accounts/{account}` returns `data` as a list in production.
- Startup applies oldest-first once (`accounts.ensure_initialized`, AuditLog
  `accounts.initialized`).
- Bank history is fetched one day at a time (`provider.transfers_on_day(day, companies)`); every
  finished day is stored in `BankDay` **per company** (a company connected later still gets its
  own history), so loads resume after restarts and never repeat a day.
  `history.history_forever` (every `HISTORY_CHECK_SECONDS`, `HISTORY_AUTO`) keeps it covering a
  week before the oldest issued invoice (≤ 1 year); days inside the polling window are left to
  the poller.
- A payment whose payer is exactly one client of the company (name or IBAN) goes to that
  client's account automatically, live (`sync.account_by_payer` in `_match`) and in
  `auto_reconcile`; the quoted invoice is kept when it belongs to the same client.
- `IgnoredPayer` (per company, normalised name): "Not an invoice → always for this payer";
  `sync._match` files their payments silently as dismissed; refused for payers that are clients
  with invoices.

## 10b15. SaaS stage 1: settings in the browser, accounts, invites (2026-11-30)
- Product name **Ledgerhand** (app.ledgerhand.si). Each customer gets their **own instance**
  (own Render service, database, subdomain), created from our console (stage 4); a website form
  reaches us, we activate.
- `app/settings_store.py` + `AppSetting`: GLOBAL specs (bot token, Claude key/model, bank
  provider, dry run, limits, public URL, timezone, weekly digest) and per-company
  `paynetics.<CODE>.*` / `imap.<CODE>.*`; saved values win over the environment
  (`Settings.set_ui_values`). `app/secrets.py` encrypts (Fernet). **Never change
  SESSION_SECRET/SECRETS_KEY after secrets are saved** (they become unreadable → re-enter them).
- `app/runtime.py::Runtime` owns the bot, bank provider and background tasks; Admin → Settings
  calls `runtime.restart()` so changes apply without a server restart.
- Admin sign-in: personal `AdminUser` accounts (scrypt), optional TOTP 2FA (`admin/users.py`,
  RFC 6238), roles owner/admin (owners: Users, Settings), 5 failures → 15 min lock per IP,
  audit actor `admin:<email>` (`auth.actor()`). The first owner is created at `/admin/setup`
  with `SETUP_TOKEN` (new installations) or the old `ADMIN_PASSWORD` (existing ones); the shared
  password then stops working.
- Team invites (`app/invites.py`, `TeamInvite`): one-time `t.me/<bot>?start=inv_<code>` links,
  7 days; `bot/auth.WhitelistMiddleware` lets only that `/start` through for strangers.
- Home shows a "Getting started" checklist until setup is complete.

## 10b16. SaaS stage 2: design, Home, search, clients (2026-11-30)
- Admin design system in `admin/static/admin.css` (tokens on `:root`, dark via
  `prefers-color-scheme` or the theme toggle → `data-theme`), `admin/static/admin.js` (⌘K / Ctrl+K /
  "/" palette over `/admin/search`, mobile menu, `<dialog>` drawers/modals via `data-open`,
  typed confirmations via `data-confirm-text`, clickable `tr[data-href]`). Assets are cache-busted
  with `ASSET_V`. Tables with `stack-sm` become cards on phones.
- `/admin` is Home (`admin/home.py`: checklist, money per currency, "Needs attention", recent
  activity); the companies list moved to `/admin/companies`.
- `app/clients.py`: `delete_client` only without issued invoices and contracts (drafts and
  requests go with it); `merge_clients` moves invoices/contracts/requests to the kept profile,
  fills its blanks and recalculates its accounts; `duplicates` = same EIK or normalised name.
- Client page `/admin/clients/<id>` (`admin/client_pages.py`, `client.html`): accounts, invoices,
  payments, edit drawer, archive / merge / delete, and the statement of account
  (`app/statement.py`, `/admin/clients/<id>/statement?issuer&currency&from&to[&format=pdf]`).

## 10b17. SaaS stage 3: operations (2026-11-30)
- Backups (`app/backups.py`): SQLite online-backup copy, gzipped, in `BACKUP_DIR` (default
  `backups/` next to the database, i.e. on the persistent disk), one a day (`backup_forever`),
  `BACKUP_KEEP` kept; owners download / create them at `/admin/backups` (names only from the
  listing, never a path from the request).
- Bank alarm (`app/bank/health.py`): per-company health from `PayneticsProvider.list_transfers`
  (one company's failing keys no longer hide the others); after 3 failures in a row approvers
  get one Telegram alarm, and one "works again" message. Shown on Home → Connections.
- Accountant package (`app/exports.py`, `/admin/export`): ZIP per month (and company) with the
  issued PDFs and `invoices.csv`, `bank.csv`, `payments-to-make.csv` (UTF-8 BOM, formulas
  neutralised).
- Payments to make (`/admin/payables`): payment instructions by status, supplier document,
  cancel. Approval still in Telegram.
- Invoices in the browser (`admin/work_pages.py`): `/admin/invoices/new`, `/<id>` (detail with
  PDF), `/<id>/edit` (drafts), `/<id>/request-approval` sends the draft to the issuer's approvers
  in Telegram (approval is never done in the browser).
- Recurring invoices (`RecurringInvoice`, `app/invoices/recurring.py`, `/admin/recurring`):
  monthly / quarterly / half-yearly / yearly; on the date a DRAFT is created (`{month}`,
  `{year}`, `{period}` filled in) and sent to approvers; missed dates create one draft, not many.
- Admin tables: never make a `<td>` itself `display:flex` (wrap buttons in `.row-actions`);
  filters use `.filterbar` + `.seg`; every `table.list` has `stack-sm` for phones.

## 10b18. SaaS stage 4: our console (2026-11-30)
- Admin → Customers (`admin/console_pages.py`, owners only, only where `CONSOLE_ENABLED` is
  true, the default; every instance it creates gets `CONSOLE_ENABLED=false`).
- Config in `app_settings` under `console.*` (Render API key encrypted; workspace id filled in
  from `GET /owners` when there is one; repo, branch, region, plan, base domain with defaults).
- `console/render_api.py` (Render API v1, verified against api-docs.render.com: `POST
  /services` → 201 `{service, deployId}`, `POST /services/{id}/custom-domains` → 201 list,
  `GET /services/{id}` (`suspended`), `/suspend` `/resume` → 202). `console/provision.py`
  creates `ledgerhand-<slug>` (python, starter, 1 GB disk at /var/data, SESSION_SECRET and
  SECRETS_KEY generated by Render, a random SETUP_TOKEN, dry run, mock bank, PUBLIC_BASE_URL),
  adds `<slug>.<base domain>`, stores a `Tenant` (setup code encrypted until "forget").
  Status = Render service state + the instance's `/health`. DNS is a CNAME in Hostinger
  (the page shows name and target). Tests mock Render with `app.state.render_transport`.

## 10b19. Note presets in use (2026-12-01)
- Web invoice and recurring forms: "+ Add a saved note…" appends a preset to the notes (filtered
  to the chosen company + global ones). Telegram drafts have a 📝 Note button (`Inv` action
  `nt` → `NoteP` picker; preset 0 = remove); `svc.add_note` never adds the same text twice and
  `svc.set_note` (drafts only) clears a pending first approval.

## 10b20. Brand (2026-12-01, from the website's brand kit)
- Same look as ledgerhand.si: teal accent `#0B6B63` (dark theme `#5CC8B8` with dark text on
  it, `--on-accent`), neutral greys, status colours ok/warn/err, Inter self-hosted
  (`admin/static/brand/inter-var-latin.woff2`, OFL), 12 px cards, 8 px inputs, pill buttons,
  44 px touch targets on touch screens. Tokens live only on `:root` in `admin.css`.
- Logo mark: inline SVG `.brand-mark` (rect = `--accent`, tick = `--on-accent`); favicons and
  the 512 px bot avatar are in `admin/static/brand/`; `/favicon.ico` serves the 32 px PNG.
  Don't recolour or redraw the mark.

## 10b21. Numbering series, our company as client, learning from the last invoice (2026-12-03)
- `invoices/numbering.py`: number = `invoice_prefix` (may contain `{year}`) + `invoice_number_digits`
  zero-padded (None = 10); with `{year}` the count restarts at 1 when `invoice_number_year`
  changes (in `service._approve`). Imports take over the series of the latest imported
  invoice automatically while the company has no invoices of its own (`auto_adopt`);
  otherwise the company page, Home and the Telegram draft show "Continue <next>"
  (`numbering.suggestion` / `apply`, audited). `service._approve` also runs `auto_adopt`, so
  after the company's own off-series invoices are deleted the next approval continues the
  imported series; the Telegram draft with the warning has a "🔢 Continue …" button (`Inv`
  action `nb`, approvers).
- `companies.counterparty_for_company` reuses an unlinked client with the company's EIK or
  legal name (e.g. created by imports) and links it; an empty linked duplicate is merged into
  it. The parser no longer gets company-linked clients as separate clients. Imports whose
  client EIK is one of our companies use that company's client profile.
- `invoices/learning.py`: after a one-line Telegram draft, the last issued invoice to the same
  issuer+client is studied (own invoices from their lines; imported ones by reading the PDF
  once with `parser.read_document`, now returning `lines`, `vat_rate`, `notes`,
  `payment_terms_days`; cached in `snapshot["original"]`). A % fee line is detected
  (`detect_fee`); the bot offers + fee on top / fee included / same wording / keep (`Learn`
  callback) and applies wording, VAT, terms and note with `update_draft`.
- Missing client details (except the legal name) are filled from the client's latest invoices
  before the bot asks (`learning.fill_client_from_history`: own invoices' snapshot customer,
  imported ones' PDF recipient read once and cached as `snapshot["original"]["recipient"]`,
  last resort the country written in the address); also when the reply to the question has
  no details ("take it from the last invoices"). Never overwrites filled fields.
- Splitting over the previous lines keeps their quantities (`learning.split_keeping_quantities`:
  unit prices scaled and rounded to whole units when ≥ 100, the difference spread with the
  fewest unit-price changes, cents of the total on a qty-1 line, else the largest line
  becomes 1 × its share). An edited draft whose lines repeat the previous ones in the same
  proportions (Claude's "like last time") is redone exactly by `learning.respread`.

- Invoice layout **trade** (`invoices/layouts/trade.html.j2`, 2026-12-04): the look of TPL's own
  invoices (name + INVOICE, bill-to with "<fee> %" and payment terms on the right, bordered
  lines with Subtotal/VAT/TOTAL DUE inside the table, payment details with reference
  "number / client", the note as an italic footer). The fee box comes from the `fee_info`
  filter (`learning.detect_fee`). Font option "Arial" uses Arimo (Google Fonts, metric-equal).

- Invoice layout **sheet** (`invoices/layouts/sheet.html.j2`, 2026-12-07): the look of NSOL's
  original invoices (blue INVOICE box with the subtitle, number/date box, Bill from / Bill to
  label rows, zebra lines with empty rows, two-tone TOTAL, payment + date/place of issue, the
  footer note or "Thank you for your business!" in a band; `_base` block `footer_note`).

- Updating the look of issued invoices (`invoices/restyle.py`, 2026-12-07): invoice page → Look →
  "Update look", company page → Templates → "Update all issued invoices". Only `layout`,
  `options` and `logo_path` in the snapshot change (parties, bank, lines, dates stay frozen); the
  previous PDF moves to `previous/<number>-<stamp>.pdf`; audited `invoice.restyled`. Drafts and
  imported invoices are refused. The admin PDF route sends `Cache-Control: no-store`.

## 10b22. Sending invoices by email (2026-12-04)
- Each company sends from its own SMTP account: browser (`smtp.<CODE>.*` in app_settings,
  password encrypted; Admin → Settings → Email → `/admin/email/<company_id>`, owners), env
  `SMTP_<CODE>_HOST/_PORT/_USER/_PASSWORD/_FROM/_SECURITY/_BCC`, or derived from the company's
  IMAP login for known providers (`config.KNOWN_SMTP`); the old global `SMTP_HOST` is the last
  fallback (`Settings.smtp_for`). Security ssl (465) / starttls (587) by port.
- From = account `from` or login (name = company legal name); Reply-To = company `email_from`;
  BCC to the account's copy address (not on dry runs). HTML + plain text + PDF
  (`delivery/messages.py`); subject/message per company (`email.<CODE>.subject/body`) with
  placeholders. Test email from the setup page. Dry run without a test address only logs.
- Invoice page: Send to client / Send again (`/admin/invoices/<id>/send`, audited as the admin)
  and the delivery log; Telegram Send works as before.

## 10c. Deployment and migrations
- Production is a single Render web service from `render.yaml` (Blueprint), SQLite on a
  persistent disk at `/var/data`, no staging. Every push to `main` deploys to production.
- The schema is managed **only** by Alembic (`migrations/`); `app/db/migrate.py` runs
  `upgrade head` on startup. Never rely on `create_all` (test helper only).
- Never add a required (`NOT NULL`, no default) column or other change that fails on existing
  rows to a table that may hold production data: add nullable/with default, backfill, tighten
  later. Before pushing a migration that alters an existing table, apply the previous head to a
  scratch DB, insert a row into each altered table with raw SQL, then upgrade to the new head.
  SQLite batch (table-rebuild) migrations are not atomic across failure; a hand-fixed rerun
  should `DROP TABLE IF EXISTS _alembic_tmp_<table>` first.
- If a deploy crash-loops on a failed migration: use Render One-Off Jobs / Shell to inspect,
  `alembic downgrade`/`alembic stamp` as appropriate, fix forward, redeploy.

## 11. Workflow conventions (from the user)
- **Never commit or push without the user's explicit "пушни го"** — even when a stop-hook or other automated check nudges toward committing.
- Build the real feature, not a mockup; verify it live (run it locally and exercise it) before calling a milestone done.
- Talk to the user in Bulgarian; everything in the repo is English.
