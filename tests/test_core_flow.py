import secrets
from decimal import Decimal

from sqlalchemy import text

from app import db
from tests.fakes import dm_code


async def link_discord(c):
    """Give a dev-login customer a Discord id, as if they had signed in with Discord, so step-up
    codes can be DM'd to them (see conftest.DMS)."""
    c.discord_id = str(secrets.randbelow(10**18))
    async with db.engine.begin() as conn:
        await conn.execute(
            text("UPDATE customers SET discord_id = :d WHERE handle = :h"),
            {"d": c.discord_id, "h": c.me["handle"]},
        )
    c.me["discord"] = True


async def confirm_step_up(c, challenge_id: str):
    return await c.post(
        "/api/step-up/confirm", json={"challenge_id": challenge_id, "code": dm_code(c.discord_id)}
    )


async def test_signup_creates_checking_and_savings(new_client):
    a = await new_client("alice")
    kinds = sorted(x["kind"] for x in (await a.get("/api/accounts")).json())
    assert kinds == ["checking", "savings"]
    assert all(
        x["number"].startswith("4") and len(x["number"]) == 10
        for x in (await a.get("/api/accounts")).json()
    )


async def test_transfer_by_handle_and_number_and_idempotency(new_client, fund):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 100)
    body = {
        "from_account": a.checking,
        "to": "@" + b.me["handle"],
        "amount": "30.50",
        "memo": "lunch",
    }
    key = {"Idempotency-Key": secrets.token_hex(6)}
    r1 = await a.post("/api/transfers", json=body, headers=key)
    r2 = await a.post("/api/transfers", json=body, headers=key)
    assert r1.status_code == 200 and r2.json()["replayed"] is True
    assert r1.json()["journal_id"] == r2.json()["journal_id"]
    assert await a.balance(a.checking) == "69.5000"
    assert await b.balance(b.checking) == "30.5000"
    # by account number
    r = await a.post(
        "/api/transfers", json={**body, "to": b.accounts["checking"]["number"], "amount": "1"}
    )
    assert r.status_code == 200


async def test_overdraft_and_unknown_destination_rejected(new_client, fund):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 10)
    r = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "11"},
    )
    assert r.status_code == 400 and "insufficient" in r.text
    r = await a.post(
        "/api/transfers", json={"from_account": a.checking, "to": "@nobody_here_x", "amount": "1"}
    )
    assert r.status_code == 404
    assert await a.balance(a.checking) == "10.0000"


async def test_cannot_touch_someone_elses_account(new_client, fund):
    a, b = await new_client("alice"), await new_client("mallory")
    await fund(a, 100)
    # mallory tries to spend alice's account, read its history, rename it
    r = await b.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "50"},
    )
    assert r.status_code == 404
    assert (await b.get(f"/api/accounts/{a.checking}/history")).status_code == 404
    assert (
        await b.http.patch(f"/api/accounts/{a.checking}", json={"nickname": "x"})
    ).status_code == 404
    assert await a.balance(a.checking) == "100.0000"


async def test_step_up_required_for_large_external_transfer(new_client, fund):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 2000)
    body = {"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "800"}
    r = await a.post("/api/transfers", json=body)
    assert r.status_code == 403 and "Discord" in r.text  # prototype login: nowhere to DM a code
    await link_discord(a)
    await a.refresh()
    r = await a.post("/api/transfers", json=body)
    assert r.status_code == 202 and r.json()["status"] == "step_up_required"
    cid = r.json()["challenge_id"]
    from tests.fakes import DMS

    assert DMS[-1][0] == a.discord_id and "800" in DMS[-1][1] and b.me["handle"] in DMS[-1][1]
    code = dm_code(a.discord_id)
    bad = "000000" if code != "000000" else "111111"
    bad = await a.post("/api/step-up/confirm", json={"challenge_id": cid, "code": bad})
    assert bad.status_code == 401 and bad.json()["detail"] == "bad_code"
    assert await b.balance(b.checking) == "0"
    ok = await confirm_step_up(a, cid)
    assert ok.status_code == 200 and ok.json()["status"] == "posted"
    assert await b.balance(b.checking) == "800.0000"
    # a challenge cannot be replayed
    again = await confirm_step_up(a, cid)
    assert again.status_code == 410 and again.json()["detail"] == "already_used"


async def test_step_up_code_belongs_to_its_customer_and_resend_replaces_it(new_client, fund):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 2000)
    await link_discord(a)
    await link_discord(b)
    body = {"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "700"}
    cid = (await a.post("/api/transfers", json=body)).json()["challenge_id"]
    # bob holds a's challenge id and code: still unknown to him
    r = await b.post(
        "/api/step-up/confirm", json={"challenge_id": cid, "code": dm_code(a.discord_id)}
    )
    assert r.status_code == 410 and r.json()["detail"] == "unknown"
    old_code = dm_code(a.discord_id)
    new = (await a.post("/api/step-up/resend", json={"challenge_id": cid})).json()["challenge_id"]
    assert new != cid
    assert (await confirm_step_up(a, cid)).status_code == 410  # old challenge is gone
    r = await a.post("/api/step-up/confirm", json={"challenge_id": new, "code": old_code})
    assert r.status_code in (200, 401)  # a fresh code; equal to the old one 1 in a million
    if r.status_code == 401:
        assert (await confirm_step_up(a, new)).status_code == 200
    assert await b.balance(b.checking) == "700.0000"


async def test_step_up_not_needed_between_own_accounts(new_client, fund):
    a = await new_client("alice")
    await fund(a, 2000)
    r = await a.post(
        "/api/transfers",
        json={
            "from_account": a.checking,
            "to": a.accounts["savings"]["account_id"],
            "amount": "900",
        },
    )
    assert r.status_code == 200


async def test_step_up_challenge_locks_after_five_bad_codes(new_client, fund):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 2000)
    await link_discord(a)
    await a.refresh()
    r = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "600"},
    )
    cid = r.json()["challenge_id"]
    wrong = "111111" if dm_code(a.discord_id) != "111111" else "222222"
    for i in range(5):  # the fifth wrong code itself reports the lockout, as on the Exchange
        r = await a.post("/api/step-up/confirm", json={"challenge_id": cid, "code": wrong})
        assert r.status_code == (429 if i == 4 else 401)
    r = await confirm_step_up(a, cid)
    assert r.status_code == 429 and r.json()["detail"] == "too_many_attempts"
    assert await b.balance(b.checking) == "0"


async def test_daily_limit(new_client, fund, engine):
    from sqlalchemy import text

    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 400)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE accounts SET daily_out_limit=100 WHERE account_id=CAST(:a AS uuid)"),
            {"a": a.checking},
        )
    body = {"from_account": a.checking, "to": "@" + b.me["handle"]}
    assert (await a.post("/api/transfers", json={**body, "amount": "80"})).status_code == 200
    assert (await a.post("/api/transfers", json={**body, "amount": "30"})).status_code == 429


async def test_history_shows_counterparty(new_client, fund):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 50)
    await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "5", "memo": "hi"},
    )
    h = (await a.get(f"/api/accounts/{a.checking}/history")).json()
    assert (
        h[0]["kind"] == "transfer"
        and h[0]["other"] == b.me["handle"]
        and Decimal(h[0]["amount"]) == -5
    )


async def test_payees_crud(new_client):
    a, b = await new_client("alice"), await new_client("bob")
    assert (
        await a.post("/api/payees", json={"to": "@" + b.me["handle"], "label": "Bob"})
    ).status_code == 200
    ps = (await a.get("/api/payees")).json()
    assert [p["label"] for p in ps] == ["Bob"]
    assert (await b.get("/api/payees")).json() == []
    await b.http.delete(f"/api/payees/{ps[0]['payee_id']}")  # someone else's: no effect
    assert len((await a.get("/api/payees")).json()) == 1
    await a.http.delete(f"/api/payees/{ps[0]['payee_id']}")
    assert (await a.get("/api/payees")).json() == []


async def test_security_headers_and_csrf(new_client):
    a = await new_client("alice")
    # cross-origin write with a valid cookie is refused
    r = await a.http.post(
        "/api/payees", json={"to": "@x", "label": "x"}, headers={"origin": "https://evil.example"}
    )
    assert r.status_code == 403
    # form-encoded writes are refused (cannot be sent cross-site as JSON)
    r = await a.http.post(
        "/api/payees",
        content="to=@x&label=x",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 415
    # unauthenticated
    import httpx

    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as anon:
        assert (await anon.get("/api/accounts")).status_code == 401
        assert (await anon.get("/admin/summary")).status_code == 401
    assert (await a.get("/admin/summary")).status_code == 403  # signed in but not admin


async def test_hidden_customer_cannot_be_paid_by_handle(new_client, fund):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 100)
    assert b.me["visible"] is True
    send = {"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "5"}
    assert (await a.post("/api/transfers", json=send)).status_code == 200
    r = await b.http.patch("/auth/me", json={"visible": False})
    assert r.status_code == 200 and r.json()["visible"] is False
    assert (await b.get("/auth/me")).json()["visible"] is False
    # @handle now reads as not found; the account number still works
    assert (await a.post("/api/transfers", json=send)).status_code == 404
    r = await a.post("/api/transfers", json={**send, "to": b.accounts["checking"]["number"]})
    assert r.status_code == 200
    others = {x["other"] for x in (await a.get(f"/api/accounts/{a.checking}/history")).json()}
    assert b.me["handle"] not in others and "private" in others
    # bob still sees alice by name
    hist = (await b.get(f"/api/accounts/{b.checking}/history")).json()
    assert all(x["other"] != "private" for x in hist)
    await b.http.patch("/auth/me", json={"visible": True})
    assert (await a.post("/api/transfers", json=send)).status_code == 200
