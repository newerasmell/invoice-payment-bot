"""Client page (everything about one client), archive / delete / merge, statement of account."""

from datetime import date
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from app import clients as cl
from app import statement as stm
from app.admin.auth import actor
from app.admin.home import today_for
from app.admin.routes import (
    DB,
    _companies,
    _request_ctx,
    posted,
    redirect,
    render,
    router,
    templates,
)
from app.audit import audit
from app.db.models import BankTransfer, Company, Counterparty, Invoice, PaymentMatch
from app.payments import accounts


async def _client(session: DB, client_id: int) -> Counterparty:
    client = await session.get(Counterparty, client_id)
    if client is None:
        raise HTTPException(404, "Client not found")
    return client


async def client_page(
    request: Request,
    session: DB,
    client: Counterparty,
    status: int = 200,
    values: dict | None = None,
    errors: dict | None = None,
    **extra: Any,  # noqa: ANN401
) -> HTMLResponse:
    companies = await _companies(session)
    by_id = {c.id: c for c in companies}
    keys = [k for k in await accounts.all_keys(session) if k.counterparty_id == client.id]
    accs = []
    for key in sorted(keys, key=lambda k: (by_id[k.issuer_id].code, k.currency)):
        accs.append((await accounts.load_account(session, key), by_id[key.issuer_id]))
    invoices = (
        await session.execute(
            select(Invoice, Company.code)
            .join(Company, Company.id == Invoice.issuer_id)
            .where(Invoice.counterparty_id == client.id)
            .order_by(Invoice.issue_date.desc().nulls_first(), Invoice.id.desc())
            .limit(200)
        )
    ).all()
    payments = (
        await session.execute(
            select(BankTransfer, Invoice.number, Company.code)
            .join(PaymentMatch, PaymentMatch.transfer_id == BankTransfer.id)
            .join(Invoice, Invoice.id == PaymentMatch.invoice_id)
            .outerjoin(Company, Company.id == BankTransfer.company_id)
            .where(Invoice.counterparty_id == client.id)
            .order_by(BankTransfer.booked_at.desc().nulls_last(), BankTransfer.id.desc())
            .limit(100)
        )
    ).all()
    others = (
        await session.scalars(
            select(Counterparty)
            .where(Counterparty.id != client.id)
            .order_by(Counterparty.archived, Counterparty.name)
        )
    ).all()
    dups = {
        (b.id if a.id == client.id else a.id)
        for a, b in await cl.duplicates(session)
        if client.id in (a.id, b.id)
    }
    today = today_for(request)
    pairs = await stm.currencies(session, client.id)
    return render(
        request,
        "client.html",
        status,
        client=client,
        values=values or {},
        errors=errors or {},
        companies=companies,
        usage=await cl.usage(session, client.id),
        accounts=accs,
        invoices=invoices,
        payments=payments,
        others=sorted(others, key=lambda o: (o.id not in dups, o.archived, o.name.lower())),
        dups=dups,
        statement_pairs=[(by_id[i], cur) for i, cur in pairs if i in by_id],
        year_start=today.replace(month=1, day=1),
        today=today,
        tab=request.query_params.get("tab") or "overview",
        **await _request_ctx(request, session, client),
        **extra,
    )


@router.post("/clients/{client_id}/archive")
async def client_archive(request: Request, client_id: int, session: DB) -> Response:
    await posted(request)
    client = await _client(session, client_id)
    client.archived = not client.archived
    audit(
        session,
        actor(),
        "client.archived" if client.archived else "client.restored",
        f"client:{client.id}",
        {"name": client.name},
    )
    await session.commit()
    msg = (
        "Client archived. It no longer appears in Telegram suggestions."
        if client.archived
        else "Client restored"
    )
    return redirect(f"/admin/clients/{client.id}", msg, request)


@router.post("/clients/{client_id}/delete")
async def client_delete(request: Request, client_id: int, session: DB) -> Response:
    form = await posted(request)
    client = await _client(session, client_id)
    if (form.get("confirm") or "").strip() != client.name.strip():
        return await client_page(
            request, session, client, 422, delete_error="Type the client's name to delete it."
        )
    try:
        await cl.delete_client(session, client, actor())
    except cl.ClientError as e:
        await session.rollback()
        client = await _client(session, client_id)
        return await client_page(request, session, client, 409, delete_error=str(e))
    await session.commit()
    return redirect("/admin/clients", f"Client {client.name} deleted", request)


@router.post("/clients/{client_id}/merge")
async def client_merge(request: Request, client_id: int, session: DB) -> Response:
    form = await posted(request)
    client = await _client(session, client_id)
    try:
        target_id = int(form.get("target_id") or 0)
    except ValueError:
        target_id = 0
    target = await session.get(Counterparty, target_id) if target_id else None
    if target is None:
        return await client_page(
            request, session, client, 422, merge_error="Pick the client to keep."
        )
    if form.get("confirm") != "on":
        return await client_page(
            request, session, client, 422, merge_error="Tick the box to confirm the merge."
        )
    name, keep_name, keep_id = client.name, target.name, target.id
    try:
        result = await cl.merge_clients(session, client, target, actor())
    except cl.ClientError as e:
        await session.rollback()
        client = await _client(session, client_id)
        return await client_page(request, session, client, 409, merge_error=str(e))
    await session.commit()
    msg = (
        f"Merged {name} into {keep_name}: {result['invoices']} invoice(s), "
        f"{result['requests']} request(s) moved; balances recalculated."
    )
    return redirect(f"/admin/clients/{keep_id}", msg, request)


def _date(v: str | None, default: date) -> date:
    try:
        return date.fromisoformat(v) if v else default
    except ValueError:
        return default


@router.get("/clients/{client_id}/statement")
async def client_statement(request: Request, client_id: int, session: DB) -> Response:
    client = await _client(session, client_id)
    qp = request.query_params
    pairs = await stm.currencies(session, client.id)
    if not pairs:
        raise HTTPException(404, "This client has no issued invoices yet")
    try:
        issuer_id = int(qp.get("issuer") or pairs[0][0])
    except ValueError:
        raise HTTPException(400) from None
    currency = (qp.get("currency") or pairs[0][1]).upper()[:3]
    today = today_for(request)
    start = _date(qp.get("from"), today.replace(month=1, day=1))
    end = _date(qp.get("to"), today)
    start, end = min(start, end), max(start, end)
    try:
        st = await stm.build(session, issuer_id, client.id, currency, start, end)
    except LookupError:
        raise HTTPException(404) from None
    pdf = qp.get("format") == "pdf"
    html = templates.get_template("statement.html").render(st=st, today=today, pdf=pdf)
    if not pdf:
        return HTMLResponse(html)
    from app.invoices.pdf import html_to_pdf

    try:
        data = await html_to_pdf(html)
    except Exception as e:  # noqa: BLE001 - PDF engine missing on the host
        raise HTTPException(503, f"PDF engine unavailable: {e}") from None
    filename = f"statement-{st.issuer.code}-{client.id}-{start:%Y%m%d}-{end:%Y%m%d}.pdf"
    return Response(
        data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )
