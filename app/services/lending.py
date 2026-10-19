"""Term loans, scoring, autopay, late fees, payoff and write-off. All money moves via the ledger."""

import calendar
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services import accounts as accts
from app.services.audit import audit
from app.services.ledger import InsufficientFunds, LedgerError, Leg, post_journal

GRACE_DAYS = 3
Q4 = Decimal("0.0001")


def q(x) -> Decimal:
    return Decimal(x).quantize(Q4, rounding=ROUND_HALF_UP)


def add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def build_schedule(principal: Decimal, apr: Decimal, months: int, start: date) -> list[dict]:
    """Level-payment amortization; the last row absorbs rounding so principal sums exactly."""
    r = apr / 12
    pmt = q(principal / months) if r == 0 else q(principal * r / (1 - (1 + r) ** -months))
    bal, rows = principal, []
    for n in range(1, months + 1):
        interest = q(bal * r)
        prin = bal if n == months else q(pmt - interest)
        bal -= prin
        rows.append(
            {"n": n, "due_date": add_months(start, n), "principal": prin, "interest": interest}
        )
    return rows


async def credit_score(conn: AsyncConnection, customer_id: UUID) -> int:
    age_days = (
        await conn.execute(
            text(
                "SELECT COALESCE(EXTRACT(day FROM now() - created_ts), 0) FROM customers "
                "WHERE customer_id=:c"
            ),
            {"c": customer_id},
        )
    ).scalar_one()
    bal = (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(b.balance),0) FROM accounts a JOIN account_balances b USING "
                "(account_id) WHERE a.owner_kind='customer' AND a.owner_id=:o"
            ),
            {"o": str(customer_id)},
        )
    ).scalar_one()
    paid_loans = (
        await conn.execute(
            # Only loans carried for at least a month count: a loan taken and paid off the same
            # day is a free way to farm score, not a repayment history.
            text(
                "SELECT count(*) FROM loans WHERE customer_id=:c AND status='paid' "
                "AND disbursed_ts < now() - interval '30 days'"
            ),
            {"c": customer_id},
        )
    ).scalar_one()
    late = (
        await conn.execute(
            text(
                "SELECT count(*) FROM loan_schedule s JOIN loans l USING (loan_id) WHERE l.customer_id=:c "
                "AND (s.late_fee_charged OR (s.paid_ts IS NULL AND s.due_date < current_date))"
            ),
            {"c": customer_id},
        )
    ).scalar_one()
    bad = (
        await conn.execute(
            text(
                "SELECT count(*) FROM loans WHERE customer_id=:c AND status IN ('delinquent','written_off')"
            ),
            {"c": customer_id},
        )
    ).scalar_one()
    score = (
        600
        + min(40, int(age_days) // 7)
        + min(80, int(max(bal, 0) / 250))
        + min(60, paid_loans * 20)
        - min(200, late * 40)
        - min(300, bad * 100)
    )
    return max(300, min(850, score))


async def apply(
    conn,
    customer,
    *,
    product_id: UUID,
    amount: Decimal,
    term: int,
    deposit_account: UUID,
    repay_account: UUID,
) -> dict:
    prod = (
        await conn.execute(
            text(
                "SELECT apr, min_amount, max_amount, min_term, max_term, origination_fee_pct, "
                "late_fee, min_score, auto_approve_score, active FROM loan_products "
                "WHERE product_id=:p"
            ),
            {"p": product_id},
        )
    ).first()
    if prod is None or not prod[9]:
        raise HTTPException(404, "product not found")
    amount = q(amount)
    if not (prod[1] <= amount <= prod[2]) or not (prod[3] <= term <= prod[4]):
        raise HTTPException(400, "amount or term outside product range")
    await accts.require(conn, customer.customer_id, deposit_account, "pay")
    await accts.require(conn, customer.customer_id, repay_account, "pay")
    for a in (deposit_account, repay_account):
        if (
            await conn.execute(
                text("SELECT owner_kind FROM accounts WHERE account_id=:a"), {"a": a}
            )
        ).scalar_one() != "customer":
            raise HTTPException(400, "loans are for personal accounts")
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"loan:{customer.customer_id}"}
    )
    open_n = (
        await conn.execute(
            text(
                "SELECT count(*) FROM loans WHERE customer_id=:c AND status IN ('pending','active',"
                "'delinquent')"
            ),
            {"c": customer.customer_id},
        )
    ).scalar_one()
    if open_n >= 2:
        raise HTTPException(409, "too many open loans")
    score = await credit_score(conn, customer.customer_id)
    if score < prod[7]:
        raise HTTPException(403, f"credit score {score} is below the {prod[7]} required")
    loan_id = (
        await conn.execute(
            text(
                "INSERT INTO loans (customer_id, product_id, principal, apr, term_months, late_fee, "
                "deposit_account, repay_account, score) VALUES (:c,:p,:a,:apr,:t,:lf,:d,:r,:s) "
                "RETURNING loan_id"
            ),
            {
                "c": customer.customer_id,
                "p": product_id,
                "a": amount,
                "apr": prod[0],
                "t": term,
                "lf": prod[6],
                "d": deposit_account,
                "r": repay_account,
                "s": score,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="loan.applied",
        target=str(loan_id),
        detail={"score": score},
    )
    if score >= prod[8] and amount <= 2000 and open_n == 0:
        await disburse(conn, loan_id, decided_by=None, note="auto-approved")
        return {"loan_id": str(loan_id), "status": "active", "score": score}
    return {"loan_id": str(loan_id), "status": "pending", "score": score}


async def disburse(conn, loan_id: UUID, *, decided_by: UUID | None, note: str | None) -> None:
    ln = (
        await conn.execute(
            text(
                "SELECT l.customer_id, l.principal, l.apr, l.term_months, l.deposit_account, "
                "l.status, p.origination_fee_pct FROM loans l JOIN loan_products p USING "
                "(product_id) WHERE l.loan_id=:l FOR UPDATE OF l"
            ),
            {"l": loan_id},
        )
    ).first()
    if ln is None:
        raise HTTPException(404, "loan not found")
    if ln[5] != "pending":
        raise HTTPException(409, f"loan is {ln[5]}")
    loan_acct = (
        await conn.execute(
            text(
                "INSERT INTO accounts (owner_kind, owner_id, kind, allow_negative) "
                "VALUES ('loan', :o, 'loan_principal', TRUE) RETURNING account_id"
            ),
            {"o": str(loan_id)},
        )
    ).scalar_one()
    fee = q(ln[1] * ln[6])
    fee_acct = await accts.system_account(conn, "fee_income")
    legs = [Leg(loan_acct, -ln[1]), Leg(ln[4], ln[1] - fee)]
    if fee > 0:
        legs.append(Leg(fee_acct, fee))
    await post_journal(
        conn,
        kind="loan_disbursement",
        idempotency_key=f"loan:{loan_id}:disburse",
        legs=legs,
        memo="loan proceeds",
    )
    start = datetime.now(UTC).date()
    for row in build_schedule(ln[1], ln[2], ln[3], start):
        await conn.execute(
            text(
                "INSERT INTO loan_schedule (loan_id, n, due_date, principal, interest) "
                "VALUES (:l,:n,:d,:p,:i)"
            ),
            {
                "l": loan_id,
                "n": row["n"],
                "d": row["due_date"],
                "p": row["principal"],
                "i": row["interest"],
            },
        )
    await conn.execute(
        text(
            "UPDATE loans SET status='active', loan_account=:a, decided_by=:d, decision_note=:n, "
            "disbursed_ts=now() WHERE loan_id=:l"
        ),
        {"a": loan_acct, "d": decided_by, "n": note, "l": loan_id},
    )
    await audit(
        conn,
        actor_kind="customer" if decided_by else "system",
        actor_id=str(decided_by) if decided_by else None,
        action="loan.disbursed",
        target=str(loan_id),
    )


async def reject(conn, loan_id: UUID, decided_by: UUID, note: str | None) -> None:
    r = await conn.execute(
        text(
            "UPDATE loans SET status='rejected', decided_by=:d, decision_note=:n "
            "WHERE loan_id=:l AND status='pending'"
        ),
        {"d": decided_by, "n": note, "l": loan_id},
    )
    if r.rowcount == 0:
        raise HTTPException(409, "loan is not pending")


async def _pay_installment(conn, loan, row, now: datetime) -> bool:
    """Try to collect one installment. Returns True if paid."""
    loan_id, repay, loan_acct = loan["loan_id"], loan["repay_account"], loan["loan_account"]
    total = row["principal"] + row["interest"]
    interest_acct = await accts.system_account(conn, "loan_interest_income")
    legs = [Leg(repay, -total), Leg(loan_acct, row["principal"])]
    if row["interest"] > 0:
        legs.append(Leg(interest_acct, row["interest"]))
    try:
        await post_journal(
            conn,
            kind="loan_payment",
            idempotency_key=f"loan:{loan_id}:pay:{row['n']}",
            legs=legs,
            memo=f"loan installment {row['n']}",
        )
    except InsufficientFunds:
        return False
    await conn.execute(
        text("UPDATE loan_schedule SET paid_ts=:t WHERE loan_id=:l AND n=:n"),
        {"t": now, "l": loan_id, "n": row["n"]},
    )
    return True


async def _refresh_status(conn, loan_id: UUID, today: date) -> None:
    left = (
        await conn.execute(
            text("SELECT count(*) FROM loan_schedule WHERE loan_id=:l AND paid_ts IS NULL"),
            {"l": loan_id},
        )
    ).scalar_one()
    overdue = (
        await conn.execute(
            text(
                "SELECT count(*) FROM loan_schedule WHERE loan_id=:l AND "
                "paid_ts IS NULL AND due_date < :d"
            ),
            {"l": loan_id, "d": today},
        )
    ).scalar_one()
    status = "paid" if left == 0 else ("delinquent" if overdue else "active")
    await conn.execute(
        text("UPDATE loans SET status=:s WHERE loan_id=:l AND status IN ('active','delinquent')"),
        {"s": status, "l": loan_id},
    )


async def run_due(conn: AsyncConnection, now: datetime) -> dict:
    """Autopay due installments, charge late fees after the grace period, refresh statuses."""
    today = now.date()
    loans = (
        (
            await conn.execute(
                text(
                    "SELECT loan_id, repay_account, loan_account, late_fee FROM loans "
                    "WHERE status IN ('active','delinquent') FOR UPDATE SKIP LOCKED"
                )
            )
        )
        .mappings()
        .all()
    )
    paid = fees = 0
    fee_acct = await accts.system_account(conn, "fee_income")
    for ln in loans:
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT n, due_date, principal, interest, late_fee_charged FROM loan_schedule "
                        "WHERE loan_id=:l AND paid_ts IS NULL AND due_date <= :d ORDER BY n"
                    ),
                    {"l": ln["loan_id"], "d": today},
                )
            )
            .mappings()
            .all()
        )
        for row in rows:
            if await _pay_installment(conn, ln, row, now):
                paid += 1
            elif (
                (today - row["due_date"]).days > GRACE_DAYS
                and not row["late_fee_charged"]
                and ln["late_fee"] > 0
            ):
                try:
                    await post_journal(
                        conn,
                        kind="late_fee",
                        idempotency_key=f"loan:{ln['loan_id']}:late:{row['n']}",
                        legs=[
                            Leg(ln["repay_account"], -ln["late_fee"]),
                            Leg(fee_acct, ln["late_fee"]),
                        ],
                        memo=f"late fee for installment {row['n']}",
                        allow_overdraw=True,
                    )
                    await conn.execute(
                        text(
                            "UPDATE loan_schedule SET late_fee_charged=TRUE WHERE loan_id=:l AND n=:n"
                        ),
                        {"l": ln["loan_id"], "n": row["n"]},
                    )
                    fees += 1
                except LedgerError:
                    pass
        await _refresh_status(conn, ln["loan_id"], today)
    return {"paid": paid, "late_fees": fees}


async def payoff_quote(conn, loan_id: UUID) -> dict:
    rows = (
        await conn.execute(
            text(
                "SELECT principal, interest FROM loan_schedule WHERE loan_id=:l AND paid_ts IS NULL "
                "ORDER BY n"
            ),
            {"l": loan_id},
        )
    ).all()
    if not rows:
        raise HTTPException(409, "nothing owed")
    principal = sum((r[0] for r in rows), Decimal(0))
    return {"principal": principal, "interest": rows[0][1], "total": principal + rows[0][1]}


async def payoff(conn, customer, loan_id: UUID) -> dict:
    ln = (
        await conn.execute(
            text(
                "SELECT customer_id, repay_account, loan_account, status FROM loans WHERE loan_id=:l "
                "FOR UPDATE"
            ),
            {"l": loan_id},
        )
    ).first()
    if ln is None or ln[0] != customer.customer_id:
        raise HTTPException(404, "loan not found")
    if ln[3] not in ("active", "delinquent"):
        raise HTTPException(409, f"loan is {ln[3]}")
    quote = await payoff_quote(conn, loan_id)
    interest_acct = await accts.system_account(conn, "loan_interest_income")
    legs = [Leg(ln[1], -quote["total"]), Leg(ln[2], quote["principal"])]
    if quote["interest"] > 0:
        legs.append(Leg(interest_acct, quote["interest"]))
    try:
        await post_journal(
            conn,
            kind="loan_payoff",
            idempotency_key=f"loan:{loan_id}:payoff",
            legs=legs,
            memo="loan payoff",
        )
    except InsufficientFunds as e:
        raise HTTPException(400, "insufficient funds for payoff") from e
    await conn.execute(
        text("UPDATE loan_schedule SET paid_ts=now() WHERE loan_id=:l AND paid_ts IS NULL"),
        {"l": loan_id},
    )
    await conn.execute(text("UPDATE loans SET status='paid' WHERE loan_id=:l"), {"l": loan_id})
    return {"status": "paid", "paid": str(quote["total"])}


async def write_off(conn, loan_id: UUID, admin_id: UUID) -> dict:
    ln = (
        await conn.execute(
            text("SELECT loan_account, status FROM loans WHERE loan_id=:l FOR UPDATE"),
            {"l": loan_id},
        )
    ).first()
    if ln is None:
        raise HTTPException(404, "loan not found")
    if ln[1] != "delinquent":
        raise HTTPException(409, "only delinquent loans can be written off")
    outstanding = (
        await conn.execute(
            text("SELECT -balance FROM account_balances WHERE account_id=:a"), {"a": ln[0]}
        )
    ).scalar_one()
    if outstanding > 0:
        wo = await accts.system_account(conn, "writeoff")
        await post_journal(
            conn,
            kind="writeoff",
            idempotency_key=f"loan:{loan_id}:writeoff",
            legs=[Leg(ln[0], outstanding), Leg(wo, -outstanding)],
            memo="loan written off",
        )
    await conn.execute(
        text("UPDATE loans SET status='written_off' WHERE loan_id=:l"), {"l": loan_id}
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin_id),
        action="loan.written_off",
        target=str(loan_id),
        detail={"outstanding": str(outstanding)},
    )
    return {"status": "written_off", "outstanding": str(outstanding)}
