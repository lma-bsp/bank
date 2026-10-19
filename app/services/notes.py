"""Balance notes on DC payouts (format and decoder: app/notecodec.py).

Every payout to a player's Minecraft account carries, as its memo, an encrypted snapshot of every
account that player can use (own and business) taken in the same transaction as the debit. DC's
payout history then holds an independent record of what the bank said each player held:

  * withdrawals: the note shows balances right after the withdrawal
  * weekly, on the schedule set on the Admin page: linked players with money get a 0.01 payout
    (they pay it) carrying a fresh note
  * a note too long for one memo is split; each extra part is its own 0.01 payout, also paid by
    the player, with its own journal so a failed part can be reversed alone
  * reconciliation reads the payout history back, decodes the notes and compares them with the
    ledger as of each note's time
"""

import json
import logging
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import notecodec
from app.config import settings
from app.services import accounts as accts
from app.services.audit import audit

log = logging.getLogger("bank.notes")
PART_AMOUNT = Decimal("0.01")
CURSOR = "dc_notes"


def enabled(rail) -> bool:
    return bool(settings.note_key) and getattr(rail, "uses_linked_minecraft", False)


def part_id(withdrawal_id: UUID, k: int) -> UUID:
    return uuid5(withdrawal_id, f"note-part-{k}")


async def parts_needed(conn: AsyncConnection, customer_id: UUID) -> int:
    return notecodec.part_count(
        len(await accts.list_accounts(conn, customer_id)), settings.dc_memo_max
    )


async def snapshot(
    conn: AsyncConnection, customer_id: UUID, mc_uuid: str
) -> tuple[datetime, list[str]]:
    """Encode the customer's balances as of this transaction. The time is the transaction's
    now(), the same created_ts its journals get, so reconciliation can compare exactly."""
    ts = (await conn.execute(text("SELECT now()"))).scalar_one()
    entries = [
        notecodec.Entry(
            number=a["number"],
            balance=Decimal(a["balance"]),
            org=a["owner_kind"] == "org",
            savings=a["kind"] == "savings",
        )
        for a in await accts.list_accounts(conn, customer_id)
    ]
    snap = notecodec.Snapshot(
        ts=ts, uuid=mc_uuid.replace("-", "").lower(), entries=entries, key_id=settings.note_key_id
    )
    return ts, notecodec.encode(settings.note_key, snap, settings.dc_memo_max)


# --- weekly statement payouts -------------------------------------------------------------


WEEKLY_JOB = "balance_notes_week"  # job_runs row per ISO week, dated that week's Monday


def due_at(now: datetime, sched: dict) -> datetime:
    """When this ISO week's note is due: its Monday 00:00 UTC + weekday days + hour hours."""
    monday = now.astimezone(UTC).date() - timedelta(days=now.astimezone(UTC).weekday())
    start = datetime(monday.year, monday.month, monday.day, tzinfo=UTC)
    return start + timedelta(days=sched["weekday"], hours=sched["hour"])


async def run_weekly(conn: AsyncConnection, now: datetime) -> dict | None:
    """Called every worker tick. Sends this week's notes once, as soon as the admin's scheduled
    time has passed (or later that week, if the worker was down then)."""
    from app.services import settings_admin

    sched = await settings_admin.note_schedule(conn)
    due = due_at(now, sched)
    if not sched["enabled"] or now < due:
        return None
    week = due.date() - timedelta(days=sched["weekday"])  # the Monday
    if (
        await conn.execute(
            text("SELECT 1 FROM job_runs WHERE name=:n AND run_date=:d"),
            {"n": WEEKLY_JOB, "d": week},
        )
    ).first():
        return None
    res = await weekly(conn, now.date())
    await conn.execute(
        text(
            "INSERT INTO job_runs (name, run_date, detail) VALUES (:n,:d,CAST(:x AS jsonb)) "
            "ON CONFLICT DO NOTHING"
        ),
        {"n": WEEKLY_JOB, "d": week, "x": json.dumps(res)},
    )
    log.info("weekly balance notes: %s", res)
    return res


async def weekly(conn: AsyncConnection, today: date) -> dict:
    """One 0.01 note payout per linked player per ISO week, from checking, for players whose own
    accounts hold more than 0. A second run in the same week is a replay (same withdrawal ids)."""
    from app.services import rails

    if not settings.note_key or "dc_treasury" not in rails.enabled_rails():
        return {"skipped": "notes off"}
    year, week, _ = today.isocalendar()
    rows = (
        await conn.execute(
            text(
                "SELECT l.customer_id, l.mc_uuid, "
                "  (SELECT a.account_id FROM accounts a WHERE a.owner_kind='customer' "
                "   AND a.owner_id = CAST(l.customer_id AS text) AND a.kind='checking' "
                "   AND a.status='active' ORDER BY a.created_ts LIMIT 1), "
                "  (SELECT COALESCE(SUM(b.balance),0) FROM accounts a "
                "   JOIN account_balances b USING (account_id) WHERE a.owner_kind='customer' "
                "   AND a.owner_id = CAST(l.customer_id AS text) AND a.status <> 'closed') "
                "FROM minecraft_links l JOIN customers c USING (customer_id) "
                "WHERE c.status = 'active' ORDER BY l.customer_id"
            )
        )
    ).all()
    out: Counter = Counter()
    for cid, mc_uuid, checking, total in rows:
        if checking is None or total <= 0:
            out["empty"] += 1
            continue
        wid = uuid5(NAMESPACE_URL, f"bank:balance-note:{cid}:{year}-W{week:02d}")
        try:
            async with conn.begin_nested():
                r = await rails.execute_withdrawal(
                    conn,
                    cid,
                    {
                        "account_id": str(checking),
                        "rail": "dc_treasury",
                        "destination": mc_uuid,
                        "amount": str(PART_AMOUNT),
                        "withdrawal_id": str(wid),
                        "purpose": "balance_note",
                    },
                )
            out["replayed" if r.get("replayed") else "sent"] += 1
        except HTTPException as e:
            out[f"skipped: {e.detail}"] += 1
    return dict(out)


# --- reconciliation -------------------------------------------------------------------------


async def reconcile(conn: AsyncConnection, rail) -> dict:
    """Decode the notes in DC's payout history and compare each balance with the ledger as of
    the note's time. A mismatch means the ledger and what we told DC disagree (a restore from an
    old backup, a hand edit, a bug), so it is audited and counted on Admin -> Health."""
    if not settings.note_key or not hasattr(rail, "payout_history"):
        return {"skipped": "notes off"}
    cur = (
        await conn.execute(text("SELECT cursor FROM rail_cursors WHERE rail=:r"), {"r": CURSOR})
    ).scalar()
    if cur is None:
        first = (
            await conn.execute(text("SELECT min(note_ts) FROM withdrawals WHERE memo IS NOT NULL"))
        ).scalar()
        if first is None:
            return {"checked": 0}
        since = first
    else:
        since = datetime.fromisoformat(cur)
    started = (await conn.execute(text("SELECT now()"))).scalar_one()
    items, complete = await rail.payout_history(since)
    memos = [(str(it.get("memo") or it.get("message") or ""), it) for it in items]
    checked = bad = 0
    for snap, parts in notecodec.scan(settings.note_key, memos):
        ref = str(parts[0].get("txnId"))
        if (
            await conn.execute(text("SELECT 1 FROM note_checks WHERE rail_ref=:r"), {"r": ref})
        ).first():
            continue
        # The note carries whole seconds; the bank's own payout record has the exact snapshot time
        # (its transaction's now()). A note DC has but the bank has no record of is itself a
        # finding, and it is compared at the note's second as best effort.
        memo0 = str(parts[0].get("memo") or parts[0].get("message") or "")
        exact = (
            await conn.execute(
                text("SELECT note_ts FROM withdrawals WHERE memo=:m AND note_ts IS NOT NULL"),
                {"m": memo0},
            )
        ).scalar()
        at = exact or snap.ts
        diffs = [] if exact else [{"problem": "no payout with this note in the bank's records"}]
        for e in snap.entries:
            aid = (
                await conn.execute(
                    text("SELECT account_id FROM accounts WHERE number=:n"), {"n": e.number}
                )
            ).scalar()
            ledger = await accts.balance_at(conn, aid, at, inclusive=True) if aid else None
            if ledger != e.balance:
                diffs.append(
                    {
                        "number": e.number,
                        "note": str(e.balance),
                        "ledger": None if ledger is None else str(ledger),
                    }
                )
        ok = not diffs
        await conn.execute(
            text(
                "INSERT INTO note_checks (rail_ref, note_ts, mc_uuid, ok, detail) "
                "VALUES (:r,:t,:u,:ok,CAST(:d AS jsonb)) ON CONFLICT DO NOTHING"
            ),
            {
                "r": ref,
                "t": at,
                "u": snap.uuid,
                "ok": ok,
                "d": json.dumps({"diffs": diffs, "parts": len(parts)}),
            },
        )
        checked += 1
        if not ok:
            bad += 1
            log.error("BALANCE NOTE MISMATCH txn=%s %s", ref, diffs)
            await audit(
                conn,
                actor_kind="system",
                actor_id=None,
                action="note.mismatch",
                target=ref,
                detail={"note_ts": at.isoformat(), "mc_uuid": snap.uuid, "diffs": diffs},
            )
    if complete:
        await conn.execute(
            text(
                "INSERT INTO rail_cursors (rail, cursor) VALUES (:r,:c) "
                "ON CONFLICT (rail) DO UPDATE SET cursor=EXCLUDED.cursor"
            ),
            {"r": CURSOR, "c": started.isoformat()},
        )
    return {"checked": checked, "mismatched": bad}


# --- the player's own view ------------------------------------------------------------------


async def decode_for(conn: AsyncConnection, customer_id: UUID, memos: list[str]) -> dict:
    """A player pastes the memo(s) of a payout they received. Only notes addressed to their own
    linked Minecraft account open; anything else reads as not found."""
    if not settings.note_key:
        raise HTTPException(404, "balance notes are not enabled")
    linked = (
        await conn.execute(
            text("SELECT mc_uuid FROM minecraft_links WHERE customer_id=:c"), {"c": customer_id}
        )
    ).scalar()
    try:
        snap = notecodec.decode(settings.note_key, [m.strip() for m in memos if m.strip()])
    except notecodec.NoteError as e:
        raise HTTPException(404, "not a note for your account") from e
    # v2 notes carry the first 8 hex characters of the UUID (v1 carried all of it)
    if linked is None or linked[: len(snap.uuid)] != snap.uuid:
        raise HTTPException(404, "not a note for your account")
    return snap.as_dict()
