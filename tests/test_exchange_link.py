"""BANK. <-> Exchange link: linking from either side, link_ref on the partner feed, send and pull.

The Exchange is tests.fakes.FakeExchange behind exchange_client.transport. The `exchange` rail
client and its settlement account are shared by every run against bank_test, so feeds are read
from the current end and balances compared before and after."""

import json
import secrets
import time
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import text

from app.auth import Customer
from app.config import settings
from app.services import exchange_client, exchange_link, partners, settings_admin
from tests.fakes import DMS, FakeExchange
from tests.test_core_flow import confirm_step_up, link_discord
from tests.test_rails import Partner

SECRET = "xbs_" + secrets.token_hex(16)


@pytest.fixture
def fake(monkeypatch):
    f = FakeExchange(SECRET)
    monkeypatch.setattr(settings, "exchange_api_url", "http://exchange.test")
    monkeypatch.setattr(settings, "exchange_secret", SECRET)
    monkeypatch.setattr(exchange_client, "transport", f.transport())
    return f


@pytest.fixture
async def flags_on(engine):
    async with engine.begin() as c:
        await settings_admin.save_exchange_settings(
            c, {"enabled": True, "deposits": True, "pulls": True, "secured_loans": True}
        )


@pytest.fixture
async def partner(engine):
    """The Exchange calling /rail/v1 as the `exchange` rail client."""
    async with engine.begin() as c:
        await partners.ensure_exchange(c, actor_kind="system", actor_id=None)
        secret, enabled, acct, number = (
            await c.execute(
                text(
                    "SELECT r.secret, r.enabled, r.account_id, a.number FROM rail_clients r "
                    "JOIN accounts a USING (account_id) WHERE r.client_id='exchange'"
                )
            )
        ).one()
    assert enabled
    p = Partner("exchange", secret)
    p.account_id, p.number = str(acct), number
    return p


async def linked_customer(new_client, fake, partner, prefix="tse"):
    """A Discord customer whose checking is linked to the Exchange (started on the Exchange)."""
    c = await new_client(prefix)
    await link_discord(c)
    fake.users[c.discord_id] = {"exchange_account_id": f"ex-{c.discord_id}", "username": c.name}
    c.link_ref = "r" + secrets.token_hex(6)
    r = await partner.post(
        "/rail/v1/exchange-links",
        {
            "link_id": str(UUID(bytes=secrets.token_bytes(16), version=4)),
            "link_ref": c.link_ref,
            "discord_id": c.discord_id,
            "exchange_account_id": f"ex-{c.discord_id}",
            "account_number": c.accounts["checking"]["number"],
        },
    )
    assert r.status_code == 200, r.text
    c.link_id = r.json()["link_id"]
    return c


async def as_customer(conn, c) -> Customer:
    """The signed-in customer, for calling services directly."""
    uid = (
        await conn.execute(
            text("SELECT customer_id FROM customers WHERE handle=:h"), {"h": c.me["handle"]}
        )
    ).scalar_one()
    return Customer(uid, c.me["handle"], c.name, "customer", c.discord_id)


async def last_posting(engine, account_id) -> int:
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT COALESCE(MAX(posting_id), 0) FROM postings WHERE account_id=:a"),
                {"a": account_id},
            )
        ).scalar_one()


# --- linking --------------------------------------------------------------------------------


async def test_link_started_at_bank(new_client, fake, flags_on, engine):
    c = await new_client("lnk")
    await link_discord(c)
    # no Exchange account for this Discord id
    r = await c.post("/api/exchange/link", json={"account_id": c.checking})
    assert r.status_code == 404, r.text
    fake.users[c.discord_id] = {"exchange_account_id": "ex-1", "username": "Steve"}
    r = await c.post("/api/exchange/link", json={"account_id": c.checking})
    assert r.status_code == 202 and r.json()["status"] == "step_up_required", r.text
    assert "Steve" in [m for d, m in DMS if d == c.discord_id][-1]
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 200 and r.json()["status"] == "active", r.text
    sent = next(b for m, route, b in fake.calls if (m, route) == ("POST", "/links"))
    assert sent["discord_id"] == c.discord_id
    assert sent["account_number"] == c.accounts["checking"]["number"]
    assert sent["exchange_account_id"] == "ex-1" and sent["link_ref"] == r.json()["link_ref"]
    st = (await c.get("/api/exchange")).json()
    assert (
        st["link"]["status"] == "active" and st["link"]["deposit_memo"] == "TSE:" + sent["link_ref"]
    )
    # one link per customer
    assert (await c.post("/api/exchange/link", json={"account_id": c.checking})).status_code == 409
    # an org account or someone else's account cannot be linked
    other = await new_client("lnk2")
    await link_discord(other)
    r = await other.post("/api/exchange/link", json={"account_id": c.checking})
    assert r.status_code == 404
    # unlinking takes a code too
    r = await c.post("/api/exchange/unlink")
    assert r.status_code == 202
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.json() == {"status": "revoked"}
    assert ("POST", f"/links/{sent['link_id']}/revoke") in [(m, rt) for m, rt, _ in fake.calls]
    assert (await c.get("/api/exchange")).json()["link"] is None


async def test_link_refused_when_exchange_says_mismatch(new_client, fake, flags_on):
    c = await new_client("lnkmm")
    await link_discord(c)
    fake.users[c.discord_id] = {"exchange_account_id": "ex-2"}
    r = await c.post("/api/exchange/link", json={"account_id": c.checking})
    del fake.users[c.discord_id]  # the Exchange's own Discord check now fails
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 409 and "discord_mismatch" in r.text
    assert (await c.get("/api/exchange")).json()["link"] is None


async def test_link_started_on_exchange(new_client, fake, flags_on, partner, engine):
    c = await new_client("xlnk")
    await link_discord(c)
    r = await partner.post("/rail/v1/exchange-links/resolve", {"discord_id": c.discord_id})
    assert r.status_code == 200, r.text
    nums = {a["account_number"]: a["kind"] for a in r.json()["accounts"]}
    assert nums == {
        c.accounts["checking"]["number"]: "checking",
        c.accounts["savings"]["number"]: "savings",
    }
    unknown = await partner.post("/rail/v1/exchange-links/resolve", {"discord_id": "99999"})
    assert unknown.status_code == 404
    body = {
        "link_id": "6a4b6a43-55bb-4a32-9d3e-" + secrets.token_hex(6),
        "link_ref": "x" + secrets.token_hex(6),
        "discord_id": c.discord_id,
        "exchange_account_id": "ex-9",
        "account_number": c.accounts["savings"]["number"],
    }
    # a Discord id that is not the account owner's is refused
    bad = await partner.post("/rail/v1/exchange-links", {**body, "discord_id": "123456789"})
    assert bad.status_code == 409 and "discord_mismatch" in bad.text
    r = await partner.post("/rail/v1/exchange-links", body)
    assert r.status_code == 200 and r.json()["status"] == "active", r.text
    assert "now linked" in DMS[-1][1]
    # replay (another second, so it is not refused as a replayed signature) is idempotent
    again = await partner.post("/rail/v1/exchange-links", body, ts=str(int(time.time()) - 10))
    assert again.status_code == 200 and again.json()["link_ref"] == body["link_ref"]
    other = await partner.post(
        "/rail/v1/exchange-links",
        {
            **body,
            "link_id": "6a4b6a43-55bb-4a32-9d3e-" + secrets.token_hex(6),
            "link_ref": "y" + secrets.token_hex(6),
        },
    )
    assert other.status_code == 409  # one live link per customer
    st = (await c.get("/api/exchange")).json()["link"]
    assert st["status"] == "active" and st["initiated_by"] == "exchange"
    assert st["account_number"] == c.accounts["savings"]["number"]
    # only the Exchange's own client may use these routes
    from tests.test_rails import make_partner

    other_client, _ = await make_partner(await _admin(new_client, engine))
    r = await other_client.post("/rail/v1/exchange-links/resolve", {"discord_id": c.discord_id})
    assert r.status_code == 403
    r = await partner.post(f"/rail/v1/exchange-links/{body['link_id']}/revoke", {"n": secrets.token_hex(6)})
    assert r.status_code == 200 and r.json()["status"] == "revoked"
    assert (await c.get("/api/exchange")).json()["link"] is None


async def _admin(new_client, engine):
    a = await new_client("xadm")
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE customers SET role='admin' WHERE handle=:h"), {"h": a.me["handle"]}
        )
    return a


async def test_dev_login_customers_are_refused(new_client, fake, flags_on, partner):
    c = await new_client("xdev")  # prototype login: no Discord id
    r = await c.post("/api/exchange/link", json={"account_id": c.checking})
    assert r.status_code == 403 and "Discord" in r.text
    r = await partner.post(
        "/rail/v1/exchange-links",
        {
            "link_id": "7a4b6a43-55bb-4a32-9d3e-" + secrets.token_hex(6),
            "link_ref": "d" + secrets.token_hex(6),
            "discord_id": "1234567890",
            "account_number": c.accounts["checking"]["number"],
        },
    )
    assert r.status_code == 409 and "discord_mismatch" in r.text


async def test_flags_and_page_gate(new_client, fake, engine, admin):
    c = await new_client("xflag")
    await link_discord(c)
    async with engine.begin() as conn:
        before = await settings_admin.exchange_settings(conn)
        await settings_admin.save_exchange_settings(conn, {**before, "enabled": False})
    try:
        r = await c.post("/api/exchange/link", json={"account_id": c.checking})
        assert r.status_code == 403
        cfg = (await admin.get("/admin/exchange-settings")).json()
        assert cfg["enabled"] is False and cfg["configured"] is True
    finally:
        async with engine.begin() as conn:
            await settings_admin.save_exchange_settings(conn, {**before, "enabled": True})
    r = await admin.http.put(
        "/admin/exchange-settings",
        json={"enabled": True, "deposits": True, "pulls": True, "secured_loans": True},
    )
    assert r.status_code == 200 and r.json()["pulls"] is True
    assert (await c.get("/auth/config")).json()["exchange"]["enabled"] is True


# --- link_ref on the partner feed, and send -----------------------------------------------


async def test_link_ref_only_for_linked_senders(new_client, fake, flags_on, partner, fund, engine):
    c = await linked_customer(new_client, fake, partner)
    stranger = await new_client("plain")
    await fund(c, 100)
    await fund(stranger, 100)
    after = await last_posting(engine, partner.account_id)
    r = await c.post("/api/exchange/send", json={"amount": "40"})
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    # a plain transfer to the settlement account, even with a TSE: memo, carries no link_ref
    r = await stranger.post(
        "/api/transfers",
        json={
            "from_account": stranger.checking,
            "to": partner.number,
            "amount": "7",
            "memo": f"TSE:{c.link_ref}",
        },
    )
    assert r.status_code == 200, r.text
    feed = (await partner.get("/rail/v1/transactions", f"after={after}&limit=500")).json()["items"]
    mine = [i for i in feed if i["memo"] == f"TSE:{c.link_ref}"]
    assert {(i["amount"], i["link_ref"]) for i in mine} == {
        ("40.0000", c.link_ref),
        ("7.0000", None),
    }
    # once the link is gone, the same customer's money carries no link_ref either
    await partner.post(f"/rail/v1/exchange-links/{c.link_id}/revoke", {"n": secrets.token_hex(6)})
    after = await last_posting(engine, partner.account_id)
    await c.post(
        "/api/transfers", json={"from_account": c.checking, "to": partner.number, "amount": "1"}
    )
    feed = (await partner.get("/rail/v1/transactions", f"after={after}&limit=500")).json()["items"]
    assert [i["link_ref"] for i in feed if i["amount"] == "1.0000"] == [None]


async def test_send_memo_fee_and_step_up(new_client, fake, flags_on, partner, fund, engine):
    c = await linked_customer(new_client, fake, partner)
    await fund(c, 2000)
    # Above the threshold a send needs a code; it then runs at /step-up/confirm.
    r = await c.post("/api/exchange/send", json={"amount": "600"})
    assert r.status_code == 202, r.text
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 200 and r.json()["status"] == "posted", r.text
    st = (await c.get("/api/exchange")).json()
    assert [(m["direction"], m["amount"], m["status"]) for m in st["moves"]] == [
        ("send", "600.0000", "sent")
    ]
    hist = (await c.get(f"/api/accounts/{c.checking}/history")).json()
    assert hist[0]["memo"] == f"TSE:{c.link_ref}" and hist[0]["amount"] == "-600.0000"
    # The usual transfer fee applies (set in a transaction that is rolled back, so other tests
    # never see the fee).
    async with engine.connect() as conn:
        await conn.execute(
            text("UPDATE account_products SET transfer_fee_flat=1.5 WHERE kind='checking'")
        )
        cust = await as_customer(conn, c)
        out = await exchange_link.send_to_exchange(conn, cust, Decimal("10"), None)
        assert out["status"] == "sent" and out["fee"] == "1.5000"
        bal = (
            await conn.execute(
                text("SELECT balance FROM account_balances WHERE account_id=:a"),
                {"a": UUID(c.checking)},
            )
        ).scalar_one()
        assert bal == Decimal("2000") - 600 - 10 - Decimal("1.5")
        await conn.rollback()
    # Without the flag, nothing is sent.
    async with engine.begin() as conn:
        before = await settings_admin.exchange_settings(conn)
        await settings_admin.save_exchange_settings(conn, {**before, "deposits": False})
    try:
        assert (await c.post("/api/exchange/send", json={"amount": "5"})).status_code == 403
    finally:
        async with engine.begin() as conn:
            await settings_admin.save_exchange_settings(conn, {**before, "deposits": True})


async def test_discord_mismatch_suspends_link(new_client, fake, flags_on, partner, fund, engine):
    c = await linked_customer(new_client, fake, partner)
    await fund(c, 50)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE customers SET discord_id=:d WHERE handle=:h"),
            {"d": str(secrets.randbelow(10**18)), "h": c.me["handle"]},
        )
    r = await c.post("/api/exchange/send", json={"amount": "5"})
    assert r.status_code == 409 and "suspended" in r.text
    assert (await c.get("/api/exchange")).json()["link"]["status"] == "suspended"


# --- pull -----------------------------------------------------------------------------------


async def test_pull_steps_up_is_idempotent_and_settles(
    new_client, fake, flags_on, partner, admin, engine
):
    c = await linked_customer(new_client, fake, partner)
    # every pull needs a code, however small
    r = await c.post("/api/exchange/pull", json={"amount": "5"})
    assert r.status_code == 202, r.text
    assert "pending Exchange approval" in [m for d, m in DMS if d == c.discord_id][-1]
    async with engine.connect() as conn:
        payload = (
            await conn.execute(
                text("SELECT payload FROM twofa_challenges WHERE challenge_id=:i"),
                {"i": r.json()["challenge_id"]},
            )
        ).scalar_one()
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    wid = r.json()["withdrawal_id"]
    sent = [b for m, rt, b in fake.calls if (m, rt) == ("POST", "/withdrawals")]
    assert sent == [{"link_id": c.link_id, "amount": "5.00", "pull_id": payload["pull_id"]}]
    # the same pull again (a retried confirm) is answered from the first, nothing new is asked
    async with engine.begin() as conn:
        cust = await as_customer(conn, c)
        again = await exchange_link.execute_pull(conn, cust, payload)
    assert again["replayed"] is True and again["withdrawal_id"] == wid
    assert len([1 for m, rt, _ in fake.calls if (m, rt) == ("POST", "/withdrawals")]) == 1
    # the Exchange's admin approves; its payout settles the move
    await admin.post("/admin/dev/mock-deposit", json={"destination": partner.number, "amount": "5"})
    before = Decimal(await c.balance(c.checking))
    r = await partner.post(
        "/rail/v1/payouts",
        {
            "destination": c.accounts["checking"]["number"],
            "amount": "4.5",
            "idempotency_key": f"bank_manual_approve:{wid}",
            "note": f"TSE withdrawal {wid}",
        },
    )
    assert r.status_code == 200, r.text
    assert Decimal(await c.balance(c.checking)) == before + Decimal("4.5")
    mv = (await c.get("/api/exchange")).json()["moves"][0]
    assert (mv["direction"], mv["status"], mv["settled_amount"]) == ("pull", "settled", "4.5000")


async def test_pull_unknown_outcome_goes_to_outbox(new_client, fake, flags_on, partner, engine):
    c = await linked_customer(new_client, fake, partner)
    fake.fail[("POST", "/withdrawals")] = [503]
    r = await c.post("/api/exchange/pull", json={"amount": "8"})
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 200 and r.json()["status"] == "requested", r.text
    pull_id = r.json()["pull_id"]
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE exchange_outbox SET next_attempt_ts=now() WHERE idem_key=:k"),
            {"k": f"pull:{pull_id}"},
        )
    await exchange_link.deliver_outbox(limit=500)
    mv = (await c.get("/api/exchange")).json()["moves"][0]
    assert mv["status"] == "pending"
    # the retry carried the same pull_id, so the Exchange made one withdrawal
    ids = [b["pull_id"] for m, rt, b in fake.calls if (m, rt) == ("POST", "/withdrawals")]
    assert ids == [pull_id, pull_id] and len(fake.withdrawals) == 1
    # a definitive refusal is shown as failed
    fake.fail[("POST", "/withdrawals")] = [400]
    r = await c.post("/api/exchange/pull", json={"amount": "9"})
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 400 and "Exchange" in r.text


def test_signature_matches_contract():
    """The documented message format, independently of FakeExchange."""
    import hashlib
    import hmac

    body = json.dumps({"a": 1}, separators=(",", ":")).encode()
    want = hmac.new(
        b"s3cret",
        f"1700000000\nn-1\nPOST\n/api/v1/partner/bank/links\n{hashlib.sha256(body).hexdigest()}".encode(),
        hashlib.sha256,
    ).hexdigest()
    got = exchange_client.sign(
        "s3cret", "1700000000", "n-1", "post", "/api/v1/partner/bank/links", body
    )
    assert got == want


async def test_signer_headers(fake, monkeypatch):
    seen = {}
    real = fake.handle

    def spy(request):
        seen.update(request.headers)
        seen["path"] = request.url.path
        return real(request)

    monkeypatch.setattr(fake, "handle", spy)
    monkeypatch.setattr(exchange_client, "transport", fake.transport())
    fake.users["4242424242"] = {"exchange_account_id": "e"}
    assert (
        await exchange_client.request("POST", "/links/resolve", body={"discord_id": "4242424242"})
    )["exchange_account_id"] == "e"
    assert seen["path"] == "/api/v1/partner/bank/links/resolve"
    assert seen["x-bank-client"] == "bank" and len(seen["x-bank-nonce"]) == 36
    assert abs(int(seen["x-bank-timestamp"]) - time.time()) < 5
    monkeypatch.setattr(settings, "exchange_secret", "")
    with pytest.raises(exchange_client.ExchangeError):
        await exchange_client.request("GET", "/consents/x")


# --- interop with the real Exchange ---------------------------------------------------------


def test_amounts_for_the_exchange_are_cents():
    # debt is rounded up, never understated; anything else must already be whole cents
    assert exchange_client.amount(Decimal("1001.1601"), debt=True) == "1001.17"
    assert exchange_client.amount(Decimal("1001.1600"), debt=True) == "1001.16"
    assert exchange_client.amount("5.0000") == "5.00" and exchange_client.amount(7) == "7.00"
    with pytest.raises(ValueError):
        exchange_client.amount("5.005")


async def test_customer_amounts_take_two_decimals(new_client, fake, flags_on, partner, fund):
    c = await linked_customer(new_client, fake, partner)
    await fund(c, 100)
    for path in ("/api/exchange/send", "/api/exchange/pull"):
        r = await c.post(path, json={"amount": "1.005"})
        assert r.status_code == 422, (path, r.text)
    t = (await c.get("/api/exchange/consent-text")).json()
    r = await c.post(
        "/api/exchange/consent",
        json={
            "max_obligation": "100.001",
            "data_access": True,
            "liquidation": True,
            "text_sha256": t["sha256"],
        },
    )
    assert r.status_code == 422, r.text
    assert (await c.post("/api/exchange/send", json={"amount": "1.25"})).status_code == 200


async def test_pull_with_lost_answer_records_withdrawal_and_settles_on_completed(
    new_client, fake, flags_on, partner, engine
):
    c = await linked_customer(new_client, fake, partner)
    # The Exchange makes the withdrawal, but its answer never arrives.
    fake.lost_reply[("POST", "/withdrawals")] = [503]
    r = await c.post("/api/exchange/pull", json={"amount": "7.25"})
    async with engine.connect() as conn:
        payload = (
            await conn.execute(
                text("SELECT payload FROM twofa_challenges WHERE challenge_id=:i"),
                {"i": r.json()["challenge_id"]},
            )
        ).scalar_one()
    r = await confirm_step_up(c, r.json()["challenge_id"])
    assert r.status_code == 200 and r.json()["status"] == "requested", r.text
    pull_id = payload["pull_id"]
    wid = fake.withdrawals[pull_id]["withdrawal_id"]
    assert fake.withdrawals[pull_id]["amount"] == "7.25"
    # A retried confirm asks again (idempotent on pull_id) and records the withdrawal id.
    async with engine.begin() as conn:
        again = await exchange_link.execute_pull(conn, await as_customer(conn, c), payload)
    assert again["status"] == "pending" and again["withdrawal_id"] == wid
    assert len(fake.withdrawals) == 1
    # The outbox retry is harmless: same withdrawal, id kept.
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE exchange_outbox SET next_attempt_ts=now() WHERE idem_key=:k"),
            {"k": f"pull:{pull_id}"},
        )
    await exchange_link.deliver_outbox(limit=500)
    async with engine.connect() as conn:
        mv = (
            (
                await conn.execute(
                    text(
                        "SELECT status, exchange_withdrawal_id FROM exchange_moves WHERE move_id=:m"
                    ),
                    {"m": UUID(pull_id)},
                )
            )
            .mappings()
            .one()
        )
    assert (mv["status"], mv["exchange_withdrawal_id"]) == ("pending", wid)
    # Paid out by the Exchange (the payout is not matched here): the status check settles it.
    fake.withdrawals[pull_id].update(status="completed", net_amount="7.00")
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE exchange_moves SET updated_ts=now() - interval '1 hour' WHERE move_id=:m"),
            {"m": UUID(pull_id)},
        )
    await exchange_link.refresh_pulls(limit=10_000)
    mv = next(m for m in (await c.get("/api/exchange")).json()["moves"] if m["move_id"] == pull_id)
    assert (mv["status"], mv["settled_amount"]) == ("settled", "7.0000")
