"""Admin views: the all-accounts table, the unlock gate in front of customer drill-downs, the
global ledger feed (filters, keyset paging, CSV) and the drill-down actions.

The test database is shared and never reset, so every assertion is scoped to customers,
accounts or audit rows this test made."""

import csv
import io
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
from sqlalchemy import text

from app.main import app
from app.services import admin_views as av
from app.services.ledger import Leg, post_journal
from tests.conftest import Client
from tests.fakes import DMS, dm_code
from tests.test_core_flow import link_discord

# --- helpers shared with test_admin_logging / test_treasury_exchange ------------------------


def unique_ip() -> str:
    """A unique documentation-range address, sent as X-Forwarded-For (the ASGI peer 127.0.0.1
    is a trusted proxy), so audit rows can be told apart from every earlier run's."""
    return f"2001:db8:{secrets.token_hex(2)}:{secrets.token_hex(2)}::{secrets.token_hex(2)}"


async def audit_rows(engine, *, action: str | None = None, **where) -> list[dict]:
    """audit_log rows matching action (exact) and column=value filters, oldest first."""
    conds, params = [], {}
    if action is not None:
        conds.append("action = :action")
        params["action"] = action
    for k, v in where.items():
        assert k in ("actor_id", "target", "ip", "actor_kind")
        conds.append(f"{k} = :{k}")
        params[k] = v
    async with engine.connect() as c:
        rows = (
            await c.execute(
                text(
                    "SELECT audit_id, actor_kind, actor_id, action, target, detail, ip, user_agent "
                    f"FROM audit_log WHERE {' AND '.join(conds) or 'TRUE'} ORDER BY audit_id"
                ),
                params,
            )
        ).all()
    keys = ("audit_id", "actor_kind", "actor_id", "action", "target", "detail", "ip", "user_agent")
    return [dict(zip(keys, r, strict=True)) for r in rows]


async def make_admin(c: Client, engine) -> Client:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE customers SET role='admin' WHERE handle=:h"), {"h": c.me["handle"]}
        )
    return c


async def discord_admin(new_client, engine) -> Client:
    """An admin signed in 'with Discord': admin step-ups DM a code instead of passing."""
    c = await new_client("dadm")
    await link_discord(c)
    return await make_admin(c, engine)


async def unlock(c: Client) -> dict:
    """Unlock drill-downs for this session, answering the step-up if one is asked for."""
    r = await c.post("/admin/view-unlock")
    if r.status_code == 202:
        cid = r.json()["challenge_id"]
        r = await c.post(
            "/admin/view-unlock",
            headers={"x-step-up-challenge": cid, "x-step-up-code": dm_code(c.discord_id)},
        )
    assert r.status_code == 200, r.text
    return r.json()


def all_keys(obj) -> set[str]:
    out: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(k)
            out |= all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            out |= all_keys(v)
    return out


async def transfer(c: Client, to: str, amount: str, memo: str | None = None) -> dict:
    body = {"from_account": c.checking, "to": to, "amount": amount}
    if memo is not None:
        body["memo"] = memo
    r = await c.post("/api/transfers", json=body)
    assert r.status_code == 200, r.text
    return r.json()


# --- access ---------------------------------------------------------------------------------


async def test_admin_views_need_an_admin(new_client):
    user = await new_client("plain")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as anon:
        for path in (
            "/admin/accounts",
            "/admin/ledger",
            "/admin/journal-kinds",
            "/admin/audit",
            "/admin/treasury",
            "/admin/view-unlock",
            f"/admin/customers/{user.me['customer_id']}",
        ):
            assert (await anon.get(path)).status_code == 401, path
            assert (await user.get(path)).status_code == 403, path
    assert (await user.post("/admin/view-unlock")).status_code == 403


# --- accounts table -------------------------------------------------------------------------


async def test_accounts_list_math_filters_and_sort(new_client, admin, fund):
    a = await new_client("acct")
    await fund(a, 100)
    h = a.me["handle"]
    r = await admin.get("/admin/accounts", params={"q": "@" + h})
    assert r.status_code == 200, r.text
    body = r.json()
    items = body["items"]
    assert {i["kind"] for i in items} >= {"checking", "savings"}
    assert all(i["owner_label"] == "@" + h and i["owner_kind"] == "customer" for i in items)
    assert all(i["customer_id"] == a.me["customer_id"] for i in items)
    for i in items:
        assert Decimal(i["available"]) == (
            Decimal(i["balance"]) - Decimal(i["held"]) + Decimal(i["overdraft_limit"])
        )
    chk = next(i for i in items if i["account_id"] == a.checking)
    assert Decimal(chk["balance"]) == 100
    # totals per owner kind over the whole filter
    assert body["total"] == len(items)
    assert body["totals"]["customer"]["count"] == len(items)
    assert Decimal(body["totals"]["customer"]["balance"]) == 100
    # filters
    only = (await admin.get("/admin/accounts", params={"q": h, "kind": "checking"})).json()
    assert [i["account_id"] for i in only["items"]] == [a.checking]
    assert (await admin.get("/admin/accounts", params={"q": h, "owner_kind": "org"})).json()[
        "items"
    ] == []
    assert (await admin.get("/admin/accounts", params={"q": h, "status": "frozen"})).json()[
        "total"
    ] == 0
    by_number = (await admin.get("/admin/accounts", params={"q": chk["number"]})).json()
    assert [i["account_id"] for i in by_number["items"]] == [a.checking]
    # sort both ways, and paging
    desc = (await admin.get("/admin/accounts", params={"q": h, "sort": "-balance"})).json()
    asc = (await admin.get("/admin/accounts", params={"q": h, "sort": "balance"})).json()
    assert desc["items"][0]["account_id"] == a.checking
    assert asc["items"][-1]["account_id"] == a.checking
    page = (
        await admin.get(
            "/admin/accounts", params={"q": h, "sort": "-balance", "limit": 1, "offset": 1}
        )
    ).json()
    assert [i["account_id"] for i in page["items"]] == [desc["items"][1]["account_id"]]
    assert page["total"] == len(items)  # totals ignore paging
    # sort keys are whitelisted
    bad = await admin.get("/admin/accounts", params={"sort": "balance; DROP TABLE accounts"})
    assert bad.status_code == 400


async def test_customer_list_has_totals_and_status_filter(new_client, admin, fund):
    a = await new_client("cl")
    await fund(a, 40)
    rows = (await admin.get("/admin/customers", params={"q": a.me["handle"]})).json()
    assert len(rows) == 1
    row = rows[0]
    assert row["customer_id"] == a.me["customer_id"]
    assert Decimal(row["total_balance"]) == 40 and row["accounts"] >= 2
    assert row["last_login"] is not None
    assert (
        await admin.get("/admin/customers", params={"q": a.me["handle"], "status": "frozen"})
    ).json() == []
    assert (await admin.get("/admin/customers", params={"sort": "nope"})).status_code == 400


# --- unlock gate ----------------------------------------------------------------------------


async def test_drill_down_is_locked_until_a_dev_admin_unlocks(new_client, admin, engine):
    a = await new_client("dd")
    path = f"/admin/customers/{a.me['customer_id']}"
    r = await admin.get(path)
    assert r.status_code == 428 and r.json()["detail"] == "admin_view_locked"
    for p in (
        f"/admin/accounts/{a.checking}",
        f"/admin/accounts/{a.checking}/history",
        f"/admin/customers/{a.me['customer_id']}/withdrawals",
        "/admin/ledger.csv",
    ):
        assert (await admin.get(p)).status_code == 428, p
    st = (await admin.get("/admin/view-unlock")).json()
    assert st["unlocked"] is False and st["until"] is None
    # the prototype login has nowhere to DM a code: one POST unlocks
    r = await admin.post("/admin/view-unlock")
    assert r.status_code == 200, r.text
    assert r.json()["unlocked"] is True and r.json()["minutes"] == 15
    until = datetime.fromisoformat(r.json()["until"])
    assert timedelta(minutes=14) < until - datetime.now(UTC) <= timedelta(minutes=15, seconds=5)
    st = (await admin.get("/admin/view-unlock")).json()
    assert st["unlocked"] is True and st["until"] == r.json()["until"]
    assert (await admin.get(path)).status_code == 200
    # Lock ends it
    assert (await admin.post("/admin/view-lock")).json() == {"unlocked": False, "until": None}
    assert (await admin.get(path)).status_code == 428
    aid = admin.me["customer_id"]
    assert len(await audit_rows(engine, action="admin.view_unlocked", actor_id=aid)) == 1
    assert len(await audit_rows(engine, action="admin.view_locked", actor_id=aid)) == 1


async def test_discord_admin_unlocks_once_for_every_customer(new_client, engine):
    boss = await discord_admin(new_client, engine)
    a, b = await new_client("x"), await new_client("y")
    r = await boss.post("/admin/view-unlock")
    assert r.status_code == 202 and r.json()["retry"] is True, r.text
    cid = r.json()["challenge_id"]
    assert DMS[-1][0] == boss.discord_id
    assert (await boss.get(f"/admin/customers/{a.me['customer_id']}")).status_code == 428
    r = await boss.post(
        "/admin/view-unlock",
        headers={"x-step-up-challenge": cid, "x-step-up-code": dm_code(boss.discord_id)},
    )
    assert r.status_code == 200 and r.json()["unlocked"] is True, r.text
    dms = sum(1 for d, _ in DMS if d == boss.discord_id)
    for c in (a, b):
        r = await boss.get(f"/admin/customers/{c.me['customer_id']}")
        assert r.status_code == 200, r.text
        assert r.json()["profile"]["handle"] == c.me["handle"]
    assert sum(1 for d, _ in DMS if d == boss.discord_id) == dms  # no second prompt
    # the code was spent: replaying the unlock asks again
    r = await boss.post(
        "/admin/view-unlock",
        headers={"x-step-up-challenge": cid, "x-step-up-code": dm_code(boss.discord_id)},
    )
    assert r.status_code == 410


async def test_unlock_expires_and_is_per_session(new_client, admin, engine):
    a = await new_client("exp")
    path = f"/admin/customers/{a.me['customer_id']}"
    await unlock(admin)
    assert (await admin.get(path)).status_code == 200
    # a second sign-in of the same admin is a different session: still locked
    other = Client(admin.name)
    try:
        await other.start()
        assert other.me["customer_id"] == admin.me["customer_id"]
        assert (await other.get(path)).status_code == 428
    finally:
        await other.http.aclose()
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE sessions SET admin_view_until = now() - interval '1 second' "
                "WHERE customer_id = :c AND admin_view_until IS NOT NULL"
            ),
            {"c": UUID(admin.me["customer_id"])},
        )
    assert (await admin.get(path)).status_code == 428
    assert (await admin.get("/admin/view-unlock")).json()["unlocked"] is False


# --- drill-down -----------------------------------------------------------------------------


async def test_drill_down_shape_never_leaks_secrets_and_is_audited(new_client, admin, fund, engine):
    a = await new_client("shape")
    await fund(a, 60)
    card = await a.post("/api/cards", json={"account_id": a.checking})
    assert card.status_code == 200, card.text
    pan = card.json().get("card_number") or card.json().get("pan")
    await a.post(
        "/api/withdrawals",
        json={"account_id": a.checking, "rail": "mock", "destination": "p", "amount": "5"},
    )
    await unlock(admin)
    cid = a.me["customer_id"]
    r = await admin.get(f"/admin/customers/{cid}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) >= {
        "profile",
        "accounts",
        "orgs",
        "loans",
        "cards",
        "withdrawals",
        "minecraft",
        "sessions",
        "audit",
    }
    assert d["profile"]["customer_id"] == cid
    assert a.checking in {x["account_id"] for x in d["accounts"]}
    assert len(d["cards"]) == 1 and d["cards"][0]["last4"]
    assert d["withdrawals"]["items"][0]["amount"] == "5.0000"
    assert d["sessions"] and "ip" in d["sessions"][0]
    assert not all_keys(d) & {"pan", "pan_hash", "cvv_hash", "token_hash", "secret", "code_hash"}
    if pan:
        assert pan not in r.text
    r = await admin.get(f"/admin/accounts/{a.checking}")
    assert r.status_code == 200 and r.json()["owner_label"] == "@" + a.me["handle"]
    assert r.json()["cards"] and not all_keys(r.json()) & {"pan", "pan_hash"}
    r = await admin.get(f"/admin/customers/{cid}/withdrawals", params={"limit": 1})
    assert r.status_code == 200 and len(r.json()["items"]) == 1 and r.json()["next"]
    r2 = await admin.get(f"/admin/customers/{cid}/withdrawals", params={"before": r.json()["next"]})
    assert r2.status_code == 200 and r2.json()["items"] == []
    assert (await admin.get(f"/admin/customers/{UUID(int=0)}")).status_code == 404
    assert (await admin.get(f"/admin/accounts/{UUID(int=0)}")).status_code == 404
    # who looked at whom is on record
    seen = await audit_rows(engine, action="admin.viewed", actor_id=admin.me["customer_id"])
    whats = {(x["detail"]["what"], x["target"]) for x in seen}
    assert ("customer", cid) in whats
    assert ("account", a.checking) in whats
    assert ("withdrawals", cid) in whats


async def test_history_pages_with_journal_id_and_reveals_private_handles(
    new_client, admin, fund, engine
):
    a, shy = await new_client("hist"), await new_client("shy")
    for amt in (10, 20, 30):
        await fund(a, amt)
    await fund(shy, 50)
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE customers SET visible = false WHERE handle = :h"), {"h": shy.me["handle"]}
        )
    await transfer(shy, a.checking, "5")
    await unlock(admin)
    url = f"/admin/accounts/{a.checking}/history"
    first = (await admin.get(url, params={"limit": 2})).json()
    assert len(first["items"]) == 2 and first["next"] == first["items"][-1]["id"]
    assert all(UUID(i["journal_id"]) for i in first["items"])
    # the admin sees the private payer's handle; the customer does not
    assert first["items"][0]["other"] == shy.me["handle"]
    own = (await a.get(f"/api/accounts/{a.checking}/history")).json()
    own = own["items"] if isinstance(own, dict) else own
    assert own[0]["other"] == "private"
    rest = (await admin.get(url, params={"limit": 2, "before": first["next"]})).json()
    assert len(rest["items"]) == 2
    last = (await admin.get(url, params={"limit": 2, "before": rest["next"]})).json()
    assert len(last["items"]) == 0 and last["next"] is None
    ids = [i["id"] for i in first["items"] + rest["items"]]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == 4
    assert (await admin.get(f"/admin/accounts/{UUID(int=0)}/history")).status_code == 404
    seen = await audit_rows(
        engine, action="admin.viewed", actor_id=admin.me["customer_id"], target=a.checking
    )
    assert [x["detail"]["what"] for x in seen].count("history") == 3


async def test_reverse_from_the_drill_down(new_client, admin, fund):
    a, b = await new_client("rv"), await new_client("rw")
    await fund(a, 50)
    await transfer(a, "@" + b.me["handle"], "12")
    await unlock(admin)
    items = (await admin.get(f"/admin/accounts/{a.checking}/history")).json()["items"]
    jid = next(i["journal_id"] for i in items if i["amount"] == "-12.0000")
    r = await admin.post(f"/admin/journals/{jid}/reverse")
    assert r.status_code == 200 and r.json()["created"] is True, r.text
    assert Decimal(await a.balance(a.checking)) == 50
    assert Decimal(await b.balance(b.checking)) == 0
    feed = (await admin.get("/admin/ledger", params={"account": a.checking})).json()["items"]
    orig = next(j for j in feed if j["journal_id"] == jid)
    rev = next(j for j in feed if j["reverses"] == jid)
    assert orig["reversed"] is True and rev["reversed"] is False
    assert rev["journal_id"] == r.json()["journal_id"]
    # a second reverse is idempotent
    again = await admin.post(f"/admin/journals/{jid}/reverse")
    assert again.status_code == 200 and again.json()["created"] is False


# --- ledger feed ----------------------------------------------------------------------------


async def test_ledger_feed_filters(new_client, admin, fund, engine):
    a, b = await new_client("lf"), await new_client("lg")
    await fund(a, 100)
    memo = "ledger " + secrets.token_hex(4)
    await transfer(a, "@" + b.me["handle"], "7.5", memo)
    # unfiltered is open; narrowing to one customer or account is a drill-down
    assert (await admin.get("/admin/ledger", params={"limit": 1})).status_code == 200
    for f in ({"customer": "@" + a.me["handle"]}, {"account": a.checking}):
        r = await admin.get("/admin/ledger", params=f)
        assert r.status_code == 428 and r.json()["detail"] == "admin_view_locked", f
    await unlock(admin)
    r = await admin.get("/admin/ledger", params={"customer": "@" + a.me["handle"]})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 2 and r.json()["next"] is None
    tx = next(j for j in items if j["memo"] == memo)
    dep = next(j for j in items if j is not tx)
    assert tx["gross"] == "7.5000" and Decimal(dep["gross"]) == 100
    legs = {leg["account_id"]: leg for leg in tx["legs"]}
    assert (
        legs[a.checking]["amount"] == "-7.5000"
        and legs[a.checking]["label"] == "@" + a.me["handle"]
    )
    assert legs[b.checking]["amount"] == "7.5000" and legs[b.checking]["owner_kind"] == "customer"
    kinds = (await admin.get("/admin/journal-kinds")).json()
    assert tx["kind"] in kinds and dep["kind"] in kinds and kinds == sorted(kinds)

    async def ids(**params) -> list[str]:
        r = await admin.get("/admin/ledger", params=params)
        assert r.status_code == 200, (params, r.text)
        return [j["journal_id"] for j in r.json()["items"]]

    cust = {"customer": a.me["handle"]}
    assert await ids(**cust, kind=tx["kind"]) == [tx["journal_id"]]
    assert await ids(account=b.checking) == [tx["journal_id"]]
    number = b.accounts["checking"]["number"]
    assert await ids(account=number) == [tx["journal_id"]]
    assert await ids(**cust, min="7", max="8") == [tx["journal_id"]]
    assert await ids(**cust, min="50") == [dep["journal_id"]]
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    assert await ids(**cust, since=future) == []
    assert set(await ids(**cust, until=future)) == {tx["journal_id"], dep["journal_id"]}
    assert await ids(customer="@nobody_" + secrets.token_hex(4)) == []
    assert await ids(account="4" + "0" * 9) == []  # well-formed but unknown
    assert (await admin.get("/admin/ledger", params={"account": "abc"})).status_code == 400
    assert (await admin.get("/admin/ledger", params={"since": "yesterday"})).status_code == 400
    assert (await admin.get("/admin/ledger", params={"min": "lots"})).status_code == 400
    assert (await admin.get("/admin/ledger", params={"before": "nope"})).status_code == 400
    # the first page of a search is audited (paging is not)
    seen = await audit_rows(engine, action="admin.viewed", actor_id=admin.me["customer_id"])
    assert any(
        x["target"] == "ledger" and x["detail"].get("customer") == "@" + a.me["handle"]
        for x in seen
    )


async def test_ledger_accepts_date_only_since_and_until(new_client, admin, fund):
    """The admin UI's date inputs send YYYY-MM-DD."""
    a = await new_client("day")
    await fund(a, 3)
    await unlock(admin)
    today = datetime.now(UTC).date()
    cust = {"customer": a.me["handle"]}
    r = await admin.get(
        "/admin/ledger",
        params={
            **cust,
            "since": (today - timedelta(days=1)).isoformat(),
            "until": (today + timedelta(days=2)).isoformat(),
        },
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["items"]) == 1
    r = await admin.get(
        "/admin/ledger", params={**cust, "since": (today + timedelta(days=2)).isoformat()}
    )
    assert r.status_code == 200 and r.json()["items"] == []
    r = await admin.get("/admin/audit", params={"since": today.isoformat(), "limit": 1})
    assert r.status_code == 200, r.text


async def test_ledger_until_date_includes_that_day(new_client, admin, fund):
    """A date-only until is inclusive (end of that day, UTC)."""
    a = await new_client("incl")
    await fund(a, 3)
    await unlock(admin)
    today = datetime.now(UTC).date()
    cust = {"customer": a.me["handle"]}
    r = await admin.get("/admin/ledger", params={**cust, "until": today.isoformat()})
    assert r.status_code == 200 and len(r.json()["items"]) == 1, r.text
    r = await admin.get("/admin/ledger", params={**cust, "since": today.isoformat()})
    assert r.status_code == 200 and len(r.json()["items"]) == 1, r.text
    yesterday = (today - timedelta(days=1)).isoformat()
    r = await admin.get("/admin/ledger", params={**cust, "until": yesterday})
    assert r.status_code == 200 and r.json()["items"] == []
    # naive times are UTC: an hour ago (written without an offset) still includes it
    hour_ago = (datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    r = await admin.get("/admin/ledger", params={**cust, "since": hour_ago})
    assert r.status_code == 200 and len(r.json()["items"]) == 1
    hour_ahead = (datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None).isoformat()
    r = await admin.get("/admin/ledger", params={**cust, "since": hour_ahead})
    assert r.status_code == 200 and r.json()["items"] == []


async def test_ledger_keyset_paging_across_a_shared_created_ts(new_client, admin, fund, engine):
    a, b = await new_client("ks"), await new_client("kt")
    await fund(a, 20)
    tag = secrets.token_hex(4)
    async with engine.begin() as c:  # one transaction: every journal gets the same now()
        for i in range(5):
            await post_journal(
                c,
                kind="transfer",
                idempotency_key=f"test-keyset-{tag}-{i}",
                legs=[Leg(UUID(a.checking), Decimal(-1)), Leg(UUID(b.checking), Decimal(1))],
                memo=f"keyset {i}",
            )
    await unlock(admin)
    seen: list[dict] = []
    before = ""
    pages = 0
    while True:
        r = await admin.get(
            "/admin/ledger", params={"account": b.checking, "limit": 2, "before": before}
        )
        assert r.status_code == 200, r.text
        seen += r.json()["items"]
        pages += 1
        before = r.json()["next"]
        if not before:
            break
        assert pages < 10
    assert len(seen) == 5 and len({j["journal_id"] for j in seen}) == 5
    assert len({j["ts"] for j in seen}) == 1  # all share one created_ts
    ids = [UUID(j["journal_id"]) for j in seen]
    assert ids == sorted(ids, reverse=True)
    assert pages == 3


async def test_ledger_csv_is_gated_audited_and_escapes_formulas(new_client, admin, fund, engine):
    a, b = await new_client("csv"), await new_client("csw")
    await fund(a, 30)
    await transfer(a, "@" + b.me["handle"], "5", "=HYPERLINK(1)")
    assert (await admin.get("/admin/ledger.csv", params={"account": a.checking})).status_code == 428
    await unlock(admin)
    r = await admin.get("/admin/ledger.csv", params={"account": a.checking})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0][:3] == ["ts", "journal_id", "kind"] and rows[0][-1] == "amount"
    body = rows[1:]
    assert len(body) == 2 + 2  # deposit and transfer, two legs each
    memo_cells = {row[3] for row in body}
    assert "'=HYPERLINK(1)" in memo_cells and "=HYPERLINK(1)" not in memo_cells
    amounts = {row[-1] for row in body}
    assert "-5.0000" in amounts  # numbers stay numbers
    # unknown customer: header only
    r = await admin.get("/admin/ledger.csv", params={"customer": "@nobody_" + secrets.token_hex(4)})
    assert r.status_code == 200 and len(list(csv.reader(io.StringIO(r.text)))) == 1
    ex = await audit_rows(engine, action="admin.exported", actor_id=admin.me["customer_id"])
    assert any(x["target"] == "ledger" and x["detail"].get("account") == a.checking for x in ex)


def test_csv_cell_guards_formulas():
    assert av.csv_cell("=1+1") == "'=1+1"
    assert av.csv_cell("+1") == "'+1"
    assert av.csv_cell("-1") == "'-1"
    assert av.csv_cell("@SUM(A1)") == "'@SUM(A1)"
    assert av.csv_cell("\tx") == "'\tx"
    assert av.csv_cell("plain") == "plain"
    assert av.csv_cell(Decimal("-5.0000")) == "-5.0000"
    assert av.csv_cell(None) == ""
