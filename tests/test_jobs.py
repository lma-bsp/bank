from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.services import jobs, lending


def first_of_next_month(today):
    return (today.replace(day=1) + timedelta(days=32)).replace(day=1)


async def test_savings_interest_accrues_and_posts_once(new_client, fund, engine):
    c = await new_client("saver")
    sav = c.accounts["savings"]["account_id"]
    await fund(c, 3650, sav)
    today = datetime.now(UTC).date()
    nxt = first_of_next_month(today)
    async with engine.begin() as conn:
        await jobs.accrue_interest(conn, nxt)
        first = await jobs.post_monthly_interest(conn, nxt)
    assert first >= 1
    days = (nxt - today).days
    per_day = (Decimal(3650) * Decimal("0.02") / 365).quantize(Decimal("0.000001"))
    assert Decimal(await c.balance(sav)) == Decimal(3650) + lending.q(per_day * days)
    async with engine.begin() as conn:  # running again changes nothing
        await jobs.accrue_interest(conn, nxt)
        await jobs.post_monthly_interest(conn, nxt)
    assert Decimal(await c.balance(sav)) == Decimal(3650) + lending.q(per_day * days)
    h = (await c.get(f"/api/accounts/{sav}/history")).json()
    assert h[0]["kind"] == "interest" and h[0]["other"] == "interest_expense"


async def test_scheduled_transfers_run_retry_and_stop(new_client, fund, engine):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 100)
    when = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    r = await a.post(
        "/api/schedules",
        json={
            "from_account": a.checking,
            "to": "@" + b.me["handle"],
            "amount": "30",
            "frequency": "weekly",
            "first_run": when,
        },
    )
    assert r.status_code == 200
    assert (
        await a.post(
            "/api/schedules",
            json={
                "from_account": a.checking,
                "to": "@" + b.me["handle"],
                "amount": "1",
                "frequency": "weekly",
                "first_run": "2026-01-01T00:00:00",
            },
        )
    ).status_code == 400  # needs a timezone
    now = datetime.now(UTC) + timedelta(days=2)
    async with engine.begin() as conn:
        assert (await jobs.run_scheduled(conn, now))["ok"] >= 1
    assert await b.balance(b.checking) == "30.0000"
    s = (await a.get("/api/schedules")).json()[0]
    assert s["status"] == "active" and datetime.fromisoformat(s["next_run"]) > now
    async with engine.begin() as conn:  # same instant again: nothing due
        await jobs.run_scheduled(conn, now)
    assert await b.balance(b.checking) == "30.0000"
    # three failures (no funds) disable it instead of retrying forever
    await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "70"},
    )
    for k in range(3):
        async with engine.begin() as conn:
            await jobs.run_scheduled(conn, now + timedelta(days=8 + 2 * k))
    s = (await a.get("/api/schedules")).json()[0]
    assert s["status"] == "failed" and "insufficient" in s["last_error"]


async def test_cancelled_schedule_does_not_run(new_client, fund, engine):
    a, b = await new_client("alice"), await new_client("bob")
    await fund(a, 100)
    when = datetime.now(UTC).isoformat()
    sid = (
        await a.post(
            "/api/schedules",
            json={
                "from_account": a.checking,
                "to": "@" + b.me["handle"],
                "amount": "10",
                "frequency": "once",
                "first_run": when,
            },
        )
    ).json()["schedule_id"]
    await a.http.delete(f"/api/schedules/{sid}")
    async with engine.begin() as conn:
        await jobs.run_scheduled(conn, datetime.now(UTC) + timedelta(hours=1))
    assert await b.balance(b.checking) == "0"


async def test_statement_opening_closing_and_sharing(new_client, fund, engine):
    c, b = await new_client("alice"), await new_client("bob")
    await fund(c, 100)
    await c.post(
        "/api/transfers",
        json={
            "from_account": c.checking,
            "to": "@" + b.me["handle"],
            "amount": "40",
            "memo": "rent",
        },
    )
    today = datetime.now(UTC).date()
    start, end = today.replace(day=1), first_of_next_month(today)
    async with engine.begin() as conn:
        t1 = await jobs.generate_statement(conn, c.checking, start, end)
        t2 = await jobs.generate_statement(conn, c.checking, start, end)
    assert t1 == t2
    import httpx

    from app.main import app

    # The link opens for whoever can view the account; the token alone is not enough.
    s = (await c.get(f"/api/statements/{t1}")).json()
    assert (await c.get("/api/statements/nope")).status_code == 404
    assert (await b.get(f"/api/statements/{t1}")).status_code == 404
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as anon:
        assert (await anon.get(f"/api/statements/{t1}")).status_code == 401
        assert (await anon.get(f"/statements/{t1}")).status_code == 200  # the page itself
    assert s["opening"] == "0.0000" and s["closing"] == "60.0000"
    assert [x["amount"] for x in s["lines"]] == ["100.0000", "-40.0000"]
    assert s["account"].startswith("…") and "number" not in s  # no full number leaked
    # a month that has not ended cannot be generated on demand
    r = await c.post(
        f"/api/accounts/{c.checking}/statements", json={"year": today.year, "month": today.month}
    )
    assert r.status_code == 400


async def test_reconcile_detects_drift(engine):
    async with engine.begin() as conn:
        aid = (
            await conn.execute(
                text(
                    "INSERT INTO accounts (owner_kind, kind) VALUES ('customer','checking') RETURNING account_id"
                )
            )
        ).scalar_one()
        await conn.execute(
            text("INSERT INTO account_balances (account_id, balance) VALUES (:a, 5)"), {"a": aid}
        )
        res = await jobs.reconcile(conn)
        assert res["drifted"] >= 1
        await conn.rollback()
