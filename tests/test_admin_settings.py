"""Admin settings (pages, account products and fees, withdrawal methods) and account closing."""

from datetime import date
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import text

from app.services import jobs, rails
from app.services.rails import WithdrawResult


@pytest_asyncio.fixture
async def restore_settings(engine):
    """Settings are global: put them back so other tests see the defaults."""
    async with engine.begin() as conn:
        products = (await conn.execute(text("SELECT * FROM account_products"))).mappings().all()
        await conn.execute(text("DELETE FROM withdrawal_methods"))
        await conn.execute(text("DELETE FROM bank_settings"))
    yield
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM withdrawal_methods"))
        await conn.execute(text("DELETE FROM bank_settings"))
        for p in products:
            cols = [k for k in p if k != "kind"]
            await conn.execute(
                text(
                    f"UPDATE account_products SET {', '.join(f'{k}=:{k}' for k in cols)} "
                    "WHERE kind=:kind"
                ),
                dict(p),
            )


async def acct(client, kind):
    await client.refresh()
    return client.accounts[kind]


# --- pages ---------------------------------------------------------------------------------


async def test_disabled_page_hides_api_for_customers_only(new_client, admin, restore_settings):
    c = await new_client("pg")
    assert (await c.get("/api/cards")).status_code == 200
    r = await admin.http.put("/admin/pages", json={"disabled": ["cards", "loans", "withdraw"]})
    assert r.json()["disabled"] == ["cards", "loans", "withdraw"]
    assert (await c.get("/auth/config")).json()["disabled_pages"] == ["cards", "loans", "withdraw"]
    assert (await c.get("/api/cards")).status_code == 403
    assert (await c.get("/api/loans")).status_code == 403
    assert (await c.get("/api/loans/products")).status_code == 200  # public list stays up
    w = await c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "mock", "destination": "x", "amount": "1"},
    )
    assert w.status_code == 403
    assert (await c.get("/api/orgs")).status_code == 200  # business still on
    assert (await admin.get("/api/cards")).status_code == 200  # admins see everything
    bad = await admin.http.put("/admin/pages", json={"disabled": ["accounts"]})
    assert bad.status_code == 400
    assert (await c.http.put("/admin/pages", json={"disabled": []})).status_code == 403


# --- account products ----------------------------------------------------------------------


async def test_product_terms_apply_to_existing_accounts_except_custom(
    new_client, admin, restore_settings
):
    a, b = await new_client("pa"), await new_client("pb")
    b_sav = (await acct(b, "savings"))["account_id"]
    await admin.post(f"/admin/accounts/{b_sav}/limits", json={"interest_rate_apy": "0.05"})
    r = await admin.http.put("/admin/products/savings", json={"interest_rate_apy": "0.031"})
    assert r.status_code == 200 and r.json()["accounts_updated"] >= 1
    assert Decimal((await acct(a, "savings"))["apy"]) == Decimal("0.031")
    assert Decimal((await acct(b, "savings"))["apy"]) == Decimal("0.05")  # custom terms kept
    new = await new_client("pn")
    assert Decimal((await acct(new, "savings"))["apy"]) == Decimal("0.031")
    assert (await admin.post(f"/admin/accounts/{b_sav}/reset-terms")).status_code == 200
    assert Decimal((await acct(b, "savings"))["apy"]) == Decimal("0.031")
    products = {p["kind"]: p for p in (await admin.get("/admin/products")).json()}
    assert Decimal(products["savings"]["interest_rate_apy"]) == Decimal("0.031")
    assert (await admin.http.put("/admin/products/bogus", json={})).status_code == 404
    empty = await admin.http.put("/admin/products/savings", json={"monthly_fee": None})
    assert empty.status_code == 400


async def test_transfer_fee_only_when_paying_someone_else(
    new_client, admin, fund, restore_settings, engine
):
    a, b = await new_client("fa"), await new_client("fb")
    await fund(a, 1000)
    await admin.http.put(
        "/admin/products/checking", json={"transfer_fee_flat": "1", "transfer_fee_pct": "0.01"}
    )
    async with engine.begin() as conn:
        income0 = await fee_income(conn)
    r = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "100"},
    )
    assert r.status_code == 200 and Decimal(r.json()["fee"]) == Decimal("2")
    assert await a.balance(a.checking) == "898.0000"
    assert await b.balance(b.checking) == "100.0000"
    async with engine.begin() as conn:
        assert await fee_income(conn) - income0 == Decimal("2")
    sav = (await acct(a, "savings"))["account_id"]
    own = await a.post(
        "/api/transfers", json={"from_account": a.checking, "to": sav, "amount": "50"}
    )
    assert Decimal(own.json()["fee"]) == 0 and await a.balance(a.checking) == "848.0000"
    hist = (await b.get(f"/api/accounts/{b.checking}/history")).json()
    assert "fee_income" not in (hist[0]["other"] or "")


async def fee_income(conn) -> Decimal:
    return (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(b.balance),0) FROM account_balances b JOIN accounts a "
                "USING (account_id) WHERE a.owner_kind='system' AND a.kind='fee_income'"
            )
        )
    ).scalar_one()


async def test_maintenance_fee_monthly_waived_and_never_overdraws(
    new_client, admin, fund, restore_settings, engine
):
    rich, poor, broke = await new_client("mr"), await new_client("mp"), await new_client("mb")
    await fund(rich, 600)
    await fund(poor, 100)
    await admin.http.put(
        "/admin/products/checking", json={"monthly_fee": "3", "monthly_fee_waive_min": "500"}
    )
    t = date.today()
    next_first = date(t.year + (t.month == 12), t.month % 12 + 1, 1)
    for _ in range(2):  # a second run in the same month charges nothing new
        async with engine.begin() as conn:
            await jobs.charge_maintenance_fees(conn, next_first)
    assert await rich.balance(rich.checking) == "600.0000"
    assert await poor.balance(poor.checking) == "97.0000"
    assert Decimal(await broke.balance(broke.checking)) == 0


# --- withdrawal methods --------------------------------------------------------------------


async def wd(c, amount):
    return await c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "mock", "destination": "p", "amount": str(amount)},
    )


async def test_withdrawal_method_settings(new_client, admin, fund, restore_settings, monkeypatch):
    c = await new_client("wm")
    await fund(c, 200)
    put = lambda body: admin.http.put("/admin/withdrawal-methods/mock", json=body)  # noqa: E731
    assert (await put({"enabled": False})).status_code == 200
    assert all(m["key"] != "mock" for m in (await c.get("/api/rails")).json())
    assert (await wd(c, 5)).status_code == 409
    await put({"enabled": True, "label": "Test payout", "min_amount": "10", "max_amount": "50"})
    m = next(m for m in (await c.get("/api/rails")).json() if m["key"] == "mock")
    assert m["label"] == "Test payout" and Decimal(m["min_amount"]) == 10
    assert (await wd(c, 5)).status_code == 400
    assert (await wd(c, 60)).status_code == 400
    assert (await put({"min_amount": "100"})).status_code == 400  # min above max
    await put({"fee_flat": "1", "fee_pct": "0.1"})
    r = await wd(c, 20)
    assert r.status_code == 200 and Decimal(r.json()["fee"]) == Decimal("3")
    assert await c.balance(c.checking) == "177.0000"

    async def fail(self, destination, amount, idempotency_key, note):
        return WithdrawResult(ok=False, safe_to_reverse=True, error="nope")

    monkeypatch.setattr(rails.MockRail, "withdraw", fail)
    await rails.process_withdrawals(limit=500)
    assert await c.balance(c.checking) == "200.0000"  # amount and fee refunded
    assert (await admin.http.put("/admin/withdrawal-methods/nope", json={})).status_code == 404


# --- closing accounts ----------------------------------------------------------------------


async def test_close_account_sweeps_balance_then_hides_it(new_client, fund, engine):
    c, other = await new_client("cl"), await new_client("co")
    sav = await acct(c, "savings")
    await fund(c, 300, sav["account_id"])
    url = f"/api/accounts/{sav['account_id']}/close"
    assert (await c.post(url, json={})).status_code == 400  # money left, nowhere to send it
    assert (await other.post(url, json={"sweep_to": other.checking})).status_code == 404
    r = await c.post(url, json={"sweep_to": c.checking})
    assert r.status_code == 200 and r.json()["swept"] == "300.0000"
    assert await c.balance(c.checking) == "300.0000"
    await c.refresh()
    assert "savings" not in c.accounts  # hidden from the list
    pay = await other.post(
        "/api/transfers", json={"from_account": other.checking, "to": sav["number"], "amount": "1"}
    )
    assert pay.status_code in (400, 409)  # a closed account receives nothing
    async with engine.begin() as conn:  # still there, with its history
        row = (
            await conn.execute(
                text(
                    "SELECT a.status, (SELECT count(*) FROM postings p WHERE p.account_id=a.account_id) "
                    "FROM accounts a WHERE account_id=:a"
                ),
                {"a": sav["account_id"]},
            )
        ).one()
    assert row[0] == "closed" and row[1] == 2
    again = await c.post(url, json={"sweep_to": c.checking})
    assert again.status_code == 409


async def test_close_refuses_last_checking_and_needs_discord_for_large_sweep(new_client, fund):
    c, other = await new_client("cx"), await new_client("cy")
    last = await c.post(f"/api/accounts/{c.checking}/close", json={})
    assert last.status_code == 409
    sav = (await acct(c, "savings"))["account_id"]
    await fund(c, 600, sav)
    big = await c.post(f"/api/accounts/{sav}/close", json={"sweep_to": "@" + other.me["handle"]})
    assert big.status_code == 403  # step-up needs Discord; prototype login cannot confirm
    empty = await c.post("/api/accounts", json={"kind": "savings"})
    r = await c.post(f"/api/accounts/{empty.json()['account_id']}/close", json={})
    assert r.status_code == 200 and r.json()["swept"] == "0.0000"
