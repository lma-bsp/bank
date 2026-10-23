# ruff: noqa: F811  (the shared fixtures imported below are used as test arguments)
"""TSE-secured loans: collateral consents, underwriting against the Exchange's valuation, binding
before payout, remittances on /rail/v1/loan-repayments, the outbox and obligation sync.

Each test makes its own active secured product (apr 0.01, so it sorts last in the public list)
and deactivates it afterwards: the seeded `Secured (TSE)` product stays inactive."""

import secrets
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import text

from app.services import exchange_link, lending
from tests.test_core_flow import confirm_step_up
from tests.test_exchange_link import (  # noqa: F401
    as_customer,
    fake,
    flags_on,
    linked_customer,
    partner,
)


@pytest.fixture
async def product(engine):
    name = "Secured (TSE) test " + secrets.token_hex(4)
    async with engine.begin() as c:
        pid = (
            await c.execute(
                text(
                    "INSERT INTO loan_products (name, apr, min_amount, max_amount, min_term, "
                    "max_term, origination_fee_pct, late_fee, min_score, auto_approve_score, "
                    "active, collateral_kind, max_ltv) VALUES (:n, 0.01, 100, 10000, 1, 12, 0, 0, "
                    "0, 300, TRUE, 'tse', 0.5) RETURNING product_id"
                ),
                {"n": name},
            )
        ).scalar_one()
    yield str(pid)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE loan_products SET active=FALSE WHERE product_id=:p"), {"p": pid}
        )


async def assent(c, cap="5000"):
    t = (await c.get("/api/exchange/consent-text")).json()
    r = await c.post(
        "/api/exchange/consent",
        json={
            "max_obligation": cap,
            "data_access": True,
            "liquidation": True,
            "text_sha256": t["sha256"],
        },
    )
    assert r.status_code == 202, r.text
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 200 and r.json()["status"] == "bank_assented", r.text
    return r.json()["consent_id"]


async def affirmed(c, fake, cap="5000"):
    cid = await assent(c, cap)
    fake.consents[cid] = "affirmed"  # the holder affirms on the Exchange's own page
    return cid


async def apply(c, product, consent_id, amount="1000", term=3):
    return await c.post(
        "/api/loans",
        json={
            "product_id": product,
            "amount": amount,
            "term_months": term,
            "deposit_account": c.checking,
            "repay_account": c.checking,
            **({"consent_id": consent_id} if consent_id else {}),
        },
    )


async def active_loan(c, fake, product, admin, amount="1000", term=3):
    cid = await affirmed(c, fake)
    r = await apply(c, product, cid, amount, term)
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    loan_id = r.json()["loan_id"]
    r = await admin.post(f"/admin/loans/{loan_id}/approve", json={})
    assert r.status_code == 200, r.text
    return loan_id, cid


async def consent_status(engine, cid):
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT status FROM exchange_collateral_consents WHERE consent_id=:c"),
                {"c": UUID(cid)},
            )
        ).scalar_one()


async def loan_row(engine, loan_id):
    async with engine.connect() as conn:
        return (
            (await conn.execute(text("SELECT * FROM loans WHERE loan_id=:l"), {"l": UUID(loan_id)}))
            .mappings()
            .one()
        )


# --- consent ------------------------------------------------------------------------------


async def test_consent_needs_both_boxes_and_a_code(new_client, fake, flags_on, partner):
    c = await linked_customer(new_client, fake, partner)
    t = (await c.get("/api/exchange/consent-text")).json()
    assert "ALL remaining cash" in t["text"] and len(t["sha256"]) == 64
    r = await c.post(
        "/api/exchange/consent",
        json={
            "max_obligation": "100",
            "data_access": True,
            "liquidation": False,
            "text_sha256": t["sha256"],
        },
    )
    assert r.status_code == 400
    cid = await assent(c)
    sent = next(b for m, rt, b in fake.calls if (m, rt) == ("POST", "/consents"))
    assert sent["consent_id"] == cid and sent["discord_id"] == c.discord_id
    assert sent["text_sha256"] == t["sha256"] and sent["max_obligation"] == "5000.00"
    st = (await c.get(f"/api/exchange/consent/{cid}")).json()
    assert st["status"] == "bank_assented" and st["affirm_url"].endswith(f"/bank-consent/{cid}")
    fake.consents[cid] = "affirmed"
    assert (await c.get(f"/api/exchange/consent/{cid}")).json()["status"] == "exchange_affirmed"


async def test_consent_revocable_before_bind_not_after(
    new_client, fake, flags_on, partner, product, admin, fund, engine
):
    c = await linked_customer(new_client, fake, partner)
    cid = await affirmed(c, fake)
    r = await c.post("/api/exchange/consent/revoke", json={"consent_id": cid})
    assert r.status_code == 200 and r.json()["status"] == "revoked"
    assert fake.consents[cid] == "revoked" and await consent_status(engine, cid) == "revoked"
    assert (await apply(c, product, cid)).status_code == 409  # a revoked consent backs nothing
    loan_id, cid2 = await active_loan(c, fake, product, admin)
    assert await consent_status(engine, cid2) == "bound"
    r = await c.post("/api/exchange/consent/revoke", json={"consent_id": cid2})
    assert r.status_code == 409 and await consent_status(engine, cid2) == "bound"
    # nor can the link go while it is bound, from either side
    r = await c.post("/api/exchange/unlink")
    assert r.status_code == 409 and "repay the loan first" in r.text
    r = await partner.post(f"/rail/v1/exchange-links/{c.link_id}/revoke", {"n": secrets.token_hex(6)})
    assert r.status_code == 409


# --- underwriting ---------------------------------------------------------------------------


async def test_apply_refusals_and_no_auto_disburse(
    new_client, fake, flags_on, partner, product, engine
):
    c = await linked_customer(new_client, fake, partner)
    assert (await apply(c, product, None)).status_code == 400
    cid = await assent(c)
    r = await apply(c, product, cid)
    assert r.status_code == 409 and "affirm" in r.text  # assented here, not yet on the Exchange
    fake.consents[cid] = "affirmed"
    fake.stale = "ACME"
    r = await apply(c, product, cid)
    assert r.status_code == 409 and "ACME" in r.text and "stale" in r.text
    fake.stale = None
    r = await apply(c, product, cid, amount="6000")  # 60% of 10000, above max_ltv 0.5
    assert r.status_code == 400 and "loan-to-value" in r.text
    fake.valuation = {"eligible_collateral": "10000", "existing_debt": "6000"}
    r = await apply(c, product, cid, amount="2000")  # within LTV, but inside maintenance
    assert r.status_code == 409 and "maintenance" in r.text
    fake.valuation = {"eligible_collateral": "10000", "existing_debt": "0"}
    r = await apply(c, product, cid, amount="1000")
    # score >= auto_approve_score and amount <= 2000 would auto-approve an unsecured loan
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    assert r.json()["ltv"] == "0.100000"
    ln = await loan_row(engine, r.json()["loan_id"])
    assert ln["collateral_kind"] == "tse" and str(ln["consent_id"]) == cid
    assert ln["collateral_value_at_origination"] == Decimal("10000")
    assert ln["valuation_snapshot"]["eligible_collateral"] == "10000"
    assert ln["loan_account"] is None and ln["status"] == "pending"
    assert (await apply(c, product, cid)).status_code == 409  # one application per consent


async def test_failed_bind_means_no_disbursement(
    new_client, fake, flags_on, partner, product, admin, engine
):
    c = await linked_customer(new_client, fake, partner)
    cid = await affirmed(c, fake)
    loan_id = (await apply(c, product, cid)).json()["loan_id"]
    before = await c.balance(c.checking)
    fake.fail[("POST", f"/consents/{cid}/bind")] = [409, 503]
    r = await admin.post(f"/admin/loans/{loan_id}/approve", json={})
    assert r.status_code == 409, r.text
    r = await admin.post(f"/admin/loans/{loan_id}/approve", json={})
    assert r.status_code == 502, r.text
    ln = await loan_row(engine, loan_id)
    assert ln["status"] == "pending" and ln["loan_account"] is None
    assert await c.balance(c.checking) == before
    assert await consent_status(engine, cid) == "exchange_affirmed"
    # The unanswered bind may have happened on the Exchange: the daily reconcile closes it.
    async with engine.begin() as conn:
        out = await lending.reconcile_orphan_binds(conn, datetime.now(UTC) + timedelta(hours=1))
    assert out["rolled_back"] >= 1
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT payload FROM exchange_outbox WHERE kind='close' AND idem_key LIKE :k"),
                {"k": f"close:{loan_id}:rolled_back:%"},
            )
        ).scalar_one()
    assert (
        row["body"] == {"reason": "rolled_back"} and row["path"] == f"/obligations/{loan_id}/close"
    )
    # Bound this time: paid out.
    r = await admin.post(f"/admin/loans/{loan_id}/approve", json={})
    assert r.status_code == 200, r.text
    assert Decimal(await c.balance(c.checking)) == Decimal(before) + 1000
    assert await consent_status(engine, cid) == "bound"
    bind = [b for m, rt, b in fake.calls if (m, rt) == ("POST", f"/consents/{cid}/bind")][-1]
    assert bind["loan_id"] == loan_id and bind["principal"] == "1000.00"
    assert (
        Decimal(bind["outstanding"]) > Decimal(bind["principal"]) and bind["max_ltv"] == "0.500000"
    )


# --- remittances ----------------------------------------------------------------------------


async def test_loan_repayments(new_client, fake, flags_on, partner, product, admin, engine):
    c = await linked_customer(new_client, fake, partner)
    loan_id, cid = await active_loan(c, fake, product, admin, amount="1200", term=3)
    await admin.post(
        "/admin/dev/mock-deposit", json={"destination": partner.number, "amount": "2000"}
    )
    d = (await c.get(f"/api/loans/{loan_id}")).json()
    first = d["schedule"][0]
    key = "extobl:" + secrets.token_hex(6)
    body = {
        "loan_id": loan_id,
        "consent_id": cid,
        "amount": str(Decimal(first["interest"]) + 100),
        "payment_seq": 1,
        "liquidation_event_id": "liq-1",
        "idempotency_key": key,
    }
    r = await partner.post("/rail/v1/loan-repayments", body)
    assert r.status_code == 200, r.text
    assert r.json()["applied_principal"] == "100.0000" and r.json()["refunded"] == "0.0000"
    again = await partner.post("/rail/v1/loan-repayments", body, ts=str(int(time.time()) - 10))
    assert again.json()["replayed"] is True and again.json()["journal_id"] == r.json()["journal_id"]
    clash = await partner.post(
        "/rail/v1/loan-repayments", {**body, "amount": "1"}, ts=str(int(time.time()) - 20)
    )
    assert clash.status_code == 422
    # the partial payment advanced the schedule: installment 1 now owes 100 less and no interest
    d = (await c.get(f"/api/loans/{loan_id}")).json()
    assert Decimal(d["schedule"][0]["principal"]) == Decimal(first["principal"]) - 100
    assert d["schedule"][0]["interest"] == "0.0000" and d["schedule"][0]["paid"] is None
    assert (await loan_row(engine, loan_id))["exchange_applied_payment_seq"] == 1
    # a wrong consent is refused
    r = await partner.post(
        "/rail/v1/loan-repayments",
        {
            **body,
            "consent_id": str(UUID(int=7)),
            "idempotency_key": "extobl:" + secrets.token_hex(6),
        },
    )
    assert r.status_code == 409
    # the rest plus 50: the loan is paid, 50 goes back to the repay account
    total = Decimal(d["payoff"]["total"])
    before = Decimal(await c.balance(c.checking))
    r = await partner.post(
        "/rail/v1/loan-repayments",
        {
            **body,
            "amount": str(total + 50),
            "payment_seq": 2,
            "idempotency_key": "extobl:" + secrets.token_hex(6),
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["loan_status"] == "paid" and r.json()["refunded"] == "50.0000"
    assert Decimal(await c.balance(c.checking)) == before + 50
    assert await consent_status(engine, cid) == "released"
    async with engine.connect() as conn:
        close = (
            await conn.execute(
                text("SELECT status, payload FROM exchange_outbox WHERE idem_key=:k"),
                {"k": f"close:{loan_id}"},
            )
        ).one()
        owed = (
            await conn.execute(
                text(
                    "SELECT b.balance FROM loans l JOIN account_balances b "
                    "ON b.account_id = l.loan_account WHERE l.loan_id=:l"
                ),
                {"l": UUID(loan_id)},
            )
        ).scalar_one()
    assert close[0] == "pending" and close[1]["body"] == {"reason": "paid"}
    assert owed == 0
    loans = {x["loan_id"]: x for x in (await c.get("/api/loans")).json()}
    assert loans[loan_id]["status"] == "paid" and loans[loan_id]["collateral_kind"] == "tse"


# --- outbox and sync ------------------------------------------------------------------------


async def test_outbox_retries_then_fails_on_4xx(fake, engine):
    k1, k2 = "test:" + secrets.token_hex(6), "test:" + secrets.token_hex(6)
    loan = str(UUID(bytes=secrets.token_bytes(16), version=4))
    fake.obligations[loan] = {"as_of_seq": 0}
    async with engine.begin() as conn:
        await exchange_link.enqueue(
            conn, "close", k1, "POST", f"/obligations/{loan}/close", {"reason": "paid"}
        )
        await exchange_link.enqueue(
            conn, "consent_revoke", k2, "POST", "/consents/nope/revoke", {"reason": "x"}
        )

    async def row(k):
        async with engine.connect() as conn:
            return (
                (
                    await conn.execute(
                        text(
                            "SELECT status, attempts, last_error FROM exchange_outbox WHERE idem_key=:k"
                        ),
                        {"k": k},
                    )
                )
                .mappings()
                .one()
            )

    fake.fail[("POST", f"/obligations/{loan}")] = [503]
    await exchange_link.deliver_outbox(limit=1000)
    r1 = await row(k1)
    assert (r1["status"], r1["attempts"]) == ("pending", 1) and "503" in r1["last_error"]
    assert (await row(k2))["status"] == "failed"  # 404 from the Exchange: a human looks at it
    await exchange_link.deliver_outbox(limit=1000)
    assert (await row(k1))["attempts"] == 1  # not due yet (backoff)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE exchange_outbox SET next_attempt_ts=now() WHERE idem_key=:k"), {"k": k1}
        )
    await exchange_link.deliver_outbox(limit=1000)
    assert (await row(k1))["status"] == "done" and fake.obligations[loan]["closed"] == "paid"
    sent = [b for m, rt, b in fake.calls if rt == f"/obligations/{loan}/close"]
    assert sent == [{"reason": "paid"}, {"reason": "paid"}]  # same body on the retry


async def test_sync_obligations_seq(new_client, fake, flags_on, partner, product, admin, engine):
    c = await linked_customer(new_client, fake, partner)
    loan_id, cid = await active_loan(c, fake, product, admin, amount="900", term=3)

    def puts():
        return [b for m, rt, b in fake.calls if (m, rt) == ("PUT", f"/obligations/{loan_id}")]

    # bound just now with the current amount: nothing to push
    await lending.sync_obligations(limit=10_000)
    assert puts() == []
    # an hour on, the same amount is pushed again with the next seq
    await lending.sync_obligations(datetime.now(UTC) + timedelta(hours=2), limit=10_000)
    assert [p["as_of_seq"] for p in puts()] == [1]
    total = puts()[0]["outstanding"]
    # a remittance changes what is owed: pushed at once, seq 2, with the payment seq applied
    await admin.post(
        "/admin/dev/mock-deposit", json={"destination": partner.number, "amount": "100"}
    )
    r = await partner.post(
        "/rail/v1/loan-repayments",
        {
            "loan_id": loan_id,
            "consent_id": cid,
            "amount": "50",
            "payment_seq": 4,
            "idempotency_key": "extobl:" + secrets.token_hex(6),
        },
    )
    assert r.status_code == 200, r.text
    await lending.sync_obligations(limit=10_000)
    p = puts()
    assert [x["as_of_seq"] for x in p] == [1, 2] and p[1]["applied_payment_seq"] == 4
    assert Decimal(p[1]["outstanding"]) == Decimal(total) - 50
    # an unanswered push still spends its seq, so the next one never repeats it
    fake.fail[("PUT", f"/obligations/{loan_id}")] = [503]
    await lending.sync_obligations(datetime.now(UTC) + timedelta(hours=3), limit=10_000)
    await lending.sync_obligations(datetime.now(UTC) + timedelta(hours=3), limit=10_000)
    assert [x["as_of_seq"] for x in puts()] == [1, 2, 3, 4]
    ln = await loan_row(engine, loan_id)
    assert ln["obligation_seq"] == 4 and ln["margin_state"]["margin_ratio"] == "0.9"
    mine = {x["loan_id"]: x for x in (await c.get("/api/loans")).json()}[loan_id]
    assert mine["margin"]["margin_call"] is None
    ex = (await admin.get("/admin/exchange")).json()
    assert any(x["loan_id"] == loan_id and x["consent"] == "bound" for x in ex["loans"])


async def test_admin_loan_product_editor(admin, product):
    r = await admin.http.put(f"/admin/loan-products/{product}", json={"max_ltv": "0.8"})
    assert r.status_code == 400 and "max LTV" in r.text  # 1 - 0.25 maintenance = 0.75 ceiling
    r = await admin.http.put(f"/admin/loan-products/{product}", json={"max_ltv": None})
    assert r.status_code == 400
    r = await admin.http.put(
        f"/admin/loan-products/{product}", json={"max_ltv": "0.6", "apr": "0.02", "max_term": 24}
    )
    assert r.status_code == 200, r.text
    p = next(
        x for x in (await admin.get("/admin/loan-products")).json() if x["product_id"] == product
    )
    assert (p["max_ltv"], p["apr"], p["max_term"], p["collateral_kind"]) == (
        "0.600000",
        "0.020000",
        24,
        "tse",
    )
    seeded = next(
        x for x in (await admin.get("/admin/loan-products")).json() if x["name"] == "Secured (TSE)"
    )
    assert seeded["active"] is False and seeded["collateral_kind"] == "tse"


async def test_migrations_replay_with_new_purposes(new_client, fake, flags_on, partner, engine):
    """Every boot replays every migration, including 010's purpose CHECK, over rows that use the
    exchange_* purposes."""
    from app import db

    c = await linked_customer(new_client, fake, partner)
    r = await c.post("/api/exchange/pull", json={"amount": "1"})
    assert r.status_code == 202
    await db.apply_migrations()
    await db.apply_migrations()
    async with engine.connect() as conn:
        purpose = (
            await conn.execute(
                text("SELECT purpose FROM twofa_challenges WHERE challenge_id=:i"),
                {"i": r.json()["challenge_id"]},
            )
        ).scalar_one()
        seeded = (
            await conn.execute(
                text(
                    "SELECT active, auto_approve_score, collateral_kind FROM loan_products "
                    "WHERE name='Secured (TSE)'"
                )
            )
        ).one()
    assert purpose == "exchange_pull" and seeded == (False, 100000, "tse")


# --- interop with the real Exchange ---------------------------------------------------------


async def test_bind_and_sync_send_cents_rounded_up_and_keep_margin(
    new_client, fake, flags_on, partner, product, admin, engine
):
    c = await linked_customer(new_client, fake, partner)
    loan_id, cid = await active_loan(c, fake, product, admin, amount="1000.3333")
    bind = [b for m, rt, b in fake.calls if (m, rt) == ("POST", f"/consents/{cid}/bind")][-1]
    async with engine.connect() as conn:
        interest = (
            await conn.execute(
                text("SELECT interest FROM loan_schedule WHERE loan_id=:l AND n=1"),
                {"l": UUID(loan_id)},
            )
        ).scalar_one()
    owed = Decimal("1000.3333") + interest
    # whole cents (the Exchange 422s anything else), rounded up: never understated
    assert bind["principal"] == "1000.34"
    out = Decimal(bind["outstanding"])
    assert out == out.quantize(Decimal("0.01")) and owed <= out < owed + Decimal("0.01")
    ln = await loan_row(engine, loan_id)
    assert ln["obligation_synced_amount"] == out
    # the margin state the Exchange nests under `margin`, as the loan pages read it
    assert ln["margin_state"] == fake.margin
    fake.margin = {"margin_ratio": "0.31", "margin_call": {"call_id": "mc1", "margin_ratio": "0.2"}}
    await lending.sync_obligations(datetime.now(UTC) + timedelta(hours=2), limit=10_000)
    put = [b for m, rt, b in fake.calls if (m, rt) == ("PUT", f"/obligations/{loan_id}")][-1]
    async with engine.connect() as conn:
        total = (await lending.payoff_quote(conn, UUID(loan_id)))["total"]
    sent = Decimal(put["outstanding"])
    assert sent == sent.quantize(Decimal("0.01")) and total <= sent < total + Decimal("0.01")
    ln = await loan_row(engine, loan_id)
    assert ln["margin_state"] == fake.margin and ln["obligation_synced_amount"] == sent
    mine = {x["loan_id"]: x for x in (await c.get("/api/loans")).json()}[loan_id]
    assert mine["margin"]["margin_ratio"] == "0.31" and mine["margin"]["margin_call"]
    ex = {x["loan_id"]: x for x in (await admin.get("/admin/exchange")).json()["loans"]}
    assert ex[loan_id]["margin"]["margin_call"]["call_id"] == "mc1"
    # unchanged and fresh: nothing pushed again
    n = len(fake.calls)
    await lending.sync_obligations(datetime.now(UTC) + timedelta(hours=2), limit=10_000)
    assert not [1 for m, rt, _ in fake.calls[n:] if rt == f"/obligations/{loan_id}"]


async def outbox_row(engine, key):
    async with engine.connect() as conn:
        return (
            (
                await conn.execute(
                    text("SELECT status, payload FROM exchange_outbox WHERE idem_key=:k"),
                    {"k": key},
                )
            )
            .mappings()
            .first()
        )


async def unlink(c):
    r = await c.post("/api/exchange/unlink")
    assert r.status_code == 202, r.text
    return await confirm_step_up(c, r.json()["challenge_id"])


async def test_unlink_revokes_unbound_consents_first(new_client, fake, flags_on, partner, engine):
    # The Exchange refuses to revoke a link while a consent on it is affirmed.
    c = await linked_customer(new_client, fake, partner)
    assented, aff = await assent(c), await affirmed(c, fake)
    r = await unlink(c)
    assert r.status_code == 200 and r.json() == {"status": "revoked"}, r.text
    assert fake.consents[assented] == fake.consents[aff] == "revoked"
    assert await consent_status(engine, assented) == await consent_status(engine, aff) == "revoked"
    revokes = [(m, rt) for m, rt, _ in fake.calls if rt.endswith("/revoke")]
    assert revokes[-1] == ("POST", f"/links/{c.link_id}/revoke")
    assert not [1 for m, rt, _ in fake.calls if rt == f"/links/{c.link_id}/revoke"][1:]

    # The consent revoke goes unanswered: the link revoke waits in the outbox behind it.
    c = await linked_customer(new_client, fake, partner)
    aff = await affirmed(c, fake)
    fake.fail[("POST", f"/consents/{aff}/revoke")] = [503]
    r = await unlink(c)
    assert r.status_code == 200 and r.json() == {"status": "revoked"}, r.text
    assert await consent_status(engine, aff) == "revoked" and fake.consents[aff] == "affirmed"
    assert (await outbox_row(engine, f"revoke:{c.link_id}"))["status"] == "pending"
    assert not [1 for m, rt, _ in fake.calls if rt == f"/links/{c.link_id}/revoke"]
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE exchange_outbox SET next_attempt_ts=now() WHERE idem_key LIKE :k"),
            {"k": f"%{aff}"},
        )
    await exchange_link.deliver_outbox(limit=10_000)
    assert fake.consents[aff] == "revoked"
    assert (await outbox_row(engine, f"consent_revoke:{aff}"))["status"] == "done"
    assert (await outbox_row(engine, f"revoke:{c.link_id}"))["status"] == "done"
    link_calls = [rt for m, rt, _ in fake.calls if rt == f"/links/{c.link_id}/revoke"]
    assert link_calls == [f"/links/{c.link_id}/revoke"]  # once, after the consent: no 409


async def test_expired_consents_are_revoked_on_the_exchange(
    new_client, fake, flags_on, partner, engine
):
    c = await linked_customer(new_client, fake, partner)
    cid = await affirmed(c, fake)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE exchange_collateral_consents SET expires_ts=now() - interval '1 day' "
                "WHERE consent_id=:c"
            ),
            {"c": UUID(cid)},
        )
        assert await exchange_link.expire_consents(conn) >= 1
    assert await consent_status(engine, cid) == "expired"
    row = await outbox_row(engine, f"consent_revoke:{cid}")
    assert row["status"] == "pending" and row["payload"]["body"] == {"reason": "expired"}
    await exchange_link.deliver_outbox(limit=10_000)
    assert fake.consents[cid] == "revoked"
    assert (await outbox_row(engine, f"consent_revoke:{cid}"))["status"] == "done"

    # Expired here without the Exchange hearing of it (expired before this fix): the customer's
    # revoke still tells the Exchange, and so does unlinking.
    cid2, cid3 = await affirmed(c, fake), await affirmed(c, fake)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE exchange_collateral_consents SET status='expired' "
                "WHERE consent_id IN (:a, :b)"
            ),
            {"a": UUID(cid2), "b": UUID(cid3)},
        )
    r = await c.post("/api/exchange/consent/revoke", json={"consent_id": cid2})
    assert r.status_code == 200 and r.json()["status"] == "revoked", r.text
    assert fake.consents[cid2] == "revoked" and await consent_status(engine, cid2) == "revoked"
    assert fake.consents[cid3] == "affirmed"
    r = await unlink(c)
    assert r.status_code == 200 and r.json() == {"status": "revoked"}, r.text
    assert fake.consents[cid3] == "revoked"
