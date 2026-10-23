"""Periodic jobs. Every job takes `now`/dates explicitly and is idempotent, so a crashed or
repeated run never double-posts."""

import logging
import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services import accounts as accts
from app.services import business, ledger, lending, notes
from app.services.audit import audit
from app.services.ledger import LedgerError, Leg, post_journal

log = logging.getLogger("bank.jobs")
CATCHUP_DAYS = 35


def day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


# --- scheduled transfers -------------------------------------------------------------------


def next_run(prev: datetime, freq: str) -> datetime:
    if freq == "daily":
        return prev + timedelta(days=1)
    if freq == "weekly":
        return prev + timedelta(days=7)
    d = lending.add_months(prev.date(), 1)  # monthly
    return prev.replace(year=d.year, month=d.month, day=d.day)


async def run_scheduled(conn: AsyncConnection, now: datetime) -> dict:
    rows = (
        await conn.execute(
            text(
                "SELECT schedule_id, created_by, from_account, to_account, amount, memo, frequency, "
                "next_run_ts, failures FROM scheduled_transfers WHERE status='active' AND next_run_ts <= :n "
                "ORDER BY next_run_ts LIMIT 200 FOR UPDATE SKIP LOCKED"
            ),
            {"n": now},
        )
    ).all()
    ok = failed = 0
    for r in rows:
        sid, who, frm, to, amt, memo, freq, due, fails = r
        try:
            async with conn.begin_nested():
                if "pay" not in await accts.access(conn, who, frm):
                    raise LedgerError("creator no longer has access to the source account")
                org = await business.org_of_account(conn, frm)
                if org:
                    await business.require_alias(conn, org[0])
                await accts.transfer(
                    conn,
                    actor=who,
                    from_account=frm,
                    to_account=to,
                    amount=amt,
                    memo=memo,
                    idempotency_key=f"sched:{sid}:{due.isoformat()}",
                )
            ok += 1
            if freq == "once":
                await conn.execute(
                    text("UPDATE scheduled_transfers SET status='done' WHERE schedule_id=:s"),
                    {"s": sid},
                )
            else:
                nxt = due
                while nxt <= now:
                    nxt = next_run(nxt, freq)
                await conn.execute(
                    text(
                        "UPDATE scheduled_transfers SET next_run_ts=:n, failures=0, last_error=NULL "
                        "WHERE schedule_id=:s"
                    ),
                    {"n": nxt, "s": sid},
                )
        except Exception as e:
            failed += 1
            detail = getattr(e, "detail", None) or str(e)
            await conn.execute(
                text(
                    "UPDATE scheduled_transfers SET failures=failures+1, last_error=:e, "
                    "status=CASE WHEN failures+1 >= 3 THEN 'failed' ELSE status END, "
                    "next_run_ts = :n WHERE schedule_id=:s"
                ),
                {"e": str(detail)[:200], "n": now + timedelta(days=1), "s": sid},
            )
    return {"ok": ok, "failed": failed}


# --- interest ------------------------------------------------------------------------------


async def accrue_interest(conn: AsyncConnection, today: date) -> int:
    """Savings: daily accrual on the end-of-day balance. Overdraft: daily accrual on negatives."""
    n = 0
    accts_ = (
        await conn.execute(
            text(
                "SELECT account_id, interest_rate_apy, overdraft_apr FROM accounts WHERE status='active' "
                "AND owner_kind IN ('customer','org') AND (interest_rate_apy > 0 OR overdraft_apr > 0)"
            )
        )
    ).all()
    for aid, apy, od_apr in accts_:
        for back in range(1, CATCHUP_DAYS + 1):
            d = today - timedelta(days=back)
            bal = await accts.balance_at(conn, aid, day_start(d + timedelta(days=1)))
            if bal > 0 and apy > 0:
                r = await conn.execute(
                    text(
                        "INSERT INTO interest_accruals (account_id, accrual_date, amount) "
                        "VALUES (:a,:d,:m) ON CONFLICT DO NOTHING"
                    ),
                    {"a": aid, "d": d, "m": bal * apy / 365},
                )
                n += r.rowcount
            elif bal < 0 and od_apr > 0:
                r = await conn.execute(
                    text(
                        "INSERT INTO overdraft_accruals (account_id, accrual_date, amount) "
                        "VALUES (:a,:d,:m) ON CONFLICT DO NOTHING"
                    ),
                    {"a": aid, "d": d, "m": -bal * od_apr / 365},
                )
                n += r.rowcount
    return n


async def post_monthly_interest(conn: AsyncConnection, today: date) -> int:
    """Post accruals from fully elapsed months, one journal per account per month."""
    first = today.replace(day=1)
    n = 0
    sav = (
        await conn.execute(
            text(
                "SELECT account_id, date_trunc('month', accrual_date)::date, SUM(amount) "
                "FROM interest_accruals WHERE posted_journal IS NULL AND accrual_date < :f "
                "GROUP BY 1,2"
            ),
            {"f": first},
        )
    ).all()
    expense = await accts.system_account(conn, "interest_expense")
    for aid, month, total in sav:
        amt = lending.q(total)
        if amt <= 0:
            continue
        jid, _ = await post_journal(
            conn,
            kind="interest",
            idempotency_key=f"interest:{aid}:{month:%Y%m}",
            legs=[Leg(expense, -amt), Leg(aid, amt)],
            memo=f"interest {month:%B %Y}",
        )
        await conn.execute(
            text(
                "UPDATE interest_accruals SET posted_journal=:j WHERE account_id=:a AND "
                "date_trunc('month', accrual_date)::date = :m"
            ),
            {"j": jid, "a": aid, "m": month},
        )
        n += 1
    od = (
        await conn.execute(
            text(
                "SELECT account_id, date_trunc('month', accrual_date)::date, SUM(amount) "
                "FROM overdraft_accruals WHERE NOT posted AND accrual_date < :f GROUP BY 1,2"
            ),
            {"f": first},
        )
    ).all()
    income = await accts.system_account(conn, "loan_interest_income")
    for aid, month, total in od:
        amt = lending.q(total)
        if amt > 0:
            try:
                await post_journal(
                    conn,
                    kind="overdraft_interest",
                    idempotency_key=f"odint:{aid}:{month:%Y%m}",
                    legs=[Leg(aid, -amt), Leg(income, amt)],
                    memo=f"overdraft interest {month:%B %Y}",
                    allow_overdraw=True,
                )
            except LedgerError as e:
                log.warning("overdraft interest skipped for %s: %s", aid, e)
                continue
        await conn.execute(
            text(
                "UPDATE overdraft_accruals SET posted=TRUE WHERE account_id=:a AND "
                "date_trunc('month', accrual_date)::date = :m"
            ),
            {"a": aid, "m": month},
        )
        n += 1
    return n


# --- account fees --------------------------------------------------------------------------


async def charge_maintenance_fees(conn: AsyncConnection, today: date) -> int:
    """Last month's maintenance fee from each account whose product has one, unless the balance
    at month end met the waiver minimum. One journal per account per month; an account that
    cannot cover it is retried on later days of the month, never pushed negative."""
    first = today.replace(day=1)
    month = (first - timedelta(days=1)).replace(day=1)
    rows = (
        await conn.execute(
            text(
                "SELECT a.account_id, p.monthly_fee, p.monthly_fee_waive_min FROM accounts a "
                "JOIN account_products p ON p.kind = a.kind WHERE p.monthly_fee > 0 "
                "AND a.status='active' AND a.owner_kind IN ('customer','org') "
                "AND a.created_ts < :t AND NOT EXISTS (SELECT 1 FROM journals j "
                "  WHERE j.idempotency_key = 'mfee:' || a.account_id || ':' || :m)"
            ),
            {"t": day_start(first), "m": f"{month:%Y%m}"},
        )
    ).all()
    income = await accts.system_account(conn, "fee_income")
    n = 0
    for aid, fee, waive_min in rows:
        if (
            waive_min is not None
            and await accts.balance_at(conn, aid, day_start(first)) >= waive_min
        ):
            continue
        try:
            await post_journal(
                conn,
                kind="fee",
                idempotency_key=f"mfee:{aid}:{month:%Y%m}",
                legs=[Leg(aid, -fee), Leg(income, fee)],
                memo=f"maintenance fee {month:%B %Y}",
            )
        except LedgerError as e:
            log.warning("maintenance fee skipped for %s: %s", aid, e)
            continue
        n += 1
    return n


# --- statements ----------------------------------------------------------------------------


async def generate_statement(
    conn: AsyncConnection, account_id: UUID, start: date, end: date
) -> str:
    """Statement for [start, end). Returns the share token (existing one if already made)."""
    ex = (
        await conn.execute(
            text("SELECT token FROM statements WHERE account_id=:a AND period_start=:s"),
            {"a": account_id, "s": start},
        )
    ).scalar()
    if ex:
        return ex
    t0, t1 = day_start(start), day_start(end)
    opening = await accts.balance_at(conn, account_id, t0)
    closing = await accts.balance_at(conn, account_id, t1)
    lines = (
        await conn.execute(
            text(
                "SELECT j.created_ts, j.kind, j.memo, p.amount FROM postings p JOIN journals j USING "
                "(journal_id) WHERE p.account_id=:a AND j.created_ts >= :t0 AND j.created_ts < :t1 "
                "ORDER BY p.posting_id"
            ),
            {"a": account_id, "t0": t0, "t1": t1},
        )
    ).all()
    import json

    token = secrets.token_urlsafe(24)
    await conn.execute(
        text(
            "INSERT INTO statements (account_id, period_start, period_end, opening, closing, lines, token) "
            "VALUES (:a,:s,:e,:o,:c,CAST(:l AS jsonb),:t) ON CONFLICT DO NOTHING"
        ),
        {
            "a": account_id,
            "s": start,
            "e": end - timedelta(days=1),
            "o": opening,
            "c": closing,
            "l": json.dumps(
                [
                    {"ts": r[0].isoformat(), "kind": r[1], "memo": r[2], "amount": str(r[3])}
                    for r in lines
                ]
            ),
            "t": token,
        },
    )
    return token


async def generate_monthly_statements(conn: AsyncConnection, today: date) -> int:
    end = today.replace(day=1)
    start = (end - timedelta(days=1)).replace(day=1)
    ids = (
        await conn.execute(
            text(
                "SELECT DISTINCT p.account_id FROM postings p JOIN journals j USING (journal_id) "
                "JOIN accounts a USING (account_id) WHERE a.owner_kind IN ('customer','org') "
                "AND j.created_ts >= :t0 AND j.created_ts < :t1"
            ),
            {"t0": day_start(start), "t1": day_start(end)},
        )
    ).all()
    for (aid,) in ids:
        await generate_statement(conn, aid, start, end)
    return len(ids)


# --- reconciliation ------------------------------------------------------------------------


async def reconcile(conn: AsyncConnection) -> dict:
    drift = await ledger.reconcile(conn)
    total = (await conn.execute(text("SELECT COALESCE(SUM(amount),0) FROM postings"))).scalar_one()
    if drift or total != 0:
        log.error("LEDGER DRIFT accounts=%s total=%s", [str(d[0]) for d in drift[:10]], total)
        await audit(
            conn,
            actor_kind="system",
            actor_id=None,
            action="reconcile.drift",
            detail={"accounts": [str(d[0]) for d in drift[:50]], "total": str(total)},
        )
    return {"drifted": len(drift), "total": str(total)}


async def reconcile_notes(conn: AsyncConnection) -> dict:
    from app.services import rails

    if "dc_treasury" not in rails.enabled_rails():
        return {"skipped": "dc off"}
    return await notes.reconcile(conn, rails.get_rail("dc_treasury"))


async def prune_rail_events(conn: AsyncConnection, now: datetime) -> int:
    """rail_events is operational and high volume; audit_log (append-only) keeps the money trail."""
    return (
        await conn.execute(
            text("DELETE FROM rail_events WHERE ts < :cut"), {"cut": now - timedelta(days=90)}
        )
    ).rowcount


# --- daily runner --------------------------------------------------------------------------


async def run_daily(conn: AsyncConnection, now: datetime) -> dict:
    """Each daily job runs once per UTC date, tracked in job_runs."""
    out: dict = {}
    today = now.date()
    steps = [
        ("accrue_interest", lambda: accrue_interest(conn, today)),
        ("post_interest", lambda: post_monthly_interest(conn, today)),
        ("maintenance_fees", lambda: charge_maintenance_fees(conn, today)),
        ("loans", lambda: lending.run_due(conn, now)),
        ("statements", lambda: generate_monthly_statements(conn, today)),
        ("reconcile", lambda: reconcile(conn)),
        ("note_reconcile", lambda: reconcile_notes(conn)),
        ("prune_rail_events", lambda: prune_rail_events(conn, now)),
        ("exchange_reconcile", lambda: lending.reconcile_orphan_binds(conn, now)),
    ]
    for name, fn in steps:
        done = (
            await conn.execute(
                text("SELECT 1 FROM job_runs WHERE name=:n AND run_date=:d"),
                {"n": name, "d": today},
            )
        ).first()
        if done:
            continue
        try:
            async with conn.begin_nested():
                res = await fn()
                await conn.execute(
                    text(
                        "INSERT INTO job_runs (name, run_date) VALUES (:n,:d) ON CONFLICT DO NOTHING"
                    ),
                    {"n": name, "d": today},
                )
            out[name] = res
        except Exception:
            log.exception("daily job %s failed; will retry next tick", name)
            out[name] = "failed"
    return out


def money_str(x: Decimal) -> str:
    return str(x)
