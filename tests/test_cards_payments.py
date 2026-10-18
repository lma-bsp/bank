import secrets
import time
from datetime import UTC, datetime

import httpx

from app.main import app
from tests.test_business import make_org


async def merchant(owner, scopes=("merchant:checkout", "payments:write")):
    org_id, op, _ = await make_org(owner)
    key = (await owner.post("/api/keys", json={"org_id": org_id, "scopes": list(scopes)})).json()[
        "api_key"
    ]
    api = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"authorization": "Bearer " + key},
    )
    return org_id, op, api


async def card_for(c, limit=None):
    r = await c.post(
        "/api/cards", json={"account_id": c.checking, "label": "main", **(limit or {})}
    )
    assert r.status_code == 200, r.text
    return r.json()


def charge_body(card, amount, **kw):
    return {
        "card_number": card["number"],
        "cvv": card["cvv"],
        "exp_month": card["exp_month"],
        "exp_year": card["exp_year"],
        "amount": str(amount),
        **kw,
    }


async def test_authorize_capture_refund_cycle(new_client, fund):
    shopper, owner = await new_client("shop"), await new_client("merch")
    await fund(shopper, 100)
    card = await card_for(shopper)
    _, op, api = await merchant(owner)
    idem = {"idempotency-key": secrets.token_hex(8)}
    r = await api.post("/merchant/v1/charges", json=charge_body(card, 40), headers=idem)
    assert r.status_code == 200 and r.json()["status"] == "authorized"
    auth = r.json()["auth_id"]
    acct = next(
        a
        for a in (await shopper.get("/api/accounts")).json()
        if a["account_id"] == shopper.checking
    )
    assert (
        acct["balance"] == "100.0000"
        and acct["held"] == "40.0000"
        and acct["available"] == "60.0000"
    )
    # same idempotency key -> same authorization, no second hold
    r2 = await api.post("/merchant/v1/charges", json=charge_body(card, 40), headers=idem)
    assert r2.json()["auth_id"] == auth and r2.json()["replayed"] is True
    # capture moves money and clears the hold
    r = await api.post(f"/merchant/v1/charges/{auth}/capture", json={"amount": "25"})
    assert r.json()["captured"] == "25.0000"
    acct = next(
        a
        for a in (await shopper.get("/api/accounts")).json()
        if a["account_id"] == shopper.checking
    )
    assert acct["balance"] == "75.0000" and acct["held"] == "0.0000"
    assert (await api.post(f"/merchant/v1/charges/{auth}/capture", json={})).json()[
        "replayed"
    ] is True
    # refund part, then too much
    rf = await api.post(
        f"/merchant/v1/charges/{auth}/refund",
        json={"amount": "10"},
        headers={"idempotency-key": "refund-001"},
    )
    assert rf.status_code == 200
    assert (
        await api.post(
            f"/merchant/v1/charges/{auth}/refund",
            json={"amount": "20"},
            headers={"idempotency-key": "refund-002"},
        )
    ).status_code == 400
    assert await shopper.balance(shopper.checking) == "85.0000"


async def test_void_releases_hold_and_overlimit_declines(new_client, fund):
    shopper, owner = await new_client("shop"), await new_client("merch")
    await fund(shopper, 100)
    card = await card_for(shopper, {"per_txn_limit": "50"})
    _, _, api = await merchant(owner)
    h = lambda: {"idempotency-key": secrets.token_hex(8)}  # noqa: E731
    r = await api.post("/merchant/v1/charges", json=charge_body(card, 30), headers=h())
    await api.post(f"/merchant/v1/charges/{r.json()['auth_id']}/void")
    acct = next(
        a
        for a in (await shopper.get("/api/accounts")).json()
        if a["account_id"] == shopper.checking
    )
    assert acct["held"] == "0.0000"
    assert (
        await api.post("/merchant/v1/charges", json=charge_body(card, 60), headers=h())
    ).status_code == 402
    assert (
        await api.post("/merchant/v1/charges", json=charge_body(card, 500), headers=h())
    ).status_code == 402


async def test_declines_do_not_reveal_why_and_cvv_lockout(new_client, fund):
    shopper, owner = await new_client("shop"), await new_client("merch")
    await fund(shopper, 100)
    card = await card_for(shopper)
    _, _, api = await merchant(owner)
    h = lambda: {"idempotency-key": secrets.token_hex(8)}  # noqa: E731
    wrong_cvv = charge_body({**card, "cvv": f"{(int(card['cvv']) + 1) % 1000:03d}"}, 5)
    unknown = charge_body({**card, "number": "5" + "0" * 15}, 5)
    a = await api.post("/merchant/v1/charges", json=wrong_cvv, headers=h())
    b = await api.post("/merchant/v1/charges", json=unknown, headers=h())
    assert a.status_code == b.status_code == 402 and a.json() == b.json()
    for _ in range(4):
        await api.post("/merchant/v1/charges", json=wrong_cvv, headers=h())
    # five bad CVVs froze the card: even the right CVV is now declined
    assert (
        await api.post("/merchant/v1/charges", json=charge_body(card, 5), headers=h())
    ).status_code == 402
    cards = (await shopper.get("/api/cards")).json()
    assert cards[0]["status"] == "frozen"
    await shopper.http.patch(f"/api/cards/{cards[0]['card_id']}", json={"status": "active"})
    assert (
        await api.post("/merchant/v1/charges", json=charge_body(card, 5), headers=h())
    ).status_code == 200


async def test_insufficient_funds_decline_and_expired_card(new_client, fund):
    shopper, owner = await new_client("shop"), await new_client("merch")
    await fund(shopper, 10)
    card = await card_for(shopper)
    _, _, api = await merchant(owner)
    r = await api.post(
        "/merchant/v1/charges",
        json=charge_body(card, 20),
        headers={"idempotency-key": secrets.token_hex(8)},
    )
    assert r.status_code == 402 and r.json()["detail"] == "insufficient_funds"
    old = charge_body({**card, "exp_year": datetime.now(UTC).year - 1}, 5)
    assert (
        await api.post(
            "/merchant/v1/charges", json=old, headers={"idempotency-key": secrets.token_hex(8)}
        )
    ).status_code == 402


async def test_checkout_paid_by_card_and_by_account(new_client, fund):
    shopper, owner = await new_client("shop"), await new_client("merch")
    await fund(shopper, 200)
    card = await card_for(shopper)
    _, op, api = await merchant(owner)
    ck = (
        await api.post(
            "/merchant/v1/checkouts",
            json={"amount": "30", "reference": "order-1", "description": "Hat"},
        )
    ).json()
    assert (
        await api.post("/merchant/v1/checkouts", json={"amount": "30", "reference": "order-1"})
    ).json()["token"] == ck["token"]  # same reference -> same checkout
    anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    info = (await anon.get(f"/api/checkouts/{ck['token']}")).json()
    assert info["amount"] == "30.0000" and info["status"] == "open"
    r = await anon.post(
        f"/api/checkouts/{ck['token']}/card",
        json={k: card[k] for k in ("cvv", "exp_month", "exp_year")}
        | {"card_number": card["number"]},
    )
    assert r.status_code == 200 and r.json()["status"] == "paid"
    assert (await api.get(f"/merchant/v1/checkouts/{ck['token']}")).json()["status"] == "paid"
    assert await shopper.balance(shopper.checking) == "170.0000"
    # paying twice is refused
    assert (
        await shopper.post(
            f"/api/checkouts/{ck['token']}/pay", json={"from_account": shopper.checking}
        )
    ).status_code == 409
    ck2 = (await api.post("/merchant/v1/checkouts", json={"amount": "20"})).json()
    r = await shopper.post(
        f"/api/checkouts/{ck2['token']}/pay", json={"from_account": shopper.checking}
    )
    assert r.status_code == 200 and await shopper.balance(shopper.checking) == "150.0000"
    await anon.aclose()


async def test_webhook_outbox_signed_and_delivered(new_client, fund, engine, monkeypatch):
    from sqlalchemy import text

    from app.security import verify_signature
    from app.services import webhooks

    shopper, owner = await new_client("shop"), await new_client("merch")
    await fund(shopper, 50)
    card = await card_for(shopper)
    org_id, _, api = await merchant(owner)
    r = await owner.post(
        "/api/webhooks", json={"org_id": org_id, "url": "http://insecure.example/hook"}
    )
    assert r.status_code == 400  # https only
    wh = (
        await owner.post("/api/webhooks", json={"org_id": org_id, "url": "https://hooks.example/h"})
    ).json()
    await api.post(
        "/merchant/v1/charges",
        json=charge_body(card, 10, capture=True),
        headers={"idempotency-key": secrets.token_hex(8)},
    )
    seen = {}

    async def fake_post(url, secret, event_id, type_, payload):
        if secret == wh["secret"]:
            seen[type_] = payload
        return True, "http 200"

    monkeypatch.setattr(webhooks, "_post", fake_post)
    body, headers = webhooks.sign_event(
        wh["secret"], "evt-1", "payment.captured", {"a": 1}, str(int(time.time()))
    )
    assert verify_signature(
        wh["secret"], body, headers["x-bank-timestamp"], headers["x-bank-signature"]
    )
    assert not verify_signature(
        "whsec_other", body, headers["x-bank-timestamp"], headers["x-bank-signature"]
    )
    sent = await webhooks.deliver_due(limit=500)
    assert sent >= 1 and seen["payment.captured"]["amount"] == "10.0000"
    async with engine.connect() as c:
        left = (
            await c.execute(
                text(
                    "SELECT count(*) FROM webhook_events e JOIN webhook_endpoints w USING "
                    "(endpoint_id) WHERE w.owner_id=:o AND e.status='pending'"
                ),
                {"o": org_id},
            )
        ).scalar_one()
    assert left == 0


def test_ssrf_guard_blocks_private_addresses(monkeypatch):
    import pytest

    from app.config import settings
    from app.services import webhooks

    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    for host in ("localhost", "127.0.0.1", "169.254.169.254", "10.0.0.5"):
        with pytest.raises(ValueError):
            webhooks._resolve_public(host, 443)
    with pytest.raises(ValueError):
        webhooks.validate_url("http://example.com")
