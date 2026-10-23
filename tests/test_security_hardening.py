"""Regression tests from the security review: every outflow path that a direct payment would
step up is stepped up too, and a journal can be reversed only once."""

import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app import db
from app.services import jobs, rails
from tests.fakes import DMS
from tests.test_business import alias
from tests.test_core_flow import confirm_step_up, link_discord


async def test_scheduled_payment_to_someone_else_needs_a_code(new_client, fund):
    a, b = await new_client("sched"), await new_client("payee")
    await link_discord(a)
    await fund(a, 1000)
    first = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    body = {
        "from_account": a.checking,
        "to": "@" + b.me["handle"],
        "amount": "800",
        "frequency": "once",
        "first_run": first,
    }
    r = await a.post("/api/schedules", json=body)
    assert r.status_code == 202 and r.json()["status"] == "step_up_required", r.text
    assert "800" in DMS[-1][1] and b.me["handle"] in DMS[-1][1]
    assert not (await a.get("/api/schedules")).json()  # nothing scheduled until confirmed
    ok = await confirm_step_up(a, r.json()["challenge_id"])
    assert ok.status_code == 200 and ok.json()["schedule_id"], ok.text
    async with db.engine.begin() as conn:
        await jobs.run_scheduled(conn, datetime.now(UTC))
    assert await b.balance(b.checking) == "800.0000"
    # Between your own accounts no code is needed, as for a direct transfer.
    own = await a.post(
        "/api/schedules", json={**body, "to": a.accounts["savings"]["number"], "amount": "100"}
    )
    assert own.status_code == 200 and own.json()["schedule_id"]


async def test_checkout_payment_from_account_needs_a_code(new_client, fund):
    a, m = await new_client("payer"), await new_client("merchant")
    await link_discord(a)
    await fund(a, 1000)
    org = (
        await m.post(
            "/api/orgs",
            json={
                "name": "Shop",
                "handle": "shop" + secrets.token_hex(3),
                "business_name": alias(),
            },
        )
    ).json()
    key = (
        await m.post("/api/keys", json={"org_id": org["org_id"], "scopes": ["merchant:checkout"]})
    ).json()["api_key"]
    token = (
        await m.http.post(
            "/merchant/v1/checkouts",
            json={"amount": "900"},
            headers={"authorization": f"Bearer {key}"},
        )
    ).json()["token"]
    r = await a.post(f"/api/checkouts/{token}/pay", json={"from_account": a.checking})
    assert r.status_code == 202 and r.json()["status"] == "step_up_required", r.text
    assert await a.balance(a.checking) == "1000.0000"
    ok = await confirm_step_up(a, r.json()["challenge_id"])
    assert ok.status_code == 200 and ok.json()["status"] == "paid", ok.text
    assert await a.balance(a.checking) == "100.0000"
    # Small checkouts still pay straight through.
    token2 = (
        await m.http.post(
            "/merchant/v1/checkouts",
            json={"amount": "20"},
            headers={"authorization": f"Bearer {key}"},
        )
    ).json()["token"]
    r2 = await a.post(f"/api/checkouts/{token2}/pay", json={"from_account": a.checking})
    assert r2.status_code == 200 and r2.json()["status"] == "paid"


async def test_closing_an_account_to_someone_else_steps_up(new_client, fund):
    a, b = await new_client("closer"), await new_client("sweep")
    await link_discord(a)
    await fund(a, 600)
    assert (await a.post("/api/accounts", json={"kind": "checking"})).status_code == 200
    r = await a.post(f"/api/accounts/{a.checking}/close", json={"sweep_to": "@" + b.me["handle"]})
    assert r.status_code == 202 and r.json()["status"] == "step_up_required", r.text
    ok = await confirm_step_up(a, r.json()["challenge_id"])
    assert ok.status_code == 200 and ok.json()["status"] == "closed", ok.text
    assert await b.balance(b.checking) == "600.0000"


async def test_a_journal_reverses_only_once(new_client, admin, fund, engine, monkeypatch):
    c = await new_client("dbl")
    await fund(c, 300)

    async def boom(*a, **k):
        raise TimeoutError("read timed out")

    monkeypatch.setattr(rails.get_rail("mock"), "withdraw", boom)
    wid = (
        await c.post(
            "/api/withdrawals",
            json={"account_id": c.checking, "rail": "mock", "destination": "x", "amount": "60"},
        )
    ).json()["withdrawal_id"]
    await rails.process_withdrawals(limit=10_000)  # past any backlog other tests left behind
    r = await admin.post(f"/admin/withdrawals/{wid}/resolve", json={"outcome": "refund"})
    assert r.json()["status"] == "failed" and await c.balance(c.checking) == "300.0000"
    async with engine.connect() as conn:
        jid = (
            await conn.execute(
                text("SELECT journal_id FROM withdrawals WHERE withdrawal_id=CAST(:w AS uuid)"),
                {"w": wid},
            )
        ).scalar_one()
    again = await admin.post(f"/admin/journals/{jid}/reverse")
    assert again.status_code == 409, again.text
    assert await c.balance(c.checking) == "300.0000"
