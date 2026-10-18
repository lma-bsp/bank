import json
import secrets
import time
from decimal import Decimal

import httpx
from sqlalchemy import text

from app.main import app
from app.security import sign_body
from app.services import rails


async def test_deposit_credited_once_and_unmatched_resolved(new_client, admin, engine):
    c = await new_client("dep")
    ext = "tx-" + secrets.token_hex(4)
    async with engine.begin() as conn:
        r1 = await rails.credit_deposit(
            conn,
            rail="mock",
            external_id=ext,
            amount=Decimal("25"),
            reference=c.accounts["checking"]["number"],
        )
        r2 = await rails.credit_deposit(
            conn,
            rail="mock",
            external_id=ext,
            amount=Decimal("25"),
            reference=c.accounts["checking"]["number"],
        )
    assert (r1, r2) == ("credited", "duplicate")
    assert await c.balance(c.checking) == "25.0000"
    # a deposit that names nothing we know is parked, not guessed at
    ext2 = "tx-" + secrets.token_hex(4)
    async with engine.begin() as conn:
        assert (
            await rails.credit_deposit(
                conn, rail="mock", external_id=ext2, amount=Decimal("10"), reference="who knows"
            )
            == "unmatched"
        )
    assert any(
        x["external_id"] == ext2 for x in (await admin.get("/admin/deposits/unmatched")).json()
    )
    r = await admin.post(
        "/admin/deposits/resolve",
        json={"rail": "mock", "external_id": ext2, "destination": "@" + c.me["handle"]},
    )
    assert r.json()["status"] == "credited" and await c.balance(c.checking) == "35.0000"
    again = await admin.post(
        "/admin/deposits/resolve",
        json={"rail": "mock", "external_id": ext2, "destination": "@" + c.me["handle"]},
    )
    assert again.status_code == 409 and await c.balance(c.checking) == "35.0000"


async def withdraw(c, amount, rail="mock"):
    return await c.post(
        "/api/withdrawals",
        json={
            "account_id": c.checking,
            "rail": rail,
            "destination": "player123",
            "amount": str(amount),
        },
    )


async def wd_status(engine, wid):
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT status FROM withdrawals WHERE withdrawal_id=CAST(:w AS uuid)"),
                {"w": wid},
            )
        ).scalar_one()


async def test_withdrawal_success_failure_and_ambiguous(
    new_client, admin, fund, engine, monkeypatch
):
    c = await new_client("wd")
    await fund(c, 300)
    # success
    wid = (await withdraw(c, 50)).json()["withdrawal_id"]
    assert await c.balance(c.checking) == "250.0000"  # money leaves immediately
    await rails.process_withdrawals()
    assert await wd_status(engine, wid) == "completed"
    # definitive failure -> reversed
    rail = rails.get_rail("mock")

    async def definitive(*a, **k):
        return rails.WithdrawResult(
            ok=False, safe_to_reverse=True, error="rejected: bad destination"
        )

    monkeypatch.setattr(rail, "withdraw", definitive)
    wid2 = (await withdraw(c, 40)).json()["withdrawal_id"]
    await rails.process_withdrawals()
    assert await wd_status(engine, wid2) == "failed" and await c.balance(c.checking) == "250.0000"

    # ambiguous (timeout) -> parked and NOT refunded
    async def boom(*a, **k):
        raise TimeoutError("read timed out")

    monkeypatch.setattr(rail, "withdraw", boom)
    wid3 = (await withdraw(c, 60)).json()["withdrawal_id"]
    await rails.process_withdrawals()
    assert await wd_status(engine, wid3) == "held" and await c.balance(c.checking) == "190.0000"
    await rails.process_withdrawals()  # a second pass must not touch it
    assert await wd_status(engine, wid3) == "held"
    assert any(x["withdrawal_id"] == wid3 for x in (await admin.get("/admin/withdrawals")).json())
    assert (
        await c.post(f"/admin/withdrawals/{wid3}/resolve", json={"outcome": "refund"})
    ).status_code == 403
    r = await admin.post(f"/admin/withdrawals/{wid3}/resolve", json={"outcome": "refund"})
    assert r.json()["status"] == "failed" and await c.balance(c.checking) == "250.0000"
    assert (
        await admin.post(f"/admin/withdrawals/{wid3}/resolve", json={"outcome": "refund"})
    ).status_code == 409


async def test_withdrawal_checks(new_client, fund):
    c, other = await new_client("wd"), await new_client("other")
    await fund(c, 100)
    assert (await withdraw(c, 500)).status_code in (400, 403)  # over balance or needs 2FA
    assert (await withdraw(c, 150)).status_code == 400
    assert (await withdraw(c, 10, rail="nope")).status_code == 400
    r = await other.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "mock", "destination": "x", "amount": "5"},
    )
    assert r.status_code == 404  # not your account
    assert await c.balance(c.checking) == "100.0000"


# --- partner (Exchange) API ----------------------------------------------------------------


class Partner:
    def __init__(self, client_id, secret):
        self.id, self.secret = client_id, secret
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )

    def headers(self, body: bytes, ts=None, secret=None):
        ts = ts or str(int(time.time()))
        return {
            "x-rail-client": self.id,
            "x-rail-timestamp": ts,
            "x-rail-signature": sign_body(secret or self.secret, body, ts),
        }

    async def get(self, path, query="", **kw):
        return await self.http.get(
            path + ("?" + query if query else ""), headers=self.headers(query.encode()), **kw
        )

    async def post(self, path, payload, **kw):
        body = json.dumps(payload).encode()
        h = {**self.headers(body, **kw), "content-type": "application/json"}
        return await self.http.post(path, content=body, headers=h)


async def make_partner(admin):
    cid = "exch_" + secrets.token_hex(3)
    r = await admin.post(
        "/admin/rail-clients",
        json={
            "client_id": cid,
            "label": "Exchange",
            "webhook_url": "https://exchange.example/hook",
        },
    )
    assert r.status_code == 200, r.text
    return Partner(cid, r.json()["secret"]), r.json()["settlement_account_id"]


async def test_partner_deposit_balance_payout_and_replay(new_client, admin, fund):
    p, settle = await make_partner(admin)
    user = await new_client("trader")
    await fund(user, 200)
    # user sends money to the Exchange's settlement account; partner sees it
    await user.post(
        "/api/transfers",
        json={
            "from_account": user.checking,
            "to": settle,
            "amount": "120",
            "memo": "exchange-user-77",
        },
    )
    assert (await p.get("/rail/v1/balance")).json()["balance"] == "120.0000"
    tx = (await p.get("/rail/v1/transactions", "after=0")).json()
    assert tx["items"][0]["memo"] == "exchange-user-77" and tx["items"][0]["amount"] == "120.0000"
    assert tx["items"][0]["counterparty"] == user.me["handle"]
    assert (await p.get("/rail/v1/transactions", f"after={tx['next']}")).json()["items"] == []
    # partner pays a user out; same idempotency key is replayed, not repeated
    body = {
        "destination": "@" + user.me["handle"],
        "amount": "50",
        "idempotency_key": "payout-0001",
    }
    r1, r2 = await p.post("/rail/v1/payouts", body), await p.post("/rail/v1/payouts", body)
    assert r1.status_code == r2.status_code == 200 and r2.json()["replayed"] is True
    assert r1.json()["journal_id"] == r2.json()["journal_id"]
    assert (await p.get("/rail/v1/balance")).json()["balance"] == "70.0000"
    assert await user.balance(user.checking) == "130.0000"
    # the settlement account cannot go negative
    r = await p.post(
        "/rail/v1/payouts", {**body, "amount": "999", "idempotency_key": "payout-0002"}
    )
    assert r.status_code == 400


async def test_partner_auth_rejections(admin):
    p, _ = await make_partner(admin)
    body = {"destination": "@x", "amount": "1", "idempotency_key": "payout-0001"}
    raw = json.dumps(body).encode()
    ok_ts = str(int(time.time()))
    cases = [
        ("bad secret", p.headers(raw, secret="nope")),
        ("stale timestamp", p.headers(raw, ts=str(int(time.time()) - 3600))),
        ("unknown client", {**p.headers(raw), "x-rail-client": "ghost"}),
        ("tampered body", {**p.headers(b"{}", ts=ok_ts)}),
        ("no headers", {}),
    ]
    for label, h in cases:
        r = await p.http.post(
            "/rail/v1/payouts", content=raw, headers={**h, "content-type": "application/json"}
        )
        assert r.status_code == 401, label
    assert (await p.http.get("/rail/v1/balance")).status_code == 401


async def test_partner_webhook_event_emitted_on_deposit(new_client, admin, fund, engine):
    p, settle = await make_partner(admin)
    user = await new_client("trader")
    await fund(user, 40)
    await user.post(
        "/api/transfers",
        json={"from_account": user.checking, "to": settle, "amount": "15", "memo": "u-9"},
    )
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT e.type, e.payload FROM webhook_events e JOIN webhook_endpoints w USING (endpoint_id) "
                    "WHERE w.owner_kind='rail_client' AND w.owner_id=:c"
                ),
                {"c": p.id},
            )
        ).all()
    assert [r[0] for r in rows] == ["deposit.received"] and rows[0][1]["memo"] == "u-9"
