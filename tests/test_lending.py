from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.services import jobs, lending


async def product(c, name="Starter Loan"):
    return next(p for p in (await c.get("/api/loans/products")).json() if p["name"] == name)


def test_schedule_sums_exactly_and_handles_zero_rate():
    from datetime import date

    rows = lending.build_schedule(Decimal("1000"), Decimal("0.12"), 7, date(2026, 1, 31))
    assert sum(r["principal"] for r in rows) == Decimal("1000")
    assert rows[0]["due_date"] == date(2026, 2, 28) and rows[1]["due_date"] == date(2026, 3, 31)
    assert all(r["interest"] >= 0 for r in rows) and rows[-1]["interest"] < rows[0]["interest"]
    z = lending.build_schedule(Decimal("100"), Decimal("0"), 3, date(2026, 1, 1))
    assert [r["principal"] for r in z] == [
        Decimal("33.3333"),
        Decimal("33.3333"),
        Decimal("33.3334"),
    ]


async def test_apply_pending_then_admin_approves(new_client, admin, fund):
    c = await new_client("borrower")
    await fund(c, 600)
    p = await product(c)
    body = {
        "product_id": p["product_id"],
        "amount": "1200",
        "term_months": 6,
        "deposit_account": c.checking,
        "repay_account": c.checking,
    }
    r = await c.post("/api/loans", json=body)
    assert r.status_code == 200 and r.json()["status"] == "pending"
    loan = r.json()["loan_id"]
    assert (await c.post(f"/admin/loans/{loan}/approve", json={})).status_code == 403
    assert any(x["loan_id"] == loan for x in (await admin.get("/admin/loans")).json())
    assert (
        await admin.post(f"/admin/loans/{loan}/approve", json={"note": "ok"})
    ).status_code == 200
    # 1% origination fee is taken from the proceeds
    assert await c.balance(c.checking) == "1788.0000"
    detail = (await c.get(f"/api/loans/{loan}")).json()
    assert len(detail["schedule"]) == 6
    assert sum(Decimal(r["principal"]) for r in detail["schedule"]) == Decimal("1200")
    assert (await admin.post(f"/admin/loans/{loan}/approve", json={})).status_code == 409


async def test_auto_approve_with_strong_balance(new_client, fund):
    c = await new_client("rich")
    await fund(c, 20000)
    p = await product(c)
    r = await c.post(
        "/api/loans",
        json={
            "product_id": p["product_id"],
            "amount": "500",
            "term_months": 3,
            "deposit_account": c.checking,
            "repay_account": c.checking,
        },
    )
    assert r.json()["status"] == "active" and r.json()["score"] >= 650


async def test_range_and_score_gates(new_client):
    c = await new_client("nobody")
    p = await product(c)
    base = {
        "product_id": p["product_id"],
        "deposit_account": c.checking,
        "repay_account": c.checking,
    }
    assert (
        await c.post("/api/loans", json={**base, "amount": "50", "term_months": 6})
    ).status_code == 400
    assert (
        await c.post("/api/loans", json={**base, "amount": "500", "term_months": 24})
    ).status_code == 400
    g = await product(c, "Growth Loan")
    r = await c.post(
        "/api/loans",
        json={**base, "product_id": g["product_id"], "amount": "2000", "term_months": 12},
    )
    assert r.status_code == 403 and "credit score" in r.text  # new customer < 620


async def test_cannot_borrow_into_someone_elses_account(new_client):
    a, b = await new_client("a"), await new_client("b")
    p = await product(a)
    r = await a.post(
        "/api/loans",
        json={
            "product_id": p["product_id"],
            "amount": "500",
            "term_months": 6,
            "deposit_account": b.checking,
            "repay_account": a.checking,
        },
    )
    assert r.status_code == 404


async def test_autopay_late_fee_delinquency_and_writeoff(new_client, admin, fund, engine):
    c = await new_client("late")
    await fund(c, 100)
    p = await product(c)
    r = await c.post(
        "/api/loans",
        json={
            "product_id": p["product_id"],
            "amount": "1000",
            "term_months": 4,
            "deposit_account": c.accounts["savings"]["account_id"],
            "repay_account": c.checking,
        },
    )
    loan = r.json()["loan_id"]
    await admin.post(f"/admin/loans/{loan}/approve", json={})
    now = datetime.now(UTC)

    async def run(days):
        async with engine.begin() as conn:
            await lending.run_due(conn, now + timedelta(days=days))

    async def state():
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT n, paid_ts IS NOT NULL, late_fee_charged FROM loan_schedule "
                        "WHERE loan_id = CAST(:l AS uuid) ORDER BY n"
                    ),
                    {"l": loan},
                )
            ).all()
        return rows

    async def loan_status():
        return next(x for x in (await c.get("/api/loans")).json() if x["loan_id"] == loan)["status"]

    # checking holds 100 but installment 1 is ~260: it fails, then a late fee after the grace period
    await run(31)
    assert (await state())[0][1:] == (False, False)
    await run(40)
    assert (await state())[0][1:] == (False, True)
    fee_balance = await c.balance(c.checking)
    assert fee_balance == "90.0000"  # 100 - 10 late fee
    await run(41)
    assert await c.balance(c.checking) == fee_balance  # the fee is charged once
    assert await loan_status() == "delinquent"
    # money arrives, autopay collects the overdue installment and the loan recovers
    await fund(c, 1000)
    await run(42)
    assert (await state())[0][1] is True
    balance_after = await c.balance(c.checking)
    await run(42)  # idempotent: no second collection
    assert await c.balance(c.checking) == balance_after
    assert await loan_status() == "active"
    # write-off needs a delinquent loan
    assert (await admin.post(f"/admin/loans/{loan}/writeoff")).status_code == 409


async def test_payoff_and_writeoff_keep_ledger_balanced(new_client, admin, fund, engine):
    c, d = await new_client("payoff"), await new_client("default")
    await fund(c, 3000)
    p = await product(c)
    loan = (
        await c.post(
            "/api/loans",
            json={
                "product_id": p["product_id"],
                "amount": "1000",
                "term_months": 6,
                "deposit_account": c.checking,
                "repay_account": c.checking,
            },
        )
    ).json()["loan_id"]
    await admin.post(f"/admin/loans/{loan}/approve", json={})
    quote = (await c.get(f"/api/loans/{loan}")).json()["payoff"]
    assert Decimal(quote["total"]) > Decimal("1000")
    assert (await c.post(f"/api/loans/{loan}/payoff")).json()["status"] == "paid"
    assert (
        next(x for x in (await c.get("/api/loans")).json() if x["loan_id"] == loan)["outstanding"]
        == "0.0000"
    )
    # a borrower who never pays is written off
    await fund(d, 100)
    l2 = (
        await d.post(
            "/api/loans",
            json={
                "product_id": p["product_id"],
                "amount": "400",
                "term_months": 3,
                "deposit_account": d.accounts["savings"]["account_id"],
                "repay_account": d.checking,
            },
        )
    ).json()["loan_id"]
    await admin.post(f"/admin/loans/{l2}/approve", json={})
    async with engine.begin() as conn:
        await lending.run_due(conn, datetime.now(UTC) + timedelta(days=45))
    assert (await admin.post(f"/admin/loans/{l2}/writeoff")).json()["status"] == "written_off"
    async with engine.connect() as conn:
        assert (
            await conn.execute(text("SELECT COALESCE(SUM(amount),0) FROM postings"))
        ).scalar_one() == 0
        assert await jobs.reconcile(conn) == {"drifted": 0, "total": "0.0000"}


async def test_overdraft_limit_and_interest(new_client, admin, fund, engine):
    c, other = await new_client("od"), await new_client("other")
    await fund(c, 50)
    body = {"from_account": c.checking, "to": "@" + other.me["handle"], "amount": "80"}
    assert (await c.post("/api/transfers", json=body)).status_code == 400
    r = await admin.post(
        f"/admin/accounts/{c.checking}/limits",
        json={"overdraft_limit": "100", "overdraft_apr": "0.365"},
    )
    assert r.status_code == 200
    assert (await c.post("/api/transfers", json=body)).status_code == 200
    assert await c.balance(c.checking) == "-30.0000"
    assert (
        await c.post("/api/transfers", json={**body, "amount": "80"})
    ).status_code == 400  # past limit
    today = datetime.now(UTC).date()
    first_next = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    async with engine.begin() as conn:
        await jobs.accrue_interest(conn, first_next)
        await jobs.post_monthly_interest(conn, first_next)
    days = (first_next - today).days
    expected = lending.q(Decimal("-30") * 0 + Decimal("30") * Decimal("0.365") / 365 * days)
    bal = Decimal(await c.balance(c.checking))
    assert bal == Decimal("-30") - expected
