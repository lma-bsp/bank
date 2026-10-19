"""DC Treasury rail against a fake DC API (httpx.MockTransport)."""

import json
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.services import dc_treasury as dc
from app.services import rails
from tests.fakes import dm_code
from tests.test_core_flow import link_discord


class FakeDc:
    """Newest-first feed, page-numbered like the real API, plus payout recording."""

    def __init__(self):
        self.feed: list[dict] = []
        self.payouts: list[dict] = []
        self.payout_status = 200
        self.payout_error: Exception | None = None
        self.player_status = 200

    def add(self, amount, memo="", uuid=None, minutes_ago=0, txn=None):
        settled = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        item = {
            "txnId": txn or secrets.randbelow(10**9) + 10**9,
            "postingId": int(settled.timestamp() * 10**6),  # increases with time, like DC's
            "amount": str(amount),
            "memo": memo,
            "settledAt": settled.isoformat(),
        }
        if uuid:
            item["initiatorUuid"] = uuid
        self.feed.insert(0, item)
        self.feed.sort(key=lambda i: i["settledAt"], reverse=True)
        return item["txnId"]

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"].startswith("Bearer ")
        path = req.url.path
        if path.endswith("/transactions"):
            page, limit = int(req.url.params["page"]), int(req.url.params["limit"])
            items = self.feed[(page - 1) * limit : page * limit]
            return httpx.Response(
                200, json={"items": items, "totalPages": max(1, -(-len(self.feed) // limit))}
            )
        if path.endswith("/balance"):
            return httpx.Response(200, json={"balance": "1000.00"})
        if path.endswith("/by-player"):
            if self.player_status != 200:
                return httpx.Response(
                    self.player_status, json={"error": "PLAYER_NOT_FOUND", "message": "no"}
                )
            return httpx.Response(
                200, json={"playerUuid": req.url.params["uuid"], "accountId": "9"}
            )
        if path.endswith("/to-player"):
            if self.payout_error:
                raise self.payout_error
            body = json.loads(req.content)
            self.payouts.append({**body, "key": req.headers.get("idempotency-key")})
            if self.payout_status != 200:
                return httpx.Response(self.payout_status, json={"error": "X", "message": "nope"})
            return httpx.Response(200, json={"txnId": 777})
        return httpx.Response(404)


@pytest.fixture
def fake(monkeypatch):
    f = FakeDc()
    monkeypatch.setattr(settings, "dc_token", "tok")
    monkeypatch.setattr(settings, "dc_account_id", "111")
    monkeypatch.setattr(settings, "dc_inbound_since", "")
    monkeypatch.setattr(settings, "dc_firm_name", "TestFirm")
    rail = dc.DcTreasuryRail(transport=httpx.MockTransport(f.handler))
    rails.register(rail)
    f.rail = rail
    # Mojang is not called: every paying uuid "is" the player Steve, which is the name the link
    # tests declare. test_link_payment_from_another_account_is_refused overrides this.
    f.names: dict[str, str] = {}

    async def username_of(mc_uuid):
        return f.names.get(mc_uuid, "Steve")

    monkeypatch.setattr(dc, "username_of", username_of)
    yield f
    rails._REGISTRY.pop("dc_treasury", None)


@pytest.fixture(autouse=True)
async def clean_cursor(engine):
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM rail_cursors WHERE rail='dc_treasury'"))
        # backing is a global pool, so each test starts from an empty one (test database only)
        await c.execute(text("DELETE FROM rail_transactions WHERE rail='dc_treasury'"))
        await c.execute(text("DELETE FROM withdrawals WHERE rail='dc_treasury'"))


async def poll():
    return await rails.poll_rails()


def uuid32():
    return secrets.token_hex(16)


async def test_first_poll_sets_watermark_and_credits_nothing_old(new_client, fake, engine):
    c = await new_client("hist")
    fake.add("500", memo=f"for {c.accounts['checking']['number']}", minutes_ago=600)
    assert await poll() == 0
    assert await c.balance(c.checking) == "0"
    async with engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT cursor FROM rail_cursors WHERE rail='dc_treasury'"))
        ).scalar()
    # still ignored on the next poll: it settled before the watermark (outside the overlap too)
    assert await poll() == 0 and await c.balance(c.checking) == "0"


async def test_route_by_memo_number_then_payer_and_park_the_rest(new_client, fake):
    a, b = await new_client("a"), await new_client("b")
    await poll()  # sets the watermark
    # b has a verified link: pay from their Minecraft account with no memo
    from app.db import engine as eng

    async with eng.begin() as conn:
        mc = uuid32()
        await conn.execute(
            text(
                "INSERT INTO minecraft_links (customer_id, mc_uuid) VALUES (CAST(:c AS uuid), :u)"
            ),
            {"c": b.me["customer_id"], "u": mc},
        )
    t1 = fake.add("40", memo=f"hello {a.accounts['checking']['number']} thanks", uuid=uuid32())
    t2 = fake.add("25", memo="", uuid=mc)
    t3 = fake.add("10", memo="no idea", uuid=uuid32())
    t4 = fake.add("-99", memo="outbound payout")
    assert await poll() == 2
    assert await a.balance(a.checking) == "40.0000"  # memo account number
    assert await b.balance(b.checking) == "25.0000"  # linked payer
    async with eng.connect() as conn:
        rows = dict(
            (
                await conn.execute(
                    text(
                        "SELECT external_id, status FROM rail_transactions WHERE rail='dc_treasury' "
                        "AND external_id = ANY(:ids)"
                    ),
                    {"ids": [str(t1), str(t2), str(t3), str(t4)]},
                )
            ).all()
        )
    assert rows == {
        str(t1): "credited",
        str(t2): "credited",
        str(t3): "unmatched",
    }  # outbound ignored
    # polling again never credits twice
    assert await poll() == 0
    assert await a.balance(a.checking) == "40.0000"


async def test_memo_can_pay_a_business_account(new_client, fake):
    from tests.test_business import make_org

    owner = await new_client("biz")
    _, op, _ = await make_org(owner)
    await owner.refresh()
    number = next(
        x["number"] for x in (await owner.get("/api/accounts")).json() if x["account_id"] == op
    )
    await poll()
    fake.add("75", memo=f"Business payment: Someone -> Acme {number}", uuid=uuid32())
    await poll()
    assert (
        next(
            x["balance"] for x in (await owner.get("/api/accounts")).json() if x["account_id"] == op
        )
        == "75.0000"
    )


async def test_business_name_is_stored_but_never_routes_deposits(
    new_client, fake, admin, monkeypatch
):
    import secrets

    from tests.test_business import make_org

    owner, other = await new_client("bn"), await new_client("bo")
    org_id, op, _ = await make_org(owner)
    name = f"Acme Mining {secrets.token_hex(3)}"
    url = f"/api/orgs/{org_id}/business-name"
    assert (await other.http.put(url, json={"business_name": name})).status_code == 404
    bad = await owner.http.put(url, json={"business_name": "a -> b"})
    assert bad.status_code == 422
    r = await owner.http.put(url, json={"business_name": f"  {name}  "})
    assert r.status_code == 200 and r.json()["business_name"] == name
    org2, _, _ = await make_org(other, "Other")
    taken = await other.http.put(
        f"/api/orgs/{org2}/business-name", json={"business_name": name.upper()}
    )
    assert taken.status_code == 409
    orgs = (await owner.get("/api/orgs")).json()
    assert next(o for o in orgs if o["org_id"] == org_id)["business_name"] == name
    # The right of the arrow is the firm being paid (always the bank's own firm on this feed),
    # so naming a business there must not credit it, and the bank's firm name is reserved.
    await poll()
    fake.add("40", memo=f"Business payment: Somebody -> {name.lower()}", uuid=uuid32())
    await poll()
    bal = next(
        x["balance"] for x in (await owner.get("/api/accounts")).json() if x["account_id"] == op
    )
    assert Decimal(bal) == 0
    monkeypatch.setattr(settings, "dc_firm_name", "TSEGovtBank")
    own = await owner.http.put(url, json={"business_name": "tsegovtbank"})
    assert own.status_code == 409
    cleared = await admin.http.put(url, json={"business_name": None})  # bank admins may set it
    assert cleared.status_code == 200 and cleared.json()["business_name"] is None


async def test_multi_page_walk_and_overlap_dedupe(new_client, fake, monkeypatch):
    a = await new_client("pages")
    await poll()
    monkeypatch.setattr(dc, "PAGE_LIMIT", 2)
    ids = [
        fake.add("1", memo=a.accounts["checking"]["number"], minutes_ago=m) for m in (1, 2, 3, 4, 5)
    ]
    assert len(ids) == 5 and await poll() == 5
    assert await a.balance(a.checking) == "5.0000"
    assert await poll() == 0  # all seen: overlap re-read dedupes


async def test_link_requires_2fa_and_matches_exact_amount_only(new_client, fake):
    c = await new_client("linker")
    assert (await c.post("/api/minecraft/link", json={"username": "Steve"})).status_code == 403
    await link_discord(c)
    ch = (await c.post("/api/minecraft/link", json={"username": "Steve"})).json()
    assert Decimal(ch["amount"]) >= 1 and ch["pay_to"] == "TestFirm"
    assert (await c.post("/api/minecraft/link", json={"username": "Steve"})).json()["amount"] == ch[
        "amount"
    ]  # same pending one
    await poll()
    mc = uuid32()
    wrong = (Decimal(ch["amount"]) + Decimal("0.01")).quantize(Decimal("0.01"))
    fake.add(str(wrong), memo="Business payment: Steve -> TestFirm", uuid=mc)
    await poll()
    assert (await c.get("/api/minecraft/link")).json()["linked"] is False
    fake.add(ch["amount"], memo="Business payment: Steve -> TestFirm", uuid=mc)
    await poll()
    st = (await c.get("/api/minecraft/link")).json()
    assert st["linked"] is True and st["username"] == "Steve" and st["uuid"] == mc
    assert (
        await c.balance(c.checking) == f"{Decimal(ch['amount']):.4f}"
    )  # the payment itself is credited


async def test_minecraft_account_cannot_be_linked_to_two_customers(new_client, fake):
    a, b = await new_client("a"), await new_client("b")
    for c in (a, b):
        await link_discord(c)
    await poll()
    mc = uuid32()
    ca = (await a.post("/api/minecraft/link", json={"username": "Steve"})).json()
    fake.add(ca["amount"], uuid=mc)
    await poll()
    assert (await a.get("/api/minecraft/link")).json()["linked"] is True
    cb = (await b.post("/api/minecraft/link", json={"username": "Steve"})).json()
    fake.add(cb["amount"], uuid=mc)  # same Minecraft account tries to attach to b
    await poll()
    assert (await b.get("/api/minecraft/link")).json()["linked"] is False


async def test_unlink_needs_a_valid_code(new_client, fake):
    c = await new_client("unl")
    await link_discord(c)
    await poll()
    fake.add(
        (await c.post("/api/minecraft/link", json={"username": "Steve"})).json()["amount"],
        uuid=uuid32(),
    )
    await poll()
    r = await c.post("/api/minecraft/unlink", json={})
    assert r.status_code == 202 and r.json()["status"] == "step_up_required"
    cid = r.json()["challenge_id"]
    wrong = "000000" if dm_code(c.discord_id) != "000000" else "111111"
    r = await c.post("/api/step-up/confirm", json={"challenge_id": cid, "code": wrong})
    assert r.status_code == 401
    assert (await c.get("/api/minecraft/link")).json()["linked"] is True
    r = await c.post(
        "/api/step-up/confirm", json={"challenge_id": cid, "code": dm_code(c.discord_id)}
    )
    assert r.status_code == 200
    assert (await c.get("/api/minecraft/link")).json()["linked"] is False


async def linked_client(new_client, fake, fund, amount=200):
    c = await new_client("w")
    await link_discord(c)
    await poll()
    mc = uuid32()
    fake.add(
        (await c.post("/api/minecraft/link", json={"username": "Steve"})).json()["amount"], uuid=mc
    )
    await poll()
    fake.add(str(amount), uuid=mc)  # a real inbound DC payment: this is what backs withdrawals
    await poll()
    c.mc = mc
    c.base = Decimal(await c.balance(c.checking))  # includes the credited link payment
    return c


async def test_withdrawal_goes_only_to_the_linked_minecraft_account(new_client, fake, fund):
    c = await linked_client(new_client, fake, fund)
    r = await c.post(
        "/api/withdrawals",
        json={
            "account_id": c.checking,
            "rail": "dc_treasury",
            "destination": "attacker-uuid",
            "amount": "50",
        },
    )
    assert r.status_code == 200, r.text
    await rails.process_withdrawals()
    assert len(fake.payouts) == 1
    p = fake.payouts[0]
    assert p["toPlayerUuid"] == dc.dash_uuid(c.mc) and p["amount"] == "50.0000"
    assert p["fromAccountId"] == "111" and p["key"].startswith("bank-wd-")


async def test_withdrawal_needs_a_link(new_client, fake, fund):
    c = await new_client("nolink")
    await fund(c, 100)
    body = {"account_id": c.checking, "rail": "dc_treasury", "destination": "", "amount": "5"}
    assert (await c.post("/api/withdrawals", json=body)).status_code == 409
    assert fake.payouts == []


@pytest.mark.parametrize(
    "status,reversed_",
    [(400, True), (404, True), (403, True), (409, False), (500, False), (503, False)],
)
async def test_payout_failure_classification(new_client, fake, fund, engine, status, reversed_):
    c = await linked_client(new_client, fake, fund)
    fake.payout_status = status
    wid = (
        await c.post(
            "/api/withdrawals",
            json={
                "account_id": c.checking,
                "rail": "dc_treasury",
                "destination": "",
                "amount": "30",
            },
        )
    ).json()["withdrawal_id"]
    await rails.process_withdrawals()
    async with engine.connect() as conn:
        st = (
            await conn.execute(
                text("SELECT status FROM withdrawals WHERE withdrawal_id=CAST(:w AS uuid)"),
                {"w": wid},
            )
        ).scalar_one()
    assert st == ("failed" if reversed_ else "held")
    assert Decimal(await c.balance(c.checking)) == (c.base if reversed_ else c.base - 30)


async def test_network_error_is_held_never_refunded(new_client, fake, fund, engine):
    c = await linked_client(new_client, fake, fund)
    fake.payout_error = httpx.ReadTimeout("slow")
    wid = (
        await c.post(
            "/api/withdrawals",
            json={
                "account_id": c.checking,
                "rail": "dc_treasury",
                "destination": "",
                "amount": "30",
            },
        )
    ).json()["withdrawal_id"]
    await rails.process_withdrawals()
    async with engine.connect() as conn:
        assert (
            await conn.execute(
                text("SELECT status FROM withdrawals WHERE withdrawal_id=CAST(:w AS uuid)"),
                {"w": wid},
            )
        ).scalar_one() == "held"
    assert Decimal(await c.balance(c.checking)) == c.base - 30


async def test_separate_payout_firm_uses_its_own_token_and_account(
    new_client, fake, fund, monkeypatch
):
    monkeypatch.setattr(settings, "dc_payout_token", "payout-tok")
    monkeypatch.setattr(settings, "dc_payout_account_id", "222")
    c = await linked_client(new_client, fake, fund)
    await c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "dc_treasury", "destination": "", "amount": "10"},
    )
    await rails.process_withdrawals()
    assert fake.payouts[0]["fromAccountId"] == "222"


async def test_admin_status_and_disabled_state(admin, fake, monkeypatch):
    s = (await admin.get("/admin/dc/status")).json()
    assert (
        s["enabled"] is True and s["healthy"] is True and s["deposit_account_balance"] == "1000.00"
    )
    rails._REGISTRY.pop("dc_treasury")
    assert (await admin.get("/admin/dc/status")).json()["enabled"] is False
    rails.register(fake.rail)


async def test_foreign_traffic_is_ignored_entirely(new_client, fake, engine):
    c = await linked_client(new_client, fake, None, amount=1)
    before = Decimal(await c.balance(c.checking))
    sweep = fake.add("5000", memo="Auto-sweep deposit txn 123456", uuid=c.mc)
    assert await poll() == 0
    assert Decimal(await c.balance(c.checking)) == before
    async with engine.connect() as conn:  # not credited or parked for a customer...
        rails_seen = (
            (
                await conn.execute(
                    text("SELECT rail FROM rail_transactions WHERE external_id=:e"),
                    {"e": str(sweep)},
                )
            )
            .scalars()
            .all()
        )
    assert rails_seen == ["dc_exchange"]  # ...only mirrored onto the Exchange's account
    other = fake.add("70", memo="Auto-sweep reserve top-up", uuid=c.mc)  # foreign, not a sweep in
    assert await poll() == 0
    async with engine.connect() as conn:
        assert (
            await conn.execute(
                text("SELECT count(*) FROM rail_transactions WHERE external_id=:e"),
                {"e": str(other)},
            )
        ).scalar_one() == 0


async def test_ignored_payers_are_never_credited(new_client, fake, monkeypatch):
    c = await linked_client(new_client, fake, None, amount=1)
    monkeypatch.setattr(settings, "dc_ignore_payers", dc.dash_uuid(c.mc))
    before = Decimal(await c.balance(c.checking))
    fake.add("20", uuid=c.mc)
    assert await poll() == 0 and Decimal(await c.balance(c.checking)) == before


async def test_withdrawals_are_limited_to_what_the_rail_took_in(new_client, fake, fund, engine):
    c = await linked_client(
        new_client, fake, None, amount=100
    )  # 100 really came in (+ link payment)
    async with engine.connect() as conn:
        back = await rails.rail_backing(conn, "dc_treasury")
    assert 100 < back < 200
    await fund(c, 5000)  # 5000 of mock money: spendable inside the bank, not cash-out-able
    body = {"account_id": c.checking, "rail": "dc_treasury", "destination": ""}
    over = await c.post("/api/withdrawals", json={**body, "amount": str(back + 1)})
    assert over.status_code == 409 and "limited" in over.text
    ok = await c.post("/api/withdrawals", json={**body, "amount": "60"})
    assert ok.status_code == 200
    second = await c.post("/api/withdrawals", json={**body, "amount": str(back - 60 + 1)})
    assert second.status_code == 409  # the 60 already counts against the pool
    await rails.process_withdrawals()
    assert [p["amount"] for p in fake.payouts] == ["60.0000"]


async def test_short_balance_is_reported_before_the_rail_limit(new_client, fake):
    # Balance and pool are both short: the customer hears about their balance, not the pool.
    c = await linked_client(new_client, fake, None, amount=10)
    body = {"account_id": c.checking, "rail": "dc_treasury", "destination": "", "amount": "500"}
    r = await c.post("/api/withdrawals", json=body)
    assert r.status_code == 400 and "not enough money" in r.text, r.text
    assert fake.payouts == []


async def test_backing_check_runs_even_when_two_factor_is_satisfied(new_client, fake, fund, engine):
    from app.db import engine as eng

    c = await linked_client(new_client, fake, None, amount=50)
    await fund(c, 5000)
    async with eng.begin() as conn:
        back = await rails.rail_backing(conn, "dc_treasury")
    assert back >= 50
    with pytest.raises(Exception, match="temporarily limited"):
        async with eng.begin() as conn:
            await rails.execute_withdrawal(
                conn,
                __import__("uuid").UUID(c.me["customer_id"]),
                {
                    "account_id": c.checking,
                    "rail": "dc_treasury",
                    "destination": c.mc,
                    "amount": str(back + 1),
                },
            )


def test_dc_refuses_to_enable_behind_the_prototype_login(monkeypatch):
    monkeypatch.setattr(settings, "dc_token", "t")
    monkeypatch.setattr(settings, "dc_account_id", "1")
    monkeypatch.setattr(settings, "dev_login", True)
    monkeypatch.setattr(settings, "dc_allow_with_dev_login", False)
    rails._REGISTRY.pop("dc_treasury", None)
    assert dc.register_if_configured() is False and "dc_treasury" not in rails._REGISTRY
    monkeypatch.setattr(settings, "dev_login", False)
    assert dc.register_if_configured() is True and "dc_treasury" in rails._REGISTRY
    rails._REGISTRY.pop("dc_treasury", None)


async def test_rate_limited_payout_stays_queued_not_refunded(new_client, fake, fund, engine):
    from app import ratelimit

    c = await linked_client(new_client, fake, fund)
    r = await c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "dc_treasury", "destination": "", "amount": "7"},
    )
    wid = r.json()["withdrawal_id"]
    ratelimit._buckets["dc:transferToPlayer"] = (0.0, __import__("time").monotonic())
    await rails.process_withdrawals()
    async with engine.connect() as conn:
        st = (
            await conn.execute(
                text("SELECT status FROM withdrawals WHERE withdrawal_id=:w"), {"w": wid}
            )
        ).scalar()
    assert st == "processing" and fake.payouts == []
    assert Decimal(await c.balance(c.checking)) == c.base - 7  # not refunded either
    ratelimit._buckets.clear()
    await rails.process_withdrawals()
    assert [p["amount"] for p in fake.payouts] == ["7.0000"]


# --- the Exchange's own traffic on the shared firm ------------------------------------------


async def exchange_account(engine) -> str:
    from app.services import partners

    async with engine.begin() as conn:
        out = await partners.ensure_exchange(conn, actor_kind="operator", actor_id=None)
    return out["account_id"]


async def balance_of(engine, account_id) -> Decimal:
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text(
                    "SELECT COALESCE((SELECT balance FROM account_balances WHERE account_id=:a), 0)"
                ),
                {"a": account_id},
            )
        ).scalar_one()


async def test_exchange_sweeps_and_outbound_actions_move_its_account(fake, engine):
    acct = await exchange_account(engine)
    await poll()  # watermark
    before = await balance_of(engine, acct)
    backing = None
    async with engine.connect() as conn:
        backing = await rails.rail_backing(conn, "dc_treasury")
    fake.add("1000", memo="Auto-sweep deposit txn 42")
    fake.add("250.50", memo="Auto-sweep deposit txn 43")
    fake.add("-300", memo="TSE withdrawal 5c1f")
    fake.add("-100", memo="TSEGovtBank Reserve 9e2a")
    fake.add("-50", memo="Business withdrawal")
    fake.add("-7", memo="bank withdrawal")  # the bank's own payout: not the Exchange's
    fake.add("-0.01", memo="U44B8sE1G9Dp6wRr")  # a balance note: not the Exchange's
    assert await poll() == 0  # nothing credited to customers
    assert await balance_of(engine, acct) == before + Decimal("800.50")
    async with engine.connect() as conn:
        # customers' DC withdrawals stay limited to what customers paid in
        assert await rails.rail_backing(conn, "dc_treasury") == backing
        ev = (
            await conn.execute(
                text(
                    "SELECT detail FROM rail_events WHERE rail='dc_treasury' AND kind='poll' "
                    "ORDER BY event_id DESC LIMIT 1"
                )
            )
        ).scalar_one()
    assert ev["exchange"] == 5
    # the overlap window re-reads the same items: nothing posts twice
    await poll()
    assert await balance_of(engine, acct) == before + Decimal("800.50")


async def test_exchange_outflow_may_take_its_account_negative(fake, engine):
    acct = await exchange_account(engine)
    await poll()
    before = await balance_of(engine, acct)
    big = before + Decimal("1000000")
    fake.add(f"-{big}", memo="TSEGovtBank Reserve big")
    await poll()
    assert await balance_of(engine, acct) == before - big
    fake.add(f"{big}", memo="Auto-sweep deposit txn back")
    await poll()
    assert await balance_of(engine, acct) == before


async def test_parked_exchange_move_is_retried(fake, engine):
    acct = await exchange_account(engine)
    await poll()
    before = await balance_of(engine, acct)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE accounts SET status='frozen' WHERE account_id=:a"), {"a": acct}
        )
    try:
        t = fake.add("12", memo="Auto-sweep deposit txn frozen")
        await poll()
        assert await balance_of(engine, acct) == before
        async with engine.connect() as conn:
            assert (
                await conn.execute(
                    text(
                        "SELECT status FROM rail_transactions WHERE rail='dc_exchange' "
                        "AND external_id=:e"
                    ),
                    {"e": str(t)},
                )
            ).scalar_one() == "parked"
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE accounts SET status='active' WHERE account_id=:a"), {"a": acct}
            )
    await poll()  # still inside the overlap window: retried and posted
    assert await balance_of(engine, acct) == before + 12


async def test_exchange_opening_is_the_firm_before_the_first_deposit(new_client, fake, engine):
    acct = await exchange_account(engine)
    c = await new_client("first")
    number = c.accounts["checking"]["number"]
    day = 60 * 24
    # before the bank: the Exchange's sweeps, players paying it, its outbound actions
    fake.add("400", memo="Auto-sweep deposit txn old1", minutes_ago=90 * day)
    fake.add("1000", memo="Business payment: Steve -> TestFirm", minutes_ago=80 * day)
    fake.add("-150", memo="TSE withdrawal old", minutes_ago=70 * day)
    pre_move = fake.add("-25", memo="TSEGovtBank Reserve old", minutes_ago=60 * day)
    # the bank's first deposit, then traffic after it
    monkeypatch_since = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO rail_cursors (rail, cursor) VALUES ('dc_treasury', :c)"),
            {"c": monkeypatch_since},
        )
    fake.add("10", memo=f"for {number}", minutes_ago=day)
    fake.add("30", memo="Auto-sweep deposit txn new")
    fake.add("-5", memo="TSE withdrawal new")
    fake.add("70", memo=f"for {number}")
    # an earlier backfill had recorded a pre-launch move one by one
    old = next(i for i in fake.feed if i["txnId"] == pre_move)
    async with engine.begin() as conn:
        await rails.record_exchange_move(conn, dc.exchange_move(old))
    await poll()  # credits the customer, records the two new Exchange moves
    before = await balance_of(engine, acct)
    items, complete = await fake.rail.full_history()
    async with engine.begin() as conn:
        out = await rails.exchange_opening(conn, items, "dc_treasury")
    assert complete and out["opening"] == "1225.0000"  # 400 + 1000 - 150 - 25
    assert out["superseded"] == 1 and out["superseded_net"] == "-25.0000"
    assert out["duplicate"] == 2  # the poller already recorded the moves since the deposit
    # opening replaces the one-by-one pre-launch record (-25), the new moves (+25) stay
    assert await balance_of(engine, acct) == before + 1225 + 25
    async with engine.begin() as conn:  # re-running changes nothing
        again = await rails.exchange_opening(conn, items, "dc_treasury")
    assert again["opening_posted"] is False and again["superseded"] == 0
    assert await balance_of(engine, acct) == before + 1250
    assert await c.balance(c.checking) == "80.0000"
