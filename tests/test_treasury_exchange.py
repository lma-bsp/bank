"""Treasury view, the Exchange's partner account, and read-only watched DC firms.

The `exchange` rail client may already exist in the shared test database, so idempotency is
checked relative to whatever is there, and the orphan-adoption case runs in a transaction that
is rolled back."""

import json
import secrets
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.services import dc_treasury as dc
from app.services import partners, rails
from tests.test_admin_views import audit_rows
from tests.test_dc_treasury import fake, linked_client  # noqa: F401

WATCH_TOKEN = "watch-tok-" + secrets.token_hex(8)


@pytest.fixture(autouse=True)
def fresh_snapshot():
    dc.clear_snapshot()
    yield
    dc.clear_snapshot()


# --- Exchange partner account ---------------------------------------------------------------


async def test_ensure_exchange_is_idempotent(admin, engine):
    async with engine.begin() as c:
        first = await partners.ensure_exchange(c, actor_kind="system", actor_id=None)
    async with engine.begin() as c:
        second = await partners.ensure_exchange(c, actor_kind="system", actor_id=None)
    assert first["client_id"] == second["client_id"] == "exchange"
    assert second["created"] is False and "secret" not in second
    if first["created"]:
        assert first["secret"].startswith("rcs_")
    else:
        assert "secret" not in first
    assert second["account_id"] == first["account_id"] and second["number"] == first["number"]
    async with engine.connect() as c:
        row = (
            await c.execute(
                text(
                    "SELECT a.owner_kind, a.owner_id, a.kind, a.nickname, a.daily_out_limit, "
                    "(SELECT count(*) FROM rail_clients WHERE client_id='exchange') "
                    "FROM accounts a WHERE a.account_id = CAST(:a AS uuid)"
                ),
                {"a": second["account_id"]},
            )
        ).one()
    assert row == ("partner", "exchange", "settlement", "TSEInvestmentBank / Exchange", None, 1)
    # through the admin API (the dev admin has no step-up to answer)
    r = await admin.post("/admin/exchange/ensure", json={})
    assert r.status_code == 200, r.text
    assert r.json()["created"] is False and r.json()["account_id"] == first["account_id"]
    assert "secret" not in r.json()
    rows = await audit_rows(
        engine, action="railclient.ensured", actor_id=admin.me["customer_id"], target="exchange"
    )
    assert len(rows) == 1 and rows[0]["detail"]["created"] is False
    # the treasury lists it under its label
    t = (await admin.get("/admin/treasury")).json()
    ex = next(p for p in t["partners"] if p["client_id"] == "exchange")
    assert ex["account_id"] == first["account_id"]
    assert ex["nickname"] == "TSEInvestmentBank / Exchange"
    assert "secret" not in json.dumps(t)


async def test_ensure_exchange_adopts_an_orphan_settlement_account(engine):
    async with engine.connect() as c:
        tx = await c.begin()
        try:
            made = await partners.ensure_exchange(c, actor_kind="system", actor_id=None)
            acct = made["account_id"]
            # the client goes away and leaves its settlement account behind
            await c.execute(text("DELETE FROM partner_payouts WHERE client_id='exchange'"))
            await c.execute(text("DELETE FROM rail_request_log WHERE client_id='exchange'"))
            await c.execute(text("DELETE FROM rail_clients WHERE client_id='exchange'"))
            again = await partners.ensure_exchange(c, actor_kind="system", actor_id=None)
            assert again["created"] is True and again["secret"].startswith("rcs_")
            assert again["account_id"] == acct  # adopted, not a second account
            n = (
                await c.execute(
                    text(
                        "SELECT count(*) FROM accounts WHERE owner_kind='partner' "
                        "AND owner_id='exchange' AND kind='settlement'"
                    )
                )
            ).scalar()
            last = (
                await c.execute(
                    text(
                        "SELECT detail FROM audit_log WHERE action='railclient.ensured' "
                        "ORDER BY audit_id DESC LIMIT 1"
                    )
                )
            ).scalar()
            assert last["adopted"] == acct and last["created"] is True
        finally:
            await tx.rollback()
    assert n >= 1
    # nothing above was committed: a second, fresh account was never opened
    async with engine.connect() as c:
        assert (
            await c.execute(
                text(
                    "SELECT count(*) FROM accounts WHERE owner_kind='partner' "
                    "AND owner_id='exchange' AND kind='settlement' AND account_id <> CAST(:a AS uuid)"
                ),
                {"a": acct},
            )
        ).scalar() == 0


async def test_rail_clients_still_work_and_refuse_duplicates(admin, engine):
    cid = "rc_" + secrets.token_hex(4)
    r = await admin.post("/admin/rail-clients", json={"client_id": cid, "label": "Partner X"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["client_id"] == cid and body["secret"].startswith("rcs_")
    async with engine.connect() as c:
        row = (
            await c.execute(
                text(
                    "SELECT a.owner_kind, a.owner_id, a.kind, a.nickname, a.daily_out_limit "
                    "FROM accounts a WHERE a.account_id = CAST(:a AS uuid)"
                ),
                {"a": body["settlement_account_id"]},
            )
        ).one()
    assert row == ("partner", cid, "settlement", "Partner X", None)
    again = await admin.post("/admin/rail-clients", json={"client_id": cid})
    assert again.status_code == 409
    assert len(await audit_rows(engine, target=cid, action="railclient.created")) <= 1
    accts = (await admin.get("/admin/accounts", params={"q": cid})).json()["items"]
    assert [a["owner_label"] for a in accts] == ["Partner X"]


# --- treasury -------------------------------------------------------------------------------


async def test_treasury_shape_without_dc(admin, monkeypatch):
    monkeypatch.setattr(settings, "dc_watch_firms", "")
    rails._REGISTRY.pop("dc_treasury", None)
    r = await admin.get("/admin/treasury")
    assert r.status_code == 200, r.text
    t = r.json()
    assert set(t) == {"system", "partners", "liabilities", "dc", "watched", "last_reconcile"}
    assert t["system"] and all(
        set(s) >= {"account_id", "kind", "balance", "held"} for s in t["system"]
    )
    lib = t["liabilities"]
    assert set(lib) == {"by_owner_kind", "total", "loans_outstanding"}
    assert "system" not in lib["by_owner_kind"] and "loan" not in lib["by_owner_kind"]
    assert Decimal(lib["total"]) == sum(Decimal(v) for v in lib["by_owner_kind"].values())
    assert t["dc"]["enabled"] is False and "backing" in t["dc"]
    assert t["watched"] == {"configured": False}


async def test_treasury_dc_float_and_watched_firms(admin, fake, monkeypatch):  # noqa: F811
    seen: list[tuple[str, str]] = []

    def recording(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, req.headers["authorization"]))
        if req.url.path.endswith("/555/balance"):
            return httpx.Response(200, json={"balance": "42.50"})
        if req.url.path.endswith("/666/balance"):
            return httpx.Response(403, json={"error": "FORBIDDEN", "message": "no"})
        return fake.handler(req)

    fake.rail._transport = httpx.MockTransport(recording)
    monkeypatch.setattr(
        settings,
        "dc_watch_firms",
        f"TSEInvestmentBank:555:{WATCH_TOKEN}, Broken:666:{WATCH_TOKEN}x ,malformed",
    )
    r = await admin.get("/admin/treasury")
    assert r.status_code == 200, r.text
    t = r.json()
    assert WATCH_TOKEN not in r.text
    assert t["watched"] == [
        {"name": "TSEInvestmentBank", "account_id": "555", "balance": "42.50"},
        {"name": "Broken", "account_id": "666", "error": "FORBIDDEN"},
    ]
    d = t["dc"]
    assert d["enabled"] is True and d["deposit_balance"] == "1000.00"
    assert Decimal(d["float_minus_backing"]) == Decimal("1000.00") - Decimal(d["backing"])
    assert ("/accounts/555/balance", f"Bearer {WATCH_TOKEN}") in [(p[-21:], a) for p, a in seen]
    assert ("/accounts/111/balance", "Bearer tok") in [(p[-21:], a) for p, a in seen]
    # cached: a second view makes no DC calls
    n = len(seen)
    assert (await admin.get("/admin/treasury")).json()["watched"] == t["watched"]
    assert len(seen) == n


async def test_watched_token_is_never_used_for_a_payout(
    new_client,
    admin,
    fake,  # noqa: F811
    fund,
    monkeypatch,
):
    calls: list[tuple[str, str, bytes]] = []

    def recording(req: httpx.Request) -> httpx.Response:
        calls.append((req.url.path, req.headers["authorization"], req.content))
        return fake.handler(req)

    fake.rail._transport = httpx.MockTransport(recording)
    monkeypatch.setattr(settings, "dc_watch_firms", f"TSEInvestmentBank:555:{WATCH_TOKEN}")
    c = await linked_client(new_client, fake, fund)
    assert (await admin.get("/admin/treasury")).status_code == 200  # reads the watched firm
    r = await c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "dc_treasury", "destination": "", "amount": "9"},
    )
    assert r.status_code == 200, r.text
    wid = r.json()["withdrawal_id"]
    await rails.process_withdrawals(limit=100_000)
    mine = [p for p in fake.payouts if p["key"] == f"bank-wd-{wid}"]
    assert len(mine) == 1 and mine[0]["fromAccountId"] == "111"
    payouts = [x for x in calls if x[0].endswith("/to-player")]
    assert payouts and all(x[1] == "Bearer tok" for x in payouts)
    assert all(b"555" not in x[2] for x in payouts)
    used = [x for x in calls if WATCH_TOKEN in x[1]]
    assert used and all(x[0].endswith("/api/v1/accounts/555/balance") for x in used)


def test_watch_firms_parsing(monkeypatch, caplog):
    monkeypatch.setattr(settings, "dc_watch_firms", f" A:1:{WATCH_TOKEN}:with:colons , bad, :2:x,")
    with caplog.at_level("WARNING"):
        assert dc.watch_firms() == [("A", "1", f"{WATCH_TOKEN}:with:colons")]
    assert WATCH_TOKEN not in caplog.text


async def test_reconcile_shows_no_drift(admin):
    r = await admin.get("/admin/treasury/reconcile")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["drifted"] == 0 and body["accounts"] == []
    assert body["postings_total"] in ("0", "0.0000") and body["ok"] is True
