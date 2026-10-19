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
from app.services.audit import audit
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


async def poll_rails() -> int:
    n = 0
    for key in enabled_rails():
        rail = get_rail(key)
        async with db.engine.begin() as conn:
            cur = (
                await conn.execute(
                    text("SELECT cursor FROM rail_cursors WHERE rail=:r FOR UPDATE"), {"r": key}
                )
            ).scalar()
            txs, nxt = await rail.list_transactions(cur)
            for t in txs:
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
            await conn.execute(
                text(
                    "INSERT INTO rail_cursors (rail, cursor) VALUES (:r,:c) "
                    "ON CONFLICT (rail) DO UPDATE SET cursor = EXCLUDED.cursor"
                ),
                {"r": key, "c": nxt},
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
    note_on = notes.enabled(rail)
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
            },
        )


def dumps(x) -> str:
    return json.dumps(x)
