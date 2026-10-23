"""Regression tests from the security review, part two: maker-checker on every org outflow,
admin step-up, link hijack, code budget, idempotency mismatch, partner replay, headers."""

import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import text

from app.main import app
from app.security import sign_body
from tests.fakes import DMS, dm_code
from tests.test_business import alias
from tests.test_core_flow import link_discord
from tests.test_dc_treasury import fake, poll, uuid32  # noqa: F401  (fake fixture via import)


async def org_with_accountant(new_client, fund, threshold="100"):
    owner, acct = await new_client("owner"), await new_client("acct")
    org = (
        await owner.post(
            "/api/orgs",
            json={"name": "Co", "handle": "co" + secrets.token_hex(3), "business_name": alias()},
        )
    ).json()
    oid = org["org_id"]
    r = await owner.http.patch(f"/api/orgs/{oid}", json={"approval_threshold": threshold})
    assert r.status_code == 200, r.text
    r = await owner.post(
        f"/api/orgs/{oid}/members", json={"handle": acct.me["handle"], "role": "accountant"}
    )
    assert r.status_code == 200
    await acct.refresh()
    org_acct = next(a for a in acct.accounts.values() if a["owner_kind"] == "org")
    await fund(owner, 1000, org_acct["account_id"])
    return owner, acct, oid, org_acct["account_id"]


async def test_org_withdrawal_above_threshold_waits_for_approval(new_client, admin, fund, engine):
    owner, acct, oid, src = await org_with_accountant(new_client, fund)
    w = await acct.post(
        "/api/withdrawals",
        json={"account_id": src, "rail": "mock", "destination": "me", "amount": "499"},
    )
    assert w.status_code == 202 and w.json()["status"] == "pending_approval", w.text
    async with engine.connect() as conn:
        n = (
            await conn.execute(
                text("SELECT count(*) FROM withdrawals WHERE account_id=CAST(:a AS uuid)"),
                {"a": src},
            )
        ).scalar_one()
    assert n == 0
    # the requester cannot approve their own request; the owner can
    aid = w.json()["action_id"]
    assert (await acct.post(f"/api/approvals/{aid}/approve")).status_code == 404
    ok = await owner.post(f"/api/approvals/{aid}/approve")
    assert ok.status_code == 200 and ok.json()["result"]["status"] == "processing", ok.text
    async with engine.connect() as conn:
        n = (
            await conn.execute(
                text("SELECT count(*) FROM withdrawals WHERE account_id=CAST(:a AS uuid)"),
                {"a": src},
            )
        ).scalar_one()
    assert n == 1
    # below the threshold it goes straight through
    small = await acct.post(
        "/api/withdrawals",
        json={"account_id": src, "rail": "mock", "destination": "me", "amount": "50"},
    )
    assert small.status_code == 200 and small.json()["status"] == "processing"


async def test_org_schedule_and_checkout_wait_for_approval(new_client, fund):
    owner, acct, oid, src = await org_with_accountant(new_client, fund)
    first = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    r = await acct.post(
        "/api/schedules",
        json={
            "from_account": src,
            "to": "@" + acct.me["handle"],
            "amount": "200",
            "frequency": "once",
            "first_run": first,
        },
    )
    assert r.status_code == 202 and r.json()["status"] == "pending_approval", r.text
    assert not (await acct.get("/api/schedules")).json()
    ok = await owner.post(f"/api/approvals/{r.json()['action_id']}/approve")
    assert ok.status_code == 200 and ok.json()["result"]["schedule_id"]
    # a merchant checkout paid from the org account
    key = (
        await owner.post("/api/keys", json={"org_id": oid, "scopes": ["merchant:checkout"]})
    ).json()["api_key"]
    token = (
        await owner.http.post(
            "/merchant/v1/checkouts",
            json={"amount": "150"},
            headers={"authorization": f"Bearer {key}"},
        )
    ).json()["token"]
    r = await acct.post(f"/api/checkouts/{token}/pay", json={"from_account": src})
    assert r.status_code == 202 and r.json()["status"] == "pending_approval", r.text


async def test_only_the_owner_changes_the_approval_threshold(new_client, fund):
    owner, acct, oid, src = await org_with_accountant(new_client, fund)
    r = await owner.post(
        f"/api/orgs/{oid}/members", json={"handle": acct.me["handle"], "role": "admin"}
    )
    assert r.status_code == 200
    r = await acct.http.patch(f"/api/orgs/{oid}", json={"approval_threshold": None})
    assert r.status_code == 403


async def test_admin_money_actions_need_a_code_bound_to_the_request(new_client, fund, engine):
    boss = await new_client("boss")
    await link_discord(boss)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE customers SET role='admin' WHERE handle=:h"), {"h": boss.me["handle"]}
        )
    victim = await new_client("v")
    r = await boss.post(
        f"/admin/customers/{victim.me['customer_id']}/status", json={"status": "frozen"}
    )
    assert r.status_code == 202 and r.json()["retry"] is True, r.text
    cid = r.json()["challenge_id"]
    assert "POST /admin/customers" in DMS[-1][1]
    assert (await victim.get("/auth/me")).status_code == 200  # nothing happened yet
    code = dm_code(boss.discord_id)
    # the code does not transfer to a different action
    other = await new_client("o")
    r = await boss.post(
        f"/admin/customers/{other.me['customer_id']}/status",
        json={"status": "frozen"},
        headers={"x-step-up-challenge": cid, "x-step-up-code": code},
    )
    assert r.status_code == 403, r.text
    assert (await other.get("/auth/me")).status_code == 200
    # the action it was issued for goes through, exactly once
    r = await boss.post(
        f"/admin/customers/{victim.me['customer_id']}/status",
        json={"status": "frozen"},
        headers={"x-step-up-challenge": cid, "x-step-up-code": code},
    )
    assert r.status_code == 200, r.text
    assert (await victim.get("/auth/me")).status_code == 401  # sessions dropped
    r = await boss.post(
        f"/admin/customers/{victim.me['customer_id']}/status",
        json={"status": "active"},
        headers={"x-step-up-challenge": cid, "x-step-up-code": code},
    )
    assert r.status_code in (403, 410)  # spent (or, for a changed body, a different action)


async def test_system_accounts_cannot_be_frozen_or_paid(new_client, admin, fund, engine):
    a = await new_client("sys")
    await fund(a, 100)
    async with engine.connect() as conn:
        sys_id = (
            await conn.execute(
                text(
                    "SELECT account_id FROM accounts WHERE owner_kind='system' AND kind='clearing_inbound'"
                )
            )
        ).scalar_one()
    r = await admin.post(f"/admin/accounts/{sys_id}/status", json={"status": "frozen"})
    assert r.status_code == 400
    r = await a.post(
        "/api/transfers", json={"from_account": a.checking, "to": str(sys_id), "amount": "10"}
    )
    assert r.status_code == 404


async def test_link_payment_from_another_account_is_refused(new_client, fake, engine):  # noqa: F811
    victim = await new_client("victim")
    await link_discord(victim)
    await poll()
    ch = (await victim.post("/api/minecraft/link", json={"username": "Victim_1"})).json()
    assert ch["username"] == "Victim_1"
    attacker, steve = uuid32(), uuid32()
    fake.names[attacker] = "Attacker"
    fake.names[steve] = "victim_1"  # Mojang names are matched ignoring case
    t = fake.add(ch["amount"], uuid=attacker)  # right amount, wrong account
    await poll()
    st = (await victim.get("/api/minecraft/link")).json()
    assert st["linked"] is False and st["pending"]["amount"] == ch["amount"]  # still waiting
    async with engine.connect() as conn:
        status = (
            await conn.execute(
                text("SELECT status FROM rail_transactions WHERE external_id=:e"), {"e": str(t)}
            )
        ).scalar_one()
    assert status == "unmatched"  # the attacker's money is parked, not credited to anyone
    fake.add(ch["amount"], uuid=steve)
    await poll()
    st = (await victim.get("/api/minecraft/link")).json()
    assert st["linked"] is True and st["uuid"] == steve


async def test_step_up_codes_are_budgeted_like_resends(new_client, fund):
    a, b = await new_client("spam"), await new_client("b")
    await link_discord(a)
    await fund(a, 100000)
    body = {"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "600"}
    for _ in range(3):
        assert (await a.post("/api/transfers", json=body)).status_code == 202
    r = await a.post("/api/transfers", json=body)
    assert r.status_code == 429 and r.json()["detail"] == "resend_rate_limit"


async def test_idempotency_key_reuse_with_a_different_body_is_refused(new_client, fund):
    a, b = await new_client("idem"), await new_client("b")
    await fund(a, 100)
    hdr = {"idempotency-key": "k-" + secrets.token_hex(4)}
    r1 = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "10"},
        headers=hdr,
    )
    assert r1.status_code == 200 and r1.json()["replayed"] is False
    r2 = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "10"},
        headers=hdr,
    )
    assert r2.status_code == 200 and r2.json()["replayed"] is True
    r3 = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "20"},
        headers=hdr,
    )
    assert r3.status_code == 422
    assert await b.balance(b.checking) == "10.0000"


async def test_partner_requests_cannot_be_replayed(admin, engine):
    r = await admin.post("/admin/rail-clients", json={"client_id": "rp" + secrets.token_hex(3)})
    assert r.status_code == 200, r.text
    cid, secret = r.json()["client_id"], r.json()["secret"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        ts = str(int(time.time()))
        q = "after=0&limit=5"
        headers = {
            "x-rail-client": cid,
            "x-rail-timestamp": ts,
            "x-rail-signature": sign_body(secret, q.encode(), ts),
        }
        first = await http.get("/rail/v1/transactions?" + q, headers=headers)
        assert first.status_code == 200, first.text
        again = await http.get("/rail/v1/transactions?" + q, headers=headers)
        assert again.status_code == 401 and again.json()["detail"] == "replayed request"


async def test_security_headers_and_statement_access(new_client, fund, engine):
    a, b = await new_client("hdr"), await new_client("peek")
    r = await a.get("/api/accounts")
    assert (
        r.headers["x-frame-options"] == "DENY"
        and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    )
    assert r.headers["cache-control"] == "no-store"
    await fund(a, 5)
    async with engine.begin() as conn:
        tok = (
            await conn.execute(
                text(
                    "INSERT INTO statements (account_id, period_start, period_end, opening, closing, lines, token) "
                    "VALUES (CAST(:a AS uuid), '2026-01-01', '2026-01-31', 0, 5, '[]', :t) RETURNING token"
                ),
                {"a": a.checking, "t": "st-" + secrets.token_hex(8)},
            )
        ).scalar_one()
    assert (await a.get(f"/api/statements/{tok}")).status_code == 200
    assert (await b.get(f"/api/statements/{tok}")).status_code == 404
    anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    assert (await anon.get(f"/api/statements/{tok}")).status_code == 401
    await anon.aclose()


async def test_cards_store_only_keyed_hashes(new_client, fund, engine):
    a = await new_client("card")
    await fund(a, 50)
    r = await a.post("/api/cards", json={"account_id": a.checking})
    assert r.status_code == 200, r.text
    pan = r.json()["number"]
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT pan, pan_hash, cvv_hash FROM cards WHERE card_id=CAST(:c AS uuid)"),
                {"c": r.json()["card_id"]},
            )
        ).first()
    assert row[0] is None and pan not in json.dumps(list(row[1:])) and row[2].startswith("v2:")


async def test_daily_limit_holds_after_posting(new_client, admin, fund):
    a, b = await new_client("lim"), await new_client("b")
    await fund(a, 1000)
    r = await admin.post(f"/admin/accounts/{a.checking}/limits", json={"daily_out_limit": "100"})
    assert r.status_code == 200, r.text
    assert (
        await a.post(
            "/api/transfers",
            json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "60"},
        )
    ).status_code == 200
    r = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "60"},
    )
    assert r.status_code == 429
    assert await a.balance(a.checking) == "940.0000"  # the refused transfer left no trace
    assert Decimal(await b.balance(b.checking)) == 60
