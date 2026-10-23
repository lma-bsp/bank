"""Term loans, scoring, autopay, late fees, payoff and write-off. All money moves via the ledger.

Secured (TSE) loans (collateral_kind 'tse'): the customer's Exchange holdings back the loan by
disclosure only. Applying needs a consent affirmed on the Exchange and a fresh valuation;
paying out binds the obligation on the Exchange first; the Exchange's margin engine remits
liquidation proceeds to /rail/v1/loan-repayments (apply_external_repayment); sync_obligations
keeps the Exchange's copy of what is owed current. See exchange_link.py for the consents."""

import calendar
import json
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services import accounts as accts
from app.services.audit import audit
from app.services.ledger import InsufficientFunds, LedgerError, Leg, post_journal

log = logging.getLogger("bank.lending")

GRACE_DAYS = 3
Q4 = Decimal("0.0001")
Q6 = Decimal("0.000001")
OBLIGATION_RESYNC = timedelta(hours=1)
ORPHAN_BIND_AFTER = timedelta(minutes=10)


def q(x) -> Decimal:
    return Decimal(x).quantize(Q4, rounding=ROUND_HALF_UP)


def margin_json(resp) -> str | None:
    """The margin state out of the Exchange's bind / PUT obligations answer, which nests it under
    `margin` ({margin_ratio, margin_call, ...}); what the loan pages read. None when absent."""
    m = (resp or {}).get("margin") if isinstance(resp, dict) else None
    return json.dumps(m, default=str) if m is not None else None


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
    consent_id: UUID | None = None,
) -> dict:
    prod = (
        await conn.execute(
            text(
                "SELECT apr, min_amount, max_amount, min_term, max_term, origination_fee_pct, "
                "late_fee, min_score, auto_approve_score, active, collateral_kind, max_ltv "
                "FROM loan_products WHERE product_id=:p"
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
    tse = prod[10] == "tse"
    sec = (
        await _tse_underwrite(conn, customer, consent_id, amount, prod[0], prod[11]) if tse else {}
    )
    loan_id = (
        await conn.execute(
            text(
                "INSERT INTO loans (customer_id, product_id, principal, apr, term_months, late_fee, "
                "deposit_account, repay_account, score, collateral_kind, consent_id, "
                "ltv_at_origination, collateral_value_at_origination, valuation_snapshot) "
                "VALUES (:c,:p,:a,:apr,:t,:lf,:d,:r,:s,:ck,:ci,:ltv,:cv,CAST(:vs AS jsonb)) "
                "RETURNING loan_id"
            ),
            {
                "ck": prod[10],
                "ci": consent_id if tse else None,
                "ltv": sec.get("ltv"),
                "cv": sec.get("eligible"),
                "vs": json.dumps(sec["snapshot"], default=str) if tse else None,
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
        detail={"score": score, **({"ltv": str(sec["ltv"])} if tse else {})},
    )
    # A secured loan is never paid out automatically: disburse() binds it on the Exchange.
    if not tse and score >= prod[8] and amount <= 2000 and open_n == 0:
        await disburse(conn, loan_id, decided_by=None, note="auto-approved")
        return {"loan_id": str(loan_id), "status": "active", "score": score}
    return {
        "loan_id": str(loan_id),
        "status": "pending",
        "score": score,
        **({"ltv": str(sec["ltv"]), "eligible_collateral": str(sec["eligible"])} if tse else {}),
    }


async def _tse_underwrite(
    conn, customer, consent_id: UUID | None, amount: Decimal, apr: Decimal, max_ltv
) -> dict:
    """An affirmed consent (checked live), a fresh valuation (a stale mark refuses), LTV at or
    under max_ltv, not opening inside the maintenance margin, and within the consent's cap."""
    from app.config import settings
    from app.services import exchange_link as xl

    await xl.flags(conn, "secured_loans")
    if consent_id is None:
        raise HTTPException(400, "a TSE-secured loan needs an affirmed collateral consent")
    await xl.require_link(conn, customer)
    consent = await xl.require_affirmed(conn, customer, consent_id)
    if (
        await conn.execute(
            text(
                "SELECT 1 FROM loans WHERE consent_id=:c AND status IN "
                "('pending','active','delinquent')"
            ),
            {"c": consent_id},
        )
    ).first():
        raise HTTPException(409, "this consent already backs a loan application")
    if max_ltv is None or max_ltv <= 0:
        raise HTTPException(409, "this product has no loan-to-value limit set yet")
    v = await xl.valuation(conn, consent_id)
    eligible = v["eligible_collateral"]
    if eligible <= 0:
        raise HTTPException(409, "you hold no eligible collateral on the Exchange")
    ltv = (amount / eligible).quantize(Q6, rounding=ROUND_HALF_UP)
    if ltv > max_ltv:
        raise HTTPException(
            400,
            f"loan-to-value {ltv:.2%} is above the {Decimal(max_ltv):.2%} allowed "
            f"(eligible collateral {q(eligible)})",
        )
    outstanding = amount + q(amount * apr / 12)
    mm = Decimal(settings.exchange_maintenance_margin)
    if (xl.existing_debt(v) + outstanding) / eligible >= 1 - mm:
        raise HTTPException(409, "this loan would open inside the Exchange's maintenance margin")
    if outstanding > Decimal(consent["max_obligation"]):
        raise HTTPException(
            400,
            f"the first payment would make {q(outstanding)} owed, above the "
            f"{q(Decimal(consent['max_obligation']))} your consent allows",
        )
    return {"ltv": ltv, "eligible": q(eligible), "snapshot": v}


async def _tse_bind(conn, loan_id: UUID, principal: Decimal, schedule: list[dict]) -> None:
    """Re-value and bind the obligation on the Exchange, before any money moves. A refused or
    unanswered bind fails the payout. The attempt is recorded first on its own connection, so a
    bind the Exchange did make for a payout that then rolled back is closed by the daily
    reconcile (reconcile_orphan_binds)."""
    from app import db
    from app.services import exchange_client as xc
    from app.services import exchange_link as xl

    ln = (
        await conn.execute(
            text(
                "SELECT l.consent_id, p.max_ltv, c.status, k.status FROM loans l "
                "JOIN loan_products p USING (product_id) "
                "JOIN exchange_collateral_consents c ON c.consent_id = l.consent_id "
                "JOIN exchange_links k ON k.link_id = c.link_id "
                "WHERE l.loan_id=:l FOR UPDATE OF c"
            ),
            {"l": loan_id},
        )
    ).first()
    if ln is None:
        raise HTTPException(409, "this secured loan has no collateral consent")
    consent_id, max_ltv, c_status, link_status = ln
    if c_status != "exchange_affirmed":
        raise HTTPException(409, f"the collateral consent is {c_status}")
    if link_status != "active":
        raise HTTPException(409, f"the customer's Exchange link is {link_status}")
    v = await xl.valuation(conn, consent_id)
    if v["eligible_collateral"] <= 0:
        raise HTTPException(409, "the customer holds no eligible collateral now")
    ltv = (principal / v["eligible_collateral"]).quantize(Q6, rounding=ROUND_HALF_UP)
    if max_ltv is None or ltv > max_ltv:
        raise HTTPException(409, f"loan-to-value is now {ltv:.2%}, above the limit")
    # What the Exchange is told is owed: rounded up to the cent, never understated.
    outstanding = Decimal(xc.amount(principal + schedule[0]["interest"], debt=True))
    async with db.engine.begin() as c2:
        await c2.execute(
            text(
                "INSERT INTO exchange_outbox (kind, idem_key, payload, status) VALUES "
                "('bind_attempt', :k, CAST(:p AS jsonb), 'parked') ON CONFLICT (idem_key) DO "
                "UPDATE SET status='parked', created_ts=now(), payload=EXCLUDED.payload"
            ),
            {
                "k": f"bind:{loan_id}",
                "p": json.dumps(
                    {
                        "method": "POST",
                        "path": f"/obligations/{loan_id}/close",
                        "body": {"reason": "rolled_back"},
                        "ref": str(loan_id),
                    }
                ),
            },
        )
    try:
        resp = await xc.request(
            "POST",
            f"/consents/{consent_id}/bind",
            body={
                "loan_id": str(loan_id),
                "principal": xc.amount(principal, debt=True),
                "outstanding": xc.amount(outstanding, debt=True),
                "ltv": str(ltv),
                "max_ltv": str(max_ltv),
            },
        )
    except xc.ExchangeError as e:
        if e.definitive:
            raise HTTPException(409, f"the Exchange refused the collateral: {e.detail}") from e
        raise HTTPException(
            502, "the Exchange did not confirm the collateral; nothing was paid out"
        ) from e
    await conn.execute(
        text(
            "UPDATE exchange_collateral_consents SET status='bound', bound_ts=now(), loan_id=:l "
            "WHERE consent_id=:c"
        ),
        {"l": loan_id, "c": consent_id},
    )
    await conn.execute(
        text(
            "UPDATE loans SET obligation_synced_amount=:o, obligation_synced_ts=now(), "
            "margin_state=CAST(:m AS jsonb) WHERE loan_id=:l"
        ),
        {"o": outstanding, "m": margin_json(resp), "l": loan_id},
    )
    # Paid out with it: nothing to reconcile.
    await conn.execute(
        text("UPDATE exchange_outbox SET status='done', done_ts=now() WHERE idem_key=:k"),
        {"k": f"bind:{loan_id}"},
    )


async def disburse(conn, loan_id: UUID, *, decided_by: UUID | None, note: str | None) -> None:
    ln = (
        await conn.execute(
            text(
                "SELECT l.customer_id, l.principal, l.apr, l.term_months, l.deposit_account, "
                "l.status, p.origination_fee_pct, l.collateral_kind FROM loans l "
                "JOIN loan_products p USING (product_id) WHERE l.loan_id=:l FOR UPDATE OF l"
            ),
            {"l": loan_id},
        )
    ).first()
    if ln is None:
        raise HTTPException(404, "loan not found")
    if ln[5] != "pending":
        raise HTTPException(409, f"loan is {ln[5]}")
    start = datetime.now(UTC).date()
    schedule = build_schedule(ln[1], ln[2], ln[3], start)
    if ln[7] == "tse":
        await _tse_bind(conn, loan_id, ln[1], schedule)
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
    for row in schedule:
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
    changed = (
        await conn.execute(
            text(
                "UPDATE loans SET status=:s WHERE loan_id=:l AND status IN ('active','delinquent') "
                "RETURNING 1"
            ),
            {"s": status, "l": loan_id},
        )
    ).first()
    if changed and status == "paid":
        await _tse_closed(conn, loan_id, "paid")


async def _tse_closed(conn, loan_id: UUID, reason: str) -> None:
    """A secured loan was repaid or written off: the Exchange closes the obligation (outbox,
    delivered by the worker) and the consent is released."""
    from app.services import exchange_link as xl

    row = (
        await conn.execute(
            text("SELECT collateral_kind, consent_id FROM loans WHERE loan_id=:l"), {"l": loan_id}
        )
    ).first()
    if row is None or row[0] != "tse" or row[1] is None:
        return
    await xl.enqueue(
        conn,
        "close",
        f"close:{loan_id}",
        "POST",
        f"/obligations/{loan_id}/close",
        {"reason": reason},
        ref=str(loan_id),
    )
    await conn.execute(
        text(
            "UPDATE exchange_collateral_consents SET status='released', released_ts=now() "
            "WHERE consent_id=:c AND status='bound'"
        ),
        {"c": row[1]},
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
    await _tse_closed(conn, loan_id, "paid")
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
    await _tse_closed(conn, loan_id, "written_off")
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin_id),
        action="loan.written_off",
        target=str(loan_id),
        detail={"outstanding": str(outstanding)},
    )
    return {"status": "written_off", "outstanding": str(outstanding)}


# --- secured (TSE) loans: remittances and the Exchange's copy of the obligation ---------------


async def apply_external_repayment(
    conn, *, client_id: str, settlement_account: UUID, body: dict
) -> dict:
    """Liquidation proceeds remitted by the Exchange. One journal: settlement account -> loan
    principal and loan_interest_income, any excess back to the repay account. Applied like a
    payoff, in schedule order: the current installment's interest, then principal installment by
    installment. A covered installment is settled (its later interest is not charged, as with a
    payoff); a partly covered one keeps the rest due. The caller handles idempotency."""
    loan_id = UUID(str(body["loan_id"]))
    ln = (
        (
            await conn.execute(
                text(
                    "SELECT status, consent_id, collateral_kind, repay_account, loan_account "
                    "FROM loans WHERE loan_id=:l FOR UPDATE"
                ),
                {"l": loan_id},
            )
        )
        .mappings()
        .first()
    )
    if ln is None or ln["collateral_kind"] != "tse":
        raise HTTPException(404, "loan not found")
    if str(ln["consent_id"]) != str(body["consent_id"]):
        raise HTTPException(409, "consent does not match this loan")
    if ln["status"] not in ("active", "delinquent", "paid"):
        raise HTTPException(409, f"loan is {ln['status']}")
    amount = accts.money(body["amount"])
    rows = (
        (
            await conn.execute(
                text(
                    "SELECT n, principal, interest FROM loan_schedule WHERE loan_id=:l "
                    "AND paid_ts IS NULL ORDER BY n FOR UPDATE"
                ),
                {"l": loan_id},
            )
        )
        .mappings()
        .all()
    )
    left, interest_paid, principal_paid = amount, Decimal(0), Decimal(0)
    settle, reduce = [], []  # installments paid in full / (n, new principal, new interest)
    for i, row in enumerate(rows):
        interest = row["interest"] if i == 0 else Decimal(0)
        ip = min(left, interest)
        left -= ip
        interest_paid += ip
        pp = min(left, row["principal"])
        left -= pp
        principal_paid += pp
        if pp == row["principal"] and ip == interest:
            settle.append(row["n"])
        else:
            if ip or pp:
                reduce.append((row["n"], row["principal"] - pp, row["interest"] - ip))
            break
    excess = left
    legs = [Leg(settlement_account, -amount)]
    if principal_paid > 0:
        legs.append(Leg(ln["loan_account"], principal_paid))
    if interest_paid > 0:
        legs.append(Leg(await accts.system_account(conn, "loan_interest_income"), interest_paid))
    if excess > 0:
        legs.append(Leg(ln["repay_account"], excess))
    try:
        jid, _ = await post_journal(
            conn,
            kind="loan_repayment_external",
            idempotency_key=f"rail:{client_id}:{body['idempotency_key']}",
            legs=legs,
            memo=f"TSE liquidation proceeds (payment {body['payment_seq']})",
        )
    except InsufficientFunds as e:
        raise HTTPException(400, "insufficient funds in the settlement account") from e
    except LedgerError as e:
        raise HTTPException(409, str(e)) from e
    now = datetime.now(UTC)
    if settle:
        await conn.execute(
            text("UPDATE loan_schedule SET paid_ts=:t WHERE loan_id=:l AND n = ANY(:ns)"),
            {"t": now, "l": loan_id, "ns": settle},
        )
    for n, prin, intr in reduce:
        await conn.execute(
            text("UPDATE loan_schedule SET principal=:p, interest=:i WHERE loan_id=:l AND n=:n"),
            {"p": prin, "i": intr, "l": loan_id, "n": n},
        )
    await conn.execute(
        text(
            "UPDATE loans SET exchange_applied_payment_seq = GREATEST(exchange_applied_payment_seq, "
            ":s) WHERE loan_id=:l"
        ),
        {"s": int(body["payment_seq"]), "l": loan_id},
    )
    await _refresh_status(conn, loan_id, now.date())
    status = (
        await conn.execute(text("SELECT status FROM loans WHERE loan_id=:l"), {"l": loan_id})
    ).scalar_one()
    await audit(
        conn,
        actor_kind="rail_client",
        actor_id=client_id,
        action="loan.external_repayment",
        target=str(loan_id),
        detail={
            "amount": str(amount),
            "principal": str(principal_paid),
            "interest": str(interest_paid),
            "refunded": str(excess),
            "payment_seq": body["payment_seq"],
            "liquidation_event_id": body.get("liquidation_event_id"),
        },
    )
    return {
        "status": "posted",
        "journal_id": str(jid),
        "applied_principal": str(principal_paid),
        "applied_interest": str(interest_paid),
        "refunded": str(excess),
        "loan_status": status,
    }


async def sync_obligations(now: datetime | None = None, limit: int = 50) -> int:
    """Push what each open secured loan owes (payoff_quote total) to the Exchange whenever it
    changed, and at least hourly. as_of_seq goes up by one per push and is spent before the call,
    so an unanswered push is never repeated with the same seq. Returns how many were pushed."""
    from app import db
    from app.services import exchange_client as xc

    if not xc.configured():
        return 0
    now = now or datetime.now(UTC)
    async with db.engine.begin() as conn:
        ids = (
            (
                await conn.execute(
                    text(
                        "SELECT l.loan_id FROM loans l JOIN exchange_collateral_consents c "
                        "ON c.consent_id = l.consent_id WHERE l.collateral_kind='tse' "
                        "AND l.status IN ('active','delinquent') AND c.status='bound' "
                        "ORDER BY l.obligation_synced_ts NULLS FIRST LIMIT :n"
                    ),
                    {"n": limit},
                )
            )
            .scalars()
            .all()
        )
    pushed = 0
    for loan_id in ids:
        async with db.engine.begin() as conn:
            ln = (
                (
                    await conn.execute(
                        text(
                            "SELECT obligation_seq, obligation_synced_amount, obligation_synced_ts, "
                            "exchange_applied_payment_seq FROM loans WHERE loan_id=:l "
                            "AND status IN ('active','delinquent') FOR UPDATE SKIP LOCKED"
                        ),
                        {"l": loan_id},
                    )
                )
                .mappings()
                .first()
            )
            if ln is None:
                continue
            try:
                # Rounded up to the cent, as it is sent: the Exchange never understates it.
                total = Decimal(xc.amount((await payoff_quote(conn, loan_id))["total"], debt=True))
            except HTTPException:
                continue
            fresh = (
                ln["obligation_synced_ts"] is not None
                and ln["obligation_synced_ts"] > now - OBLIGATION_RESYNC
            )
            if ln["obligation_synced_amount"] == total and fresh:
                continue
            seq = ln["obligation_seq"] + 1
            await conn.execute(
                text("UPDATE loans SET obligation_seq=:s WHERE loan_id=:l"),
                {"s": seq, "l": loan_id},
            )
            applied = ln["exchange_applied_payment_seq"]
        try:
            resp = await xc.request(
                "PUT",
                f"/obligations/{loan_id}",
                body={
                    "outstanding": xc.amount(total, debt=True),
                    "as_of_seq": seq,
                    "applied_payment_seq": applied,
                },
            )
        except xc.ExchangeError as e:
            log.warning("obligation %s seq %s not synced: %s", loan_id, seq, e)
            continue
        async with db.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE loans SET obligation_synced_amount=:o, obligation_synced_ts=:t, "
                    "margin_state=COALESCE(CAST(:m AS jsonb), margin_state) WHERE loan_id=:l "
                    "AND obligation_seq=:s"
                ),
                {"o": total, "t": now, "m": margin_json(resp), "l": loan_id, "s": seq},
            )
        pushed += 1
    return pushed


async def reconcile_orphan_binds(conn: AsyncConnection, now: datetime) -> dict:
    """Daily. A bind recorded before a payout that then never happened (refused, crashed, rolled
    back) may have left an obligation on the Exchange: ask it to close(rolled_back). Also expires
    consents nobody used within 30 days."""
    from app.services import exchange_link as xl

    rows = (
        await conn.execute(
            text(
                "SELECT o.outbox_id, o.payload, l.status FROM exchange_outbox o "
                "LEFT JOIN loans l ON l.loan_id = CAST(o.payload->>'ref' AS uuid) "
                "WHERE o.kind='bind_attempt' AND o.status='parked' AND o.created_ts < :cut "
                "FOR UPDATE OF o"
            ),
            {"cut": now - ORPHAN_BIND_AFTER},
        )
    ).all()
    closed = 0
    for oid, p, status in rows:
        if status not in ("active", "delinquent", "paid", "written_off"):
            await xl.enqueue(
                conn,
                "close",
                f"close:{p['ref']}:rolled_back:{oid}",
                p["method"],
                p["path"],
                p["body"],
                ref=p["ref"],
            )
            closed += 1
        await conn.execute(
            text("UPDATE exchange_outbox SET status='done', done_ts=now() WHERE outbox_id=:i"),
            {"i": oid},
        )
    return {"rolled_back": closed, "expired_consents": await xl.expire_consents(conn)}
