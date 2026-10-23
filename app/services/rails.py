"""Money in/out of the bank. A Rail is an external system (an in-game treasury, a partner).

Rules copied from the Exchange's treasury adapters because they earned their keep there:
 - every call carries an idempotency key
 - a definitive failure may be reversed, an ambiguous one (timeout, 5xx) never is: it is parked
   as 'held' for a human, since the money may already have left
"""

import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import db
from app.config import settings
from app.services import accounts as accts
from app.services import webhooks
from app.services.audit import _throttled, audit
from app.services.ledger import Leg, post_journal, reverse_journal

log = logging.getLogger("bank.rails")


@dataclass
class RailTx:
    external_id: str
    amount: Decimal
    reference: str | None
    payer: str | None = None  # who sent it, if the rail knows (a Minecraft UUID for DC)
    memo: str | None = None
    raw: dict | None = None
    kind: str = "deposit"  # or "exchange": the Exchange's own movement (record_exchange_move)


@dataclass
class WithdrawResult:
    ok: bool
    safe_to_reverse: bool = False
    rail_ref: str | None = None
    error: str | None = None
    retry_later: bool = False  # nothing was sent (e.g. our own rate limit): leave it queued


class Rail(Protocol):
    key: str

    async def list_transactions(self, cursor: str | None) -> tuple[list[RailTx], str | None]: ...

    async def withdraw(
        self, destination: str, amount: Decimal, idempotency_key: str, note: str
    ) -> WithdrawResult: ...

    async def health(self) -> bool: ...

    # Optional hook: `async def route(self, conn, tx) -> str | None` returns where an inbound
    # transaction should be credited (account id, number or @handle). Rails without it use
    # tx.reference. Optional attribute `uses_linked_minecraft = True` makes withdrawals go only
    # to the customer's verified Minecraft account.


class MockRail:
    """Dev/test rail: deposits are injected by admins, withdrawals always succeed."""

    key = "mock"

    async def list_transactions(self, cursor):
        return [], cursor

    async def withdraw(self, destination, amount, idempotency_key, note):
        return WithdrawResult(ok=True, rail_ref=f"mock-{idempotency_key}")

    async def health(self):
        return True


_REGISTRY: dict[str, Rail] = {}


def register(rail: Rail) -> None:
    _REGISTRY[rail.key] = rail


def get_rail(key: str) -> Rail:
    if key not in _REGISTRY:
        raise HTTPException(400, f"unknown rail {key}")
    return _REGISTRY[key]


def enabled_rails() -> list[str]:
    return sorted(_REGISTRY)


if settings.environment in ("dev", "test") or settings.dev_login:
    register(MockRail())


# --- deposits ------------------------------------------------------------------------------


async def credit_deposit(
    conn: AsyncConnection,
    *,
    rail: str,
    external_id: str,
    amount: Decimal,
    reference: str | None,
    payer: str | None = None,
    raw: dict | None = None,
) -> str:
    """Credit an inbound rail transaction exactly once. Returns credited | unmatched | duplicate."""
    amount = accts.money(amount)
    inserted = (
        await conn.execute(
            text(
                "INSERT INTO rail_transactions (rail, external_id, direction, amount, reference, status, "
                "payer, raw) VALUES (:r,:e,'in',:a,:ref,'unmatched',:p,CAST(:raw AS jsonb)) "
                "ON CONFLICT DO NOTHING RETURNING 1"
            ),
            {
                "r": rail,
                "e": external_id,
                "a": amount,
                "ref": reference,
                "p": payer,
                "raw": json.dumps(raw) if raw is not None else None,
            },
        )
    ).first()
    if not inserted:
        return "duplicate"
    try:
        dest = await accts.resolve_destination(conn, reference or "", allow_hidden=True)
    except HTTPException:
        return "unmatched"
    return await _post_deposit(conn, rail, external_id, amount, dest)


async def _post_deposit(conn, rail: str, external_id: str, amount: Decimal, dest: UUID) -> str:
    src = await accts.system_account(conn, "clearing_inbound")
    jid, _ = await post_journal(
        conn,
        kind="deposit",
        idempotency_key=f"rail:{rail}:{external_id}",
        legs=[Leg(src, -amount), Leg(dest, amount)],
        memo=f"deposit via {rail}",
    )
    await conn.execute(
        text(
            "UPDATE rail_transactions SET status='credited', journal_id=:j WHERE rail=:r AND external_id=:e"
        ),
        {"j": jid, "r": rail, "e": external_id},
    )
    return "credited"


EXCHANGE_RAIL = "dc_exchange"
FIRM_PREFIX = "firm:"  # a payout destination naming an in-game firm (a business account)


async def record_exchange_move(conn: AsyncConnection, tx: RailTx) -> str:
    """Mirror one of the Exchange's movements on the shared DC firm onto its partner settlement
    account, exactly once per DC txn: a sweep in from TSEInvestmentBank credits it, an outbound
    treasury action debits it. Returns exchange | parked | duplicate.

    Kept under its own rail key so rail_backing (what bank customers may withdraw over DC) never
    counts the Exchange's money. Outbound moves already happened in-game, so they post even past
    zero (allow_overdraw); the account itself still cannot be overdrawn through the partner API."""
    direction = "in" if tx.amount > 0 else "out"
    amount = accts.money(abs(tx.amount))
    inserted = (
        await conn.execute(
            text(
                "INSERT INTO rail_transactions (rail, external_id, direction, amount, reference, "
                "status, payer, raw) VALUES (:r,:e,:d,:a,:ref,'parked',:p,CAST(:raw AS jsonb)) "
                "ON CONFLICT DO NOTHING RETURNING 1"
            ),
            {
                "r": EXCHANGE_RAIL,
                "e": tx.external_id,
                "d": direction,
                "a": amount,
                "ref": tx.memo,
                "p": tx.payer,
                "raw": json.dumps(tx.raw) if tx.raw is not None else None,
            },
        )
    ).first()
    if not inserted:
        # Seen before. A parked one (no client yet, frozen account) is retried on later polls.
        status = (
            await conn.execute(
                text(
                    "SELECT status FROM rail_transactions WHERE rail=:r AND external_id=:e "
                    "FOR UPDATE"
                ),
                {"r": EXCHANGE_RAIL, "e": tx.external_id},
            )
        ).scalar()
        if status != "parked":
            return "duplicate"
    acct = await _exchange_account(conn)
    if acct is None:
        log.error("exchange move %s parked: no exchange rail client", tx.external_id)
        return "parked"
    if direction == "in":
        src = await accts.system_account(conn, "clearing_inbound")
        legs, kind = [Leg(src, -amount), Leg(acct, amount)], "deposit"
        memo = f"Exchange sweep from TSEInvestmentBank (DC txn {tx.external_id})"
    else:
        dst = await accts.system_account(conn, "clearing_outbound")
        legs, kind = [Leg(acct, -amount), Leg(dst, amount)], "withdrawal"
        memo = f"Exchange outbound: {tx.memo} (DC txn {tx.external_id})"[:200]
    try:
        jid, _ = await post_journal(
            conn,
            kind=kind,
            idempotency_key=f"rail:{EXCHANGE_RAIL}:{tx.external_id}",
            legs=legs,
            memo=memo,
            allow_overdraw=True,
        )
    except Exception:  # e.g. the account is frozen: keep the row parked, keep polling
        log.exception("exchange move %s parked", tx.external_id)
        return "parked"
    await conn.execute(
        text(
            "UPDATE rail_transactions SET status='credited', journal_id=:j "
            "WHERE rail=:r AND external_id=:e"
        ),
        {"j": jid, "r": EXCHANGE_RAIL, "e": tx.external_id},
    )
    return "exchange"


async def _exchange_account(conn: AsyncConnection) -> UUID | None:
    from app.services.partners import EXCHANGE_CLIENT_ID

    return (
        await conn.execute(
            text("SELECT account_id FROM rail_clients WHERE client_id=:c"),
            {"c": EXCHANGE_CLIENT_ID},
        )
    ).scalar()


async def exchange_opening(conn: AsyncConnection, items: list[dict], rail: str) -> dict:
    """Set the Exchange's account from the shared firm's full DC history (`items`, any order):

    * opening balance = everything in the firm before the bank's first credited deposit on
      `rail` (all of it was the Exchange's), posted once;
    * from then on, only the Exchange's own moves (record_exchange_move);
    * moves before that point recorded one by one by an earlier backfill are superseded by the
      opening balance and undone in one correcting journal.

    Idempotent: every journal has a fixed key and recorded moves are never posted twice."""
    first = (
        await conn.execute(
            text(
                "SELECT external_id, CAST(raw->>'postingId' AS bigint) FROM rail_transactions "
                "WHERE rail=:r AND direction='in' AND status='credited' "
                "AND raw->>'postingId' IS NOT NULL "
                "ORDER BY CAST(raw->>'postingId' AS bigint) LIMIT 1"
            ),
            {"r": rail},
        )
    ).first()
    if first is None:
        raise ValueError("the bank has no credited deposit on this rail yet")
    first_txn, t0 = first
    acct = await _exchange_account(conn)
    if acct is None:
        raise ValueError("no exchange rail client: run ensure-exchange first")
    before = [i for i in items if int(i["postingId"]) < t0]
    opening = accts.money(sum((Decimal(str(i["amount"])) for i in before), Decimal(0)))

    # undo earlier one-by-one records of pre-launch moves (now inside the opening balance)
    stale = (
        await conn.execute(
            text(
                "SELECT external_id, direction, amount FROM rail_transactions WHERE rail=:r "
                "AND status='credited' AND CAST(raw->>'postingId' AS bigint) < :t FOR UPDATE"
            ),
            {"r": EXCHANGE_RAIL, "t": t0},
        )
    ).all()
    undone = Decimal(0)
    if stale:
        net_in = sum((a for _, d, a in stale if d == "in"), Decimal(0))
        net_out = sum((a for _, d, a in stale if d == "out"), Decimal(0))
        cin = await accts.system_account(conn, "clearing_inbound")
        cout = await accts.system_account(conn, "clearing_outbound")
        legs = [Leg(acct, net_out - net_in)]
        legs += [Leg(cin, net_in)] if net_in else []
        legs += [Leg(cout, -net_out)] if net_out else []
        await post_journal(
            conn,
            kind="adjustment",
            idempotency_key=f"exchange:supersede:{t0}:{len(stale)}",
            legs=[leg for leg in legs if leg.amount],
            memo=f"Undo {len(stale)} pre-launch Exchange moves (replaced by its opening balance)",
            allow_overdraw=True,
        )
        await conn.execute(
            text(
                "UPDATE rail_transactions SET status='superseded' WHERE rail=:r "
                "AND external_id = ANY(:ids)"
            ),
            {"r": EXCHANGE_RAIL, "ids": [e for e, _, _ in stale]},
        )
        undone = net_in - net_out

    src = await accts.system_account(conn, "clearing_inbound")
    _, opened = await post_journal(
        conn,
        kind="opening_balance",
        idempotency_key=f"exchange:opening:{t0}",
        legs=[Leg(src, -opening), Leg(acct, opening)],
        memo=f"Exchange opening balance: TSEGovtBank holdings before the bank's first deposit "
        f"(DC txn {first_txn})",
        allow_overdraw=True,
    )

    counts = {"exchange": 0, "parked": 0, "duplicate": 0}
    from app.services.dc_treasury import exchange_move

    for it in sorted(items, key=lambda i: int(i["postingId"])):
        if int(it["postingId"]) > t0 and (m := exchange_move(it)) is not None:
            counts[await record_exchange_move(conn, m)] += 1
    balance = (
        await conn.execute(
            text("SELECT COALESCE((SELECT balance FROM account_balances WHERE account_id=:a), 0)"),
            {"a": acct},
        )
    ).scalar_one()
    return {
        "first_deposit_txn": first_txn,
        "opening": str(opening),
        "opening_posted": opened,
        "superseded": len(stale),
        "superseded_net": str(undone),
        **counts,
        "balance": str(balance),
    }


async def resolve_unmatched(
    conn, rail: str, external_id: str, destination: str, admin_id: UUID
) -> str:
    row = (
        await conn.execute(
            text(
                "SELECT amount, status FROM rail_transactions WHERE rail=:r AND external_id=:e FOR UPDATE"
            ),
            {"r": rail, "e": external_id},
        )
    ).first()
    if row is None or row[1] != "unmatched":
        raise HTTPException(409, "not an unmatched deposit")
    dest = await accts.resolve_destination(conn, destination, allow_hidden=True)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin_id),
        action="deposit.resolved",
        target=f"{rail}:{external_id}",
        detail={"to": str(dest)},
    )
    return await _post_deposit(conn, rail, external_id, row[0], dest)


async def rail_event(
    conn: AsyncConnection,
    rail: str,
    kind: str,
    *,
    ok: bool = True,
    ref: str | None = None,
    amount: Decimal | None = None,
    detail: dict | None = None,
) -> None:
    """Operational log row (polls, payout calls); pruned after 90 days by jobs."""
    await conn.execute(
        text(
            "INSERT INTO rail_events (rail, kind, ok, ref, amount, detail) "
            "VALUES (:r, :k, :ok, :ref, :a, CAST(:d AS jsonb))"
        ),
        {
            "r": rail,
            "k": kind,
            "ok": ok,
            "ref": ref,
            "a": amount,
            "d": json.dumps(detail or {}, default=str),
        },
    )


async def poll_rails() -> int:
    n = 0
    for key in enabled_rails():
        # One failing rail (feed down, bad credentials) must not stop the others being polled.
        try:
            n += await _poll_rail(key)
        except Exception as e:
            log.exception("polling %s failed", key)
            if _throttled(f"poll_error:{key}", 300):  # a feed that stays down: one row per 5 min
                continue
            try:
                async with db.engine.begin() as c2:
                    await rail_event(
                        c2,
                        key,
                        "poll_error",
                        ok=False,
                        detail={"error": f"{type(e).__name__}: {e}"[:300]},
                    )
            except Exception:
                log.exception("could not record poll_error for %s", key)
    return n


async def _poll_rail(key: str) -> int:
    n = 0
    rail = get_rail(key)
    counts = {"credited": 0, "parked": 0, "duplicate": 0, "exchange": 0}
    async with db.engine.begin() as conn:
        cur = (
            await conn.execute(
                text("SELECT cursor FROM rail_cursors WHERE rail=:r FOR UPDATE"), {"r": key}
            )
        ).scalar()
        txs, nxt = await rail.list_transactions(cur)
        for t in txs:
            if t.kind == "exchange":
                counts[await record_exchange_move(conn, t)] += 1
                continue
            reference = t.reference
            if hasattr(rail, "route"):
                # a routing failure must not lose the transaction: park it instead
                try:
                    async with conn.begin_nested():
                        reference = await rail.route(conn, t)
                except Exception:
                    log.exception("routing failed for %s:%s", key, t.external_id)
                    reference = None
            try:
                async with conn.begin_nested():
                    outcome = await credit_deposit(
                        conn,
                        rail=key,
                        external_id=t.external_id,
                        amount=t.amount,
                        reference=reference,
                        payer=t.payer,
                        raw=t.raw,
                    )
            except Exception:
                # One bad credit (a frozen destination, say) must not roll back the whole
                # poll and stall every other deposit: park it for a person instead.
                log.exception("crediting %s:%s failed; parked", key, t.external_id)
                async with conn.begin_nested():
                    outcome = await credit_deposit(
                        conn,
                        rail=key,
                        external_id=t.external_id,
                        amount=t.amount,
                        reference=None,
                        payer=t.payer,
                        raw=t.raw,
                    )
            if outcome == "credited":
                n += 1
            counts["parked" if outcome == "unmatched" else outcome] += 1
        await conn.execute(
            text(
                "INSERT INTO rail_cursors (rail, cursor) VALUES (:r,:c) "
                "ON CONFLICT (rail) DO UPDATE SET cursor = EXCLUDED.cursor"
            ),
            {"r": key, "c": nxt},
        )
        # Summary only when the poll did something: the DC feed re-reads an overlap window every
        # tick, so merely seeing (already credited) items is not worth a row.
        stats = getattr(rail, "last_poll_stats", None) or {}
        if (
            counts["credited"]
            or counts["parked"]
            or counts["exchange"]
            or stats.get("foreign")
            or stats.get("malformed")
            or stats.get("complete") is False
        ):
            await rail_event(
                conn,
                key,
                "poll",
                detail={
                    "found": len(txs),
                    **counts,
                    "foreign": stats.get("foreign", 0),
                    "malformed": stats.get("malformed", 0),
                    "complete": stats.get("complete", True),
                },
            )
    return n


# --- withdrawals ---------------------------------------------------------------------------


async def execute_withdrawal(conn: AsyncConnection, customer_id: UUID, p: dict) -> dict:
    """p["purpose"] is 'withdrawal' (the default) or 'balance_note' (the weekly 0.01 statement:
    no fee and no min/max, but otherwise the same checks)."""
    from app import notecodec
    from app.services import notes, settings_admin

    account_id, amount = UUID(p["account_id"]), accts.money(p["amount"])
    purpose = p.get("purpose", "withdrawal")
    await accts.require(conn, customer_id, account_id, "pay")
    rail = get_rail(p["rail"])
    wid = UUID(p["withdrawal_id"]) if p.get("withdrawal_id") else uuid4()
    existing = (
        await conn.execute(
            text("SELECT status FROM withdrawals WHERE withdrawal_id=:w"), {"w": wid}
        )
    ).first()
    if existing:
        return {"withdrawal_id": str(wid), "status": existing[0], "replayed": True}
    firm = None
    if getattr(rail, "uses_linked_minecraft", False):
        # Fixed when requested, re-checked here: a business account pays its company's firm and
        # nothing else does. An alias changed while this waited for approval fails cleanly.
        from app.services import business

        firm = await business.payout_firm(conn, account_id)
        asked = p["destination"] if p["destination"].startswith(FIRM_PREFIX) else None
        if firm != asked:
            raise HTTPException(409, "the payout destination changed, please withdraw again")
    # Re-checked here, not only at request time: the method may have changed during step-up.
    method = await settings_admin.get_method(conn, p["rail"])
    if purpose == "balance_note":
        if not method["enabled"]:
            raise HTTPException(409, "this withdrawal method is unavailable")
        fee = Decimal(0)
    else:
        settings_admin.check_method(method, amount)
        fee = settings_admin.fee(amount, method["fee_flat"], method["fee_pct"])
    # A balance note that does not fit one memo goes out as extra 0.01 payouts, paid by the
    # customer like the rest, so they count everywhere the amount does.
    note_on = notes.enabled(rail) and not firm  # notes are a person's own balances
    try:
        n_parts = await notes.parts_needed(conn, customer_id) if note_on else 1
    except notecodec.NoteError as e:
        raise HTTPException(409, "too many accounts for a balance note, contact support") from e
    extra = notes.PART_AMOUNT * (n_parts - 1)
    await require_funds(conn, account_id, amount + fee + extra)
    if getattr(get_rail(p["rail"]), "requires_backing", False):
        # Real money leaves only up to what real money brought in through this rail. Balances
        # created inside the bank (loans, interest, test deposits) cannot be cashed out of a
        # pool that belongs to someone else.
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"backing:{p['rail']}"}
        )
        if amount + extra > await rail_backing(conn, p["rail"]):
            raise HTTPException(
                409, "this withdrawal method is temporarily limited, contact support"
            )
    sink = await accts.system_account(conn, "clearing_outbound")
    # The fee rides in the same journal, so a failed or refunded withdrawal returns it too.
    legs = [Leg(account_id, -amount - fee), Leg(sink, amount)]
    if fee > 0:
        legs.append(Leg(await accts.system_account(conn, "fee_income"), fee))
    try:
        jid, _ = await post_journal(
            conn,
            kind="withdrawal",
            idempotency_key=f"wd:{wid}",
            legs=legs,
            memo=f"withdrawal via {p['rail']}",
        )
        part_journals = []
        for k in range(1, n_parts):
            pj, _ = await post_journal(
                conn,
                kind="withdrawal",
                idempotency_key=f"wd:{notes.part_id(wid, k)}",
                legs=[Leg(account_id, -notes.PART_AMOUNT), Leg(sink, notes.PART_AMOUNT)],
                memo=f"balance note part {k + 1}/{n_parts}",
            )
            part_journals.append(pj)
    except Exception as e:
        if type(e).__name__ == "InsufficientFunds":
            raise HTTPException(400, "not enough money in this account") from e
        raise
    # Checked after posting, under the balance row lock the journal took: a concurrent request
    # waits for this one to commit and then counts it, so the limit holds under a race.
    await accts.check_daily_limit(conn, account_id)
    # After every debit above, in the same transaction: the note shows balances as they now are.
    note_ts, memos = (
        await notes.snapshot(conn, customer_id, p["destination"]) if note_on else (None, [None])
    )
    if len(memos) != n_parts:  # an account was opened or closed meanwhile
        raise HTTPException(409, "your accounts changed while withdrawing, please try again")
    rows = [(wid, None, amount, fee, jid, purpose)] + [
        (
            notes.part_id(wid, k),
            wid,
            notes.PART_AMOUNT,
            Decimal(0),
            part_journals[k - 1],
            "note_part",
        )
        for k in range(1, n_parts)
    ]
    for (rid, parent, amt, f, j, purp), memo in zip(rows, memos, strict=True):
        await conn.execute(
            text(
                "INSERT INTO withdrawals (withdrawal_id, customer_id, account_id, rail, "
                "destination, amount, fee, journal_id, purpose, memo, note_ts, parent_id) "
                "VALUES (:w,:c,:a,:r,:d,:m,:f,:j,:p,:memo,:nt,:parent)"
            ),
            {
                "w": rid,
                "c": customer_id,
                "a": account_id,
                "r": p["rail"],
                "d": p["destination"],
                "m": amt,
                "f": f,
                "j": j,
                "p": purp,
                "memo": memo,
                "nt": note_ts,
                "parent": parent,
            },
        )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer_id),
        action="withdrawal.requested",
        target=str(wid),
        detail={
            "amount": str(amount),
            "fee": str(fee),
            "rail": p["rail"],
            "purpose": purpose,
            "note_parts": n_parts if note_on else 0,
        },
    )
    return {
        "withdrawal_id": str(wid),
        "status": "processing",
        "fee": str(fee),
        "note_charge": str(extra),
    }


async def require_funds(conn: AsyncConnection, account_id: UUID, total: Decimal) -> None:
    """Refuse a withdrawal the account cannot cover (amount plus fee). Checked before the rail's
    backing so a customer short of money is told that, not that the method is limited. The
    ledger re-checks under lock when the journal posts."""
    available, allow_negative = (
        await conn.execute(
            text(
                "SELECT COALESCE(b.balance,0) - COALESCE(b.held,0) + a.overdraft_limit, "
                "a.allow_negative FROM accounts a LEFT JOIN account_balances b USING (account_id) "
                "WHERE a.account_id=:a"
            ),
            {"a": account_id},
        )
    ).one()
    if not allow_negative and total > available:
        raise HTTPException(
            400, f"not enough money: {max(available, Decimal(0)):.2f} available in this account"
        )


async def rail_backing(conn: AsyncConnection, rail: str) -> Decimal:
    """Credited inbound minus withdrawals that have not failed, for one rail."""
    inbound = (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(amount),0) FROM rail_transactions WHERE rail=:r "
                "AND direction='in' AND status='credited'"
            ),
            {"r": rail},
        )
    ).scalar_one()
    out = (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE rail=:r AND status <> 'failed'"
            ),
            {"r": rail},
        )
    ).scalar_one()
    return inbound - out


async def process_withdrawals(limit: int = 20) -> int:
    done = 0
    async with db.engine.begin() as conn:
        ids = [
            r[0]
            for r in (
                await conn.execute(
                    text(
                        "SELECT withdrawal_id FROM withdrawals WHERE status='processing' "
                        "ORDER BY created_ts LIMIT :l"
                    ),
                    {"l": limit},
                )
            ).all()
        ]
    for wid in ids:
        async with db.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT rail, destination, amount, journal_id, memo FROM withdrawals "
                        "WHERE withdrawal_id=:w AND status='processing' FOR UPDATE SKIP LOCKED"
                    ),
                    {"w": wid},
                )
            ).first()
            if row is None:
                continue
            try:
                res = await get_rail(row[0]).withdraw(
                    row[1], row[2], f"bank-wd-{wid}", row[4] or "bank withdrawal"
                )
            except Exception as e:  # unknown outcome: never refund automatically
                res = WithdrawResult(
                    ok=False, safe_to_reverse=False, error=f"{type(e).__name__}: {e}"
                )
            if res.retry_later:
                break  # stays 'processing'; the next tick tries again
            status = "completed" if res.ok else "failed" if res.safe_to_reverse else "held"
            if res.ok:
                await conn.execute(
                    text(
                        "UPDATE withdrawals SET status='completed', rail_ref=:r, updated_ts=now() "
                        "WHERE withdrawal_id=:w"
                    ),
                    {"r": res.rail_ref, "w": wid},
                )
            elif res.safe_to_reverse:
                await reverse_journal(
                    conn, row[3], idempotency_key=f"wd:{wid}:reverse", memo="withdrawal failed"
                )
                await conn.execute(
                    text(
                        "UPDATE withdrawals SET status='failed', error=:e, updated_ts=now() "
                        "WHERE withdrawal_id=:w"
                    ),
                    {"e": res.error, "w": wid},
                )
            else:
                await conn.execute(
                    text(
                        "UPDATE withdrawals SET status='held', error=:e, updated_ts=now() "
                        "WHERE withdrawal_id=:w"
                    ),
                    {"e": res.error, "w": wid},
                )
            # After the status write and in a savepoint: the money has already moved, so a
            # failed log row must never roll the status back (the next tick would pay again).
            try:
                async with conn.begin_nested():
                    await rail_event(
                        conn,
                        row[0],
                        "payout",
                        ok=res.ok,
                        ref=str(wid),
                        amount=row[2],
                        detail={"outcome": status, "rail_ref": res.rail_ref, "error": res.error},
                    )
                    await audit(
                        conn,
                        actor_kind="system",
                        actor_id=None,
                        action=f"withdrawal.{status}",
                        target=str(wid),
                        detail={
                            "rail": row[0],
                            "amount": str(row[2]),
                            "rail_ref": res.rail_ref,
                            "error": res.error,
                        },
                    )
            except Exception:
                log.exception("payout log for withdrawal %s failed", wid)
            done += 1
    return done


async def resolve_held(conn, withdrawal_id: UUID, outcome: str, admin_id: UUID) -> dict:
    row = (
        await conn.execute(
            text("SELECT status, journal_id FROM withdrawals WHERE withdrawal_id=:w FOR UPDATE"),
            {"w": withdrawal_id},
        )
    ).first()
    if row is None or row[0] != "held":
        raise HTTPException(409, "withdrawal is not held")
    if outcome == "refund":
        await reverse_journal(
            conn,
            row[1],
            idempotency_key=f"wd:{withdrawal_id}:reverse",
            memo="withdrawal refunded by admin",
        )
        status = "failed"
    else:
        status = "completed"
    await conn.execute(
        text("UPDATE withdrawals SET status=:s, updated_ts=now() WHERE withdrawal_id=:w"),
        {"s": status, "w": withdrawal_id},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin_id),
        action="withdrawal.resolved",
        target=str(withdrawal_id),
        detail={"outcome": outcome},
    )
    return {"status": status}


# --- partner (Exchange) hook ---------------------------------------------------------------


async def notify_partner_if_settlement(
    conn, to_account: UUID, journal_id, amount, memo, from_label
):
    client = (
        await conn.execute(
            text("SELECT client_id FROM rail_clients WHERE account_id=:a AND enabled"),
            {"a": to_account},
        )
    ).scalar()
    if client:
        from app.services.exchange_link import link_ref_for_journal

        await webhooks.emit(
            conn,
            "rail_client",
            client,
            "deposit.received",
            {
                "journal_id": str(journal_id),
                "amount": str(amount),
                "memo": memo,
                "from": from_label,
                # The Exchange credits by this (the sender's link), never by the memo.
                "link_ref": await link_ref_for_journal(conn, journal_id, to_account),
            },
        )


def dumps(x) -> str:
    return json.dumps(x)
