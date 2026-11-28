"""Client accounts: payments applied oldest invoice first; the unpaid rest stays on the latest."""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db.models import BankTransfer, Company, Counterparty, Invoice, InvoiceStatus
from app.invoices import service as svc
from app.payments import sync as psync
from app.payments.accounts import AccountKey, load_account, recompute_all
from tests.conftest import CLIENT_DETAILS, BotHarness
from tests.test_import import web  # noqa: F401, F811 - shared admin fixture

TOTALS = ["21420", "65790", "100470", "76908", "75977.76"]  # like TPL -> NSOL


async def _invoices(db, settings, totals=TOTALS, client="Nove Solida Ltd") -> list[Invoice]:  # noqa: ANN001
    settings = settings.model_copy(update={"max_invoice_amount": Decimal("10000000")})
    out = []
    async with db.session() as s:
        x = await s.scalar(
            select(Company).options(selectinload(Company.bank_accounts)).where(Company.code == "X")
        )
        c = Counterparty(name=client, **CLIENT_DETAILS)
        s.add(c)
        await s.flush()
        for i, total in enumerate(totals):
            inv = await svc.create_draft(
                s,
                settings,
                issuer=x,
                client=c,
                vat_rate=Decimal(0),
                lines=[svc.LineInput("Services", Decimal(1), Decimal(total))],
            )
            await s.commit()
            await svc.approve(s, settings, await svc.load_bundle(s, inv.id), 1001)
            inv = await s.get(Invoice, inv.id)
            inv.issue_date = date(2026, 6, 1) + timedelta(days=30 * i)
            out.append(inv)
        await s.commit()
    return out


async def _state(db, invoices) -> list[tuple]:  # noqa: ANN001
    async with db.session() as s:
        rows = [await s.get(Invoice, i.id) for i in invoices]
        return [(r.status.value, r.paid) for r in rows]


async def test_wrong_numbers_are_applied_oldest_first(harness: BotHarness, db, settings) -> None:
    invs = await _invoices(db, settings)
    n = [i.number for i in invs]
    # The client quotes invoice 4 but pays more than it (the bot asks; we confirm in the
    # admin), then pays "invoice 1" short (matched automatically as a partial payment).
    await harness.send_raw(f'/dev_simulate_incoming X 143977 "Nove Solida Ltd" {n[3]}')
    async with db.session() as s:
        bt = await s.scalar(select(BankTransfer))
        await psync.link_transfer(s, bt, await s.get(Invoice, invs[3].id), "admin:web")
        await s.commit()
    await harness.send_raw(f'/dev_simulate_incoming X 20168 "Nove Solida Ltd" {n[0]}')
    # 164,145 received: invoices 1 and 2 paid, 3 partly, 4 and 5 open.
    assert await _state(db, invs) == [
        ("PAID", Decimal("21420.00")),
        ("PAID", Decimal("65790.00")),
        ("SENT" if invs[2].sent_at else "APPROVED", Decimal("76935.00")),
        ("APPROVED", Decimal("0.00")),
        ("APPROVED", Decimal("0.00")),
    ]
    async with db.session() as s:
        acc = await load_account(s, AccountKey.of(invs[0]))
        assert acc.invoiced == Decimal("340565.76") and acc.received == Decimal("164145.00")
        assert acc.balance == Decimal("176420.76")


async def test_full_payment_leaves_difference_on_latest(db, bank, settings) -> None:
    invs = await _invoices(db, settings)
    for amount in ("100000", "150000", "85565.76"):  # 5,000.00 short of everything
        t = await bank.simulate(
            direction=psync.TransferDirection.INCOMING,
            account="41411111111",
            account_holder="Company X Ltd",
            amount=Decimal(amount),
            currency="EUR",
            counterparty_name="Nove Solida Ltd",
            reference="transfer",
        )
        await psync.sync_one(db, bank, t.external_id, settings)
    async with db.session() as s:
        for bt in (await s.scalars(select(BankTransfer).order_by(BankTransfer.id))).all():
            await psync.link_transfer(
                s, bt, await s.get(Invoice, invs[0].id), "admin:web", move=True
            )
        await s.commit()
    state = await _state(db, invs)
    assert [st for st, _ in state[:4]] == ["PAID"] * 4
    assert state[4] == ("APPROVED", Decimal("70977.76"))  # 5,000.00 still due on the latest


async def test_move_unlink_and_closed_remainders(db, bank, settings) -> None:
    a = await _invoices(db, settings, ["100", "200"], client="Alpha Ltd")
    b = await _invoices(db, settings, ["300"], client="Beta Ltd")
    t = await bank.simulate(
        direction=psync.TransferDirection.INCOMING,
        account="41411111111",
        account_holder="Company X Ltd",
        amount=Decimal("200"),
        currency="EUR",
        counterparty_name="Beta Ltd",
        reference=f"{a[1].number}",  # quoted Alpha's invoice
    )
    await psync.sync_one(db, bank, t.external_id, settings)
    # Applied to Alpha oldest first: invoice 1 paid, invoice 2 half.
    assert await _state(db, a) == [("PAID", Decimal("100.00")), ("APPROVED", Decimal("100.00"))]
    async with db.session() as s:  # moved to the right client: Alpha is open again
        bt = await s.scalar(select(BankTransfer))
        await psync.link_transfer(s, bt, await s.get(Invoice, b[0].id), "admin:web", move=True)
        await s.commit()
    assert await _state(db, a) == [("APPROVED", Decimal("0.00"))] * 2
    assert (await _state(db, b))[0] == ("APPROVED", Decimal("200.00"))
    async with db.session() as s:
        await psync.unlink_transfer(s, await s.scalar(select(BankTransfer)), "admin:web")
        await s.commit()
    assert (await _state(db, b))[0] == ("APPROVED", Decimal("0.00"))

    # A remainder closed by hand survives any later recalculation.
    t2 = await bank.simulate(
        direction=psync.TransferDirection.INCOMING,
        account="41411111111",
        account_holder="Company X Ltd",
        amount=Decimal("299.50"),
        currency="EUR",
        counterparty_name="Beta Ltd",
        reference=b[0].number,
    )
    await psync.sync_one(db, bank, t2.external_id, settings)
    async with db.session() as s:
        await psync.close_remainder(s, await s.get(Invoice, b[0].id), "admin:web")
        await s.commit()
        await recompute_all(s, "admin:web")
        await s.commit()
    assert (await _state(db, b))[0] == ("PAID", Decimal("300.00"))
    async with db.session() as s:
        inv = await s.get(Invoice, b[0].id)
        assert inv.amount_adjusted == Decimal("0.50") and inv.status == InvoiceStatus.PAID


def test_admin_payment_and_account_pages(web) -> None:  # noqa: ANN001, F811
    import re

    from app.db.models import MatchConfidence, PaymentMatch, TransferDirection

    c, _, db = web
    x = db.scalar(select(Company).where(Company.code == "X"))
    client = Counterparty(name="Nove Solida Ltd", **CLIENT_DETAILS)
    db.add(client)
    db.flush()
    invs = []
    for i, total in enumerate(("100", "200")):
        inv = Invoice(
            issuer_id=x.id,
            counterparty_id=client.id,
            number=f"INV-{i + 1}",
            amount_net=Decimal(total),
            vat_rate=Decimal(0),
            amount_vat=Decimal(0),
            amount_gross=Decimal(total),
            currency="EUR",
            status=InvoiceStatus.SENT,
            issue_date=date(2026, 6, 1 + i),
        )
        db.add(inv)
        invs.append(inv)
    bt = BankTransfer(
        provider="mock",
        external_id="T1",
        direction=TransferDirection.INCOMING,
        status="processed",
        amount=Decimal("250"),
        currency="EUR",
        payer_name="Nove Solida Ltd",
        reference="INV-9 wrong number",
        company_id=x.id,
        raw_json={},
    )
    db.add(bt)
    db.flush()
    db.add(PaymentMatch(transfer_id=bt.id, confidence=MatchConfidence.LOW, method="no match"))
    db.commit()
    ids = [i.id for i in invs]

    page = c.get(f"/admin/finance/transfer/{bt.id}").text
    assert "Not tied to an invoice" in page and "Nove Solida Ltd" in page and "payer" in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post(
        f"/admin/finance/transfer/{bt.id}",
        data={"csrf": token, "action": "link", "invoice": str(ids[1])},
    )
    assert r.status_code == 303
    db.expire_all()
    assert [(db.get(Invoice, i).status.value, db.get(Invoice, i).amount_paid) for i in ids] == [
        ("PAID", Decimal("100.00")),
        ("SENT", Decimal("150.00")),
    ]  # oldest first
    acc = c.get(f"/admin/finance/account?issuer={x.id}&client={client.id}&currency=EUR").text
    assert "Still owed" in acc and "50.00" in acc and "Change…" in acc
    r = c.post("/admin/finance/account/recalculate", data={"csrf": token, "all": "1"})
    assert r.status_code == 303
    r = c.post(f"/admin/finance/transfer/{bt.id}", data={"csrf": token, "action": "unlink"})
    db.expire_all()
    assert db.get(Invoice, ids[0]).amount_paid == Decimal("0.00")
    c.post(f"/admin/finance/transfer/{bt.id}", data={"csrf": token, "action": "dismiss"})
    db.expire_all()
    assert db.scalar(select(PaymentMatch.method)) == "dismissed"


async def test_ignored_payer_is_filed_silently(harness: BotHarness, db, settings) -> None:
    from aiogram.methods import SendMessage

    from app.db.models import PaymentMatch
    from app.payments.reconcile import ignore_payer

    calls = await harness.send_raw(
        '/dev_simulate_incoming X 2850.32 "PAYABL. (UK) LIMITED" Settl 1'
    )
    assert any("Which invoice" in (getattr(c, "text", "") or "") for c in calls)
    async with db.session() as s:
        x = await s.scalar(select(Company.id).where(Company.code == "X"))
        assert await ignore_payer(s, x, "Payabl (UK) Limited", "admin:web") == 1  # existing one
        await s.commit()
    calls = await harness.send_raw(
        '/dev_simulate_incoming X 2014.24 "PAYABL. (UK) LIMITED" Settl 2'
    )
    assert not [c for c in calls if isinstance(c, SendMessage) and "Received" in c.text]
    assert not any("Which invoice" in (getattr(c, "text", "") or "") for c in calls)
    async with db.session() as s:
        methods = (await s.scalars(select(PaymentMatch.method))).all()
        assert methods == ["dismissed", "dismissed"]


async def test_startup_applies_oldest_first_once(db, bank, settings) -> None:
    from app.payments.accounts import ensure_initialized
    from app.payments.history import needed_since

    invs = await _invoices(db, settings, ["100", "200"])
    async with db.session() as s:  # an old-style record: the newer invoice got the money
        inv = await s.get(Invoice, invs[1].id)
        inv.amount_paid, inv.status = Decimal("200.00"), InvoiceStatus.PAID
        t = BankTransfer(
            provider="mock",
            external_id="old",
            direction=psync.TransferDirection.INCOMING,
            status="processed",
            amount=Decimal("200"),
            currency="EUR",
            company_id=inv.issuer_id,
            raw_json={},
        )
        s.add(t)
        await s.flush()
        from app.db.models import MatchConfidence, PaymentMatch

        s.add(
            PaymentMatch(
                transfer_id=t.id, invoice_id=inv.id, confidence=MatchConfidence.HIGH, method="x"
            )
        )
        await s.commit()
        assert await ensure_initialized(s) == 1
        assert await ensure_initialized(s) == 0  # once only
    assert [st for st, _ in await _state(db, invs)] == ["PAID", "APPROVED"]
    assert await needed_since(db) == date(2026, 6, 1) - timedelta(days=7)
