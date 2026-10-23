"""Accounts, access control, transfers, payees, schedules."""

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.config import settings
from app.services.audit import audit
from app.services.ledger import InsufficientFunds, LedgerError, Leg, post_journal

ORG_PERMS = {
    "owner": {"view", "pay", "approve", "manage"},
    "admin": {"view", "pay", "approve", "manage"},
    "accountant": {"view", "pay"},
    "viewer": {"view"},
}
DEFAULT_DAILY_OUT = Decimal("25000")  # accounts without a product (see open_account)


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.0001"))


async def system_account(conn: AsyncConnection, kind: str) -> UUID:
    await conn.execute(
        text(
            "INSERT INTO accounts (owner_kind, kind, allow_negative) "
            "VALUES ('system', :k, TRUE) ON CONFLICT DO NOTHING"
        ),
        {"k": kind},
    )
    return (
        await conn.execute(
            text("SELECT account_id FROM accounts WHERE owner_kind='system' AND kind=:k"),
            {"k": kind},
        )
    ).scalar_one()


async def open_account(
    conn: AsyncConnection,
    *,
    owner_kind: str,
    owner_id: str,
    kind: str,
    nickname: str | None = None,
) -> UUID:
    """Customer and org accounts start on their type's product terms (account_products);
    other kinds (partner settlement) have no product and start with no interest or overdraft."""
    for _ in range(10):
        number = "4" + "".join(secrets.choice("0123456789") for _ in range(9))
        row = (
            await conn.execute(
                text(
                    "INSERT INTO accounts (owner_kind, owner_id, kind, number, nickname, "
                    "interest_rate_apy, daily_out_limit, overdraft_limit, overdraft_apr) "
                    "SELECT :ok, :oi, :k, :n, :nick, COALESCE(p.interest_rate_apy, 0), "
                    "  CASE WHEN p.kind IS NULL THEN CAST(:lim AS numeric) ELSE p.daily_out_limit END, "
                    "  COALESCE(p.overdraft_limit, 0), COALESCE(p.overdraft_apr, 0) "
                    "FROM (SELECT 1) one LEFT JOIN account_products p ON p.kind = :k "
                    "  AND :ok IN ('customer','org') "
                    "ON CONFLICT (number) WHERE number IS NOT NULL DO NOTHING RETURNING account_id"
                ),
                {
                    "ok": owner_kind,
                    "oi": owner_id,
                    "k": kind,
                    "n": number,
                    "nick": nickname,
                    "lim": DEFAULT_DAILY_OUT,
                },
            )
        ).first()
        if row:
            return row[0]
    raise LedgerError("could not allocate account number")


async def access(conn: AsyncConnection, customer_id: UUID, account_id: UUID) -> set[str]:
    """Permissions the customer holds on the account (empty set = none)."""
    row = (
        await conn.execute(
            text("SELECT owner_kind, owner_id FROM accounts WHERE account_id = :a"),
            {"a": account_id},
        )
    ).first()
    if row is None:
        return set()
    if row[0] == "customer":
        return {"view", "pay", "approve", "manage"} if row[1] == str(customer_id) else set()
    if row[0] == "org":
        role = (
            await conn.execute(
                text(
                    "SELECT role FROM org_members WHERE org_id = CAST(:o AS uuid) AND customer_id = :c"
                ),
                {"o": row[1], "c": customer_id},
            )
        ).scalar()
        return set(ORG_PERMS.get(role, set()))
    return set()


async def require(conn, customer_id: UUID, account_id: UUID, perm: str) -> None:
    if perm not in await access(conn, customer_id, account_id):
        # same answer for "missing" and "not yours" so ids cannot be probed
        raise HTTPException(404, "account not found")


async def list_accounts(conn: AsyncConnection, customer_id: UUID) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT a.account_id, a.kind, a.number, a.nickname, a.owner_kind, a.owner_id, "
                "COALESCE(b.balance,0), COALESCE(b.held,0), a.interest_rate_apy, o.name, "
                "COALESCE(m.role, 'owner'), a.status, o.business_name "
                "FROM accounts a LEFT JOIN account_balances b USING (account_id) "
                "LEFT JOIN orgs o ON a.owner_kind='org' AND o.org_id = CAST(a.owner_id AS uuid) "
                "LEFT JOIN org_members m ON a.owner_kind='org' AND m.org_id = o.org_id "
                "  AND m.customer_id = :c "
                "WHERE a.status <> 'closed' AND ((a.owner_kind='customer' "
                "   AND a.owner_id = CAST(:c AS text)) "
                "   OR (a.owner_kind='org' AND m.customer_id IS NOT NULL)) "
                "ORDER BY a.owner_kind, a.created_ts"
            ),
            {"c": customer_id},
        )
    ).all()
    return [
        {
            "account_id": str(r[0]),
            "kind": r[1],
            "number": r[2],
            "nickname": r[3],
            "owner_kind": r[4],
            "owner_id": r[5],
            "balance": str(r[6]),
            "held": str(r[7]),
            "available": str(r[6] - r[7]),
            "apy": str(r[8]),
            "org_name": r[9],
            "role": r[10],
            "status": r[11],
            "business_name": r[12],
        }
        for r in rows
    ]


async def resolve_destination(
    conn: AsyncConnection, ref: str, *, allow_hidden: bool = False
) -> UUID:
    """Accept an account id, an account number, or @handle (that person's checking).

    A customer who turned visibility off can't be found by @handle (it reads as not found);
    allow_hidden is for money coming in on their own behalf (rail deposits, admin fixes)."""
    ref = ref.strip()
    if ref.startswith("@"):
        row = (
            await conn.execute(
                text(
                    "SELECT a.account_id FROM accounts a JOIN customers c "
                    "ON a.owner_kind='customer' AND a.owner_id = CAST(c.customer_id AS text) "
                    "WHERE c.handle = :h AND a.kind = 'checking' AND a.status = 'active' "
                    "AND (c.visible OR :hidden)"
                ),
                {"h": ref[1:].lower(), "hidden": allow_hidden},
            )
        ).first()
    elif ref.isdigit():
        row = (
            await conn.execute(
                text(
                    "SELECT account_id FROM accounts WHERE number = :n "
                    "AND owner_kind IN ('customer','org','partner')"
                ),
                {"n": ref},
            )
        ).first()
    else:
        try:
            # Only accounts that belong to somebody: system and loan accounts are not places
            # to send money, even by id.
            row = (
                await conn.execute(
                    text(
                        "SELECT account_id FROM accounts WHERE account_id = :a "
                        "AND owner_kind IN ('customer','org','partner')"
                    ),
                    {"a": UUID(ref)},
                )
            ).first()
        except ValueError:
            row = None
    if row is None:
        raise HTTPException(404, "destination not found")
    return row[0]


async def spent_today(conn: AsyncConnection, account_id: UUID) -> Decimal:
    return (
        await conn.execute(
            text(
                "SELECT COALESCE(-SUM(p.amount), 0) FROM postings p JOIN journals j USING (journal_id) "
                "WHERE p.account_id = :a AND p.amount < 0 "
                "AND j.kind IN ('transfer','withdrawal','payment','payroll') "
                "AND j.created_ts >= date_trunc('day', now() AT TIME ZONE 'utc') AT TIME ZONE 'utc'"
            ),
            {"a": account_id},
        )
    ).scalar_one()


async def check_daily_limit(conn: AsyncConnection, account_id: UUID) -> None:
    """Raise 429 if today's outflow from the account, including postings made in the current
    transaction, exceeds its daily limit. Call after posting, under the row lock."""
    limit = (
        await conn.execute(
            text("SELECT daily_out_limit FROM accounts WHERE account_id=:a"), {"a": account_id}
        )
    ).scalar()
    if limit is not None and await spent_today(conn, account_id) > limit:
        raise HTTPException(429, "daily outgoing limit reached")


@dataclass
class TransferResult:
    journal_id: UUID
    created: bool
    fee: Decimal = Decimal(0)


async def transfer(
    conn: AsyncConnection,
    *,
    actor: UUID,
    from_account: UUID,
    to_account: UUID,
    amount: Decimal,
    memo: str | None,
    idempotency_key: str,
    kind: str = "transfer",
    check_access: bool = True,
) -> TransferResult:
    amount = money(amount)
    if amount <= 0:
        raise HTTPException(400, "amount must be positive")
    if from_account == to_account:
        raise HTTPException(400, "same account")
    if check_access:
        await require(conn, actor, from_account, "pay")
    rows = {
        r[0]: r
        for r in (
            await conn.execute(
                text(
                    "SELECT a.account_id, a.status, a.currency, a.daily_out_limit, a.owner_kind, "
                    "a.owner_id, p.transfer_fee_flat, p.transfer_fee_pct FROM accounts a "
                    "LEFT JOIN account_products p ON p.kind = a.kind "
                    "  AND a.owner_kind IN ('customer','org') WHERE a.account_id = ANY(:ids)"
                ),
                {"ids": [from_account, to_account]},
            )
        ).all()
    }
    if to_account not in rows:
        raise HTTPException(404, "destination not found")
    src, dst = rows[from_account], rows[to_account]
    if src[1] != "active" or dst[1] != "active":
        raise HTTPException(409, "account is not active")
    if src[2] != dst[2]:
        raise HTTPException(400, "currency mismatch")
    # Replays of an already-posted journal must not trip the limit.
    existing = (
        await conn.execute(
            text("SELECT journal_id FROM journals WHERE idempotency_key = :k"),
            {"k": idempotency_key},
        )
    ).first()
    if existing:
        return TransferResult(existing[0], False)
    # Paying someone else carries the source product's transfer fee, posted in the same
    # journal so a reversal refunds it too. Moving money between your own accounts is free.
    fee = Decimal(0)
    if kind == "transfer" and src[6] is not None and (src[4], src[5]) != (dst[4], dst[5]):
        from app.services.settings_admin import fee as calc_fee

        fee = calc_fee(amount, src[6], src[7])
    legs = [Leg(from_account, -amount - fee), Leg(to_account, amount)]
    if fee > 0:
        legs.append(Leg(await system_account(conn, "fee_income"), fee))
    try:
        jid, created = await post_journal(
            conn, kind=kind, idempotency_key=idempotency_key, legs=legs, memo=memo
        )
    except InsufficientFunds as e:
        raise HTTPException(400, "insufficient funds") from e
    except LedgerError as e:
        raise HTTPException(400, str(e)) from e
    if created:
        # After the posting, while this transaction holds the balance row lock: a concurrent
        # request blocks until this one commits and then sees its posting, so two requests
        # cannot both squeeze under the limit. A breach rolls the whole request back.
        await check_daily_limit(conn, from_account)
    if created:
        await audit(
            conn,
            actor_kind="customer",
            actor_id=str(actor),
            action=f"{kind}.posted",
            target=str(jid),
            detail={
                "from": str(from_account),
                "to": str(to_account),
                "amount": str(amount),
                "fee": str(fee),
            },
        )
    if created:
        from app.services import rails

        await rails.notify_partner_if_settlement(conn, to_account, jid, amount, memo, str(actor))
    return TransferResult(jid, created, fee)


async def history(
    conn: AsyncConnection,
    account_id: UUID,
    limit: int = 100,
    before: int | None = None,
    *,
    reveal: bool = False,
):
    """reveal: admin view, shows private counterparties' handles instead of 'private'."""
    rows = (
        await conn.execute(
            text(
                "SELECT p.posting_id, j.created_ts, j.kind, j.memo, p.amount, "
                "(SELECT string_agg(COALESCE("
                "    CASE WHEN CAST(:rv AS boolean) OR c.visible OR a2.owner_id = a.owner_id THEN c.handle "
                "         WHEN c.customer_id IS NOT NULL THEN 'private' END, "
                "    o.name, a2.kind), ', ') FROM postings p2 "
                "  JOIN accounts a2 ON a2.account_id = p2.account_id "
                "  LEFT JOIN customers c ON a2.owner_kind='customer' AND a2.owner_id = CAST(c.customer_id AS text) "
                "  LEFT JOIN orgs o ON a2.owner_kind='org' AND a2.owner_id = CAST(o.org_id AS text) "
                "  WHERE p2.journal_id = j.journal_id AND p2.account_id <> p.account_id "
                "  AND NOT (a2.owner_kind='system' AND a2.kind='fee_income')), j.journal_id "
                "FROM postings p JOIN journals j USING (journal_id) "
                "JOIN accounts a ON a.account_id = p.account_id "
                "WHERE p.account_id = :a AND (CAST(:b AS bigint) IS NULL OR p.posting_id < :b) "
                "ORDER BY p.posting_id DESC LIMIT :l"
            ),
            {"a": account_id, "l": min(limit, 200), "b": before, "rv": reveal},
        )
    ).all()
    return [
        {
            "id": r[0],
            "ts": r[1].isoformat(),
            "kind": r[2],
            "memo": r[3],
            "amount": str(r[4]),
            "other": r[5],
            "journal_id": str(r[6]),
        }
        for r in rows
    ]


async def balance_at(
    conn: AsyncConnection, account_id: UUID, ts: datetime, *, inclusive: bool = False
) -> Decimal:
    """Balance from journals before `ts` (or at it too, when inclusive: a journal's created_ts is
    its transaction's now(), so inclusive at a transaction's now() covers its own postings)."""
    op = "<=" if inclusive else "<"
    return (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(p.amount),0) FROM postings p JOIN journals j USING (journal_id) "
                f"WHERE p.account_id = :a AND j.created_ts {op} :t"
            ),
            {"a": account_id, "t": ts},
        )
    ).scalar_one()


# --- closing --------------------------------------------------------------------------------


async def close_check(conn: AsyncConnection, actor: UUID, account_id: UUID) -> dict:
    """Refuse closes that would strand money or obligations. Returns the account row."""
    await require(conn, actor, account_id, "manage")
    row = (
        (
            await conn.execute(
                text(
                    "SELECT a.account_id, a.kind, a.owner_kind, a.owner_id, a.status, "
                    "COALESCE(b.balance,0) AS balance, COALESCE(b.held,0) AS held "
                    "FROM accounts a LEFT JOIN account_balances b USING (account_id) "
                    "WHERE a.account_id=:a FOR UPDATE OF a"
                ),
                {"a": account_id},
            )
        )
        .mappings()
        .one()
    )
    if row["status"] != "active":
        raise HTTPException(409, "account is not active")
    if row["held"] > 0:
        raise HTTPException(409, "account has pending card holds; try again once they settle")
    if row["kind"] == "checking":
        # @handle payments land in the owner's checking account, so one must stay open.
        others = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM accounts WHERE owner_kind=:ok AND owner_id=:oi "
                    "AND kind='checking' AND status='active' AND account_id<>:a"
                ),
                {"ok": row["owner_kind"], "oi": row["owner_id"], "a": account_id},
            )
        ).scalar_one()
        if not others:
            raise HTTPException(409, "you need at least one open checking account")
    loans = (
        await conn.execute(
            text(
                "SELECT count(*) FROM loans WHERE status IN ('pending','active','delinquent') "
                "AND (deposit_account=:a OR repay_account=:a)"
            ),
            {"a": account_id},
        )
    ).scalar_one()
    if loans:
        raise HTTPException(409, "a loan pays out to or repays from this account")
    return dict(row)


async def _settle_accruals(conn: AsyncConnection, account_id: UUID) -> None:
    """Post interest and overdraft interest accrued this month now: the monthly job cannot
    post to a closed account."""
    from app.services import lending
    from app.services.ledger import Leg as L

    od = (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(amount),0) FROM overdraft_accruals "
                "WHERE account_id=:a AND NOT posted"
            ),
            {"a": account_id},
        )
    ).scalar_one()
    if lending.q(od) > 0:
        income = await system_account(conn, "loan_interest_income")
        await post_journal(
            conn,
            kind="overdraft_interest",
            idempotency_key=f"odint:{account_id}:close",
            legs=[L(account_id, -lending.q(od)), L(income, lending.q(od))],
            memo="overdraft interest to close",
            allow_overdraw=True,
        )
    await conn.execute(
        text("UPDATE overdraft_accruals SET posted=TRUE WHERE account_id=:a AND NOT posted"),
        {"a": account_id},
    )
    acc = (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(amount),0) FROM interest_accruals "
                "WHERE account_id=:a AND posted_journal IS NULL"
            ),
            {"a": account_id},
        )
    ).scalar_one()
    if lending.q(acc) > 0:
        expense = await system_account(conn, "interest_expense")
        jid, _ = await post_journal(
            conn,
            kind="interest",
            idempotency_key=f"interest:{account_id}:close",
            legs=[L(expense, -lending.q(acc)), L(account_id, lending.q(acc))],
            memo="interest to close",
        )
        await conn.execute(
            text(
                "UPDATE interest_accruals SET posted_journal=:j "
                "WHERE account_id=:a AND posted_journal IS NULL"
            ),
            {"j": jid, "a": account_id},
        )


async def close_account(
    conn: AsyncConnection, actor: UUID, account_id: UUID, sweep_to: UUID | None
) -> dict:
    """Pay out what is left to `sweep_to`, then mark the account closed. Nothing is deleted:
    the account, its history and statements stay; it just leaves the customer's list and can
    no longer send or receive (the ledger only posts to active accounts)."""
    await close_check(conn, actor, account_id)
    await _settle_accruals(conn, account_id)
    bal = (
        await conn.execute(
            text("SELECT COALESCE(balance,0) FROM account_balances WHERE account_id=:a"),
            {"a": account_id},
        )
    ).scalar()
    bal = money(bal or 0)
    if bal < 0:
        raise HTTPException(409, "account is overdrawn; bring it to zero before closing")
    swept = None
    if bal > 0:
        if sweep_to is None:
            raise HTTPException(400, "choose an account for the remaining balance")
        if sweep_to == account_id:
            raise HTTPException(400, "choose a different account for the remaining balance")
        try:
            # Its own kind: no transfer fee, and not counted against daily limits.
            swept, _ = await post_journal(
                conn,
                kind="account_close",
                idempotency_key=f"close:{account_id}",
                legs=[Leg(account_id, -bal), Leg(sweep_to, bal)],
                memo="closing balance",
            )
        except LedgerError as e:
            raise HTTPException(409, "the receiving account cannot accept the balance") from e
    await conn.execute(
        text("UPDATE accounts SET status='closed' WHERE account_id=:a"), {"a": account_id}
    )
    await conn.execute(
        text("UPDATE cards SET status='closed' WHERE account_id=:a AND status<>'closed'"),
        {"a": account_id},
    )
    await conn.execute(
        text(
            "UPDATE scheduled_transfers SET status='cancelled' WHERE status='active' "
            "AND (from_account=:a OR to_account=:a)"
        ),
        {"a": account_id},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(actor),
        action="account.closed",
        target=str(account_id),
        detail={"swept": str(bal), "to": str(sweep_to) if bal > 0 else None},
    )
    return {"status": "closed", "swept": str(bal), "journal_id": str(swept) if swept else None}


# --- step-up (two-phase confirmation) -----------------------------------------------------


def needs_step_up(amount: Decimal) -> bool:
    return amount >= Decimal(settings.step_up_threshold)


def require_discord(customer, what: str) -> None:
    """Codes are DM'd on Discord, so prototype-login customers cannot confirm anything."""
    if not customer.discord_id:
        raise HTTPException(403, f"sign in with Discord to {what}")


async def start_step_up(conn, customer, purpose: str, payload: dict, context: str) -> str:
    """DM a confirmation code naming `context` (what is being authorised); the action runs at
    /api/step-up/confirm. A DM that cannot be delivered fails closed."""
    from app.services import twofa

    require_discord(customer, f"move {settings.step_up_threshold} or more")
    challenge_id, delivery = await twofa.issue(
        conn,
        customer_id=customer.customer_id,
        discord_id=customer.discord_id,
        purpose=purpose,
        request=None,
        payload=payload,
        context=context[:200],
    )
    if challenge_id is None:
        raise twofa.delivery_error(delivery)
    return challenge_id


async def consume_step_up(
    conn, customer, challenge_id: str, code: str, request=None
) -> tuple[str, dict]:
    from app.services import twofa

    v = await twofa.verify(
        conn,
        challenge_id,
        code,
        purposes=twofa.STEP_UP,
        customer_id=customer.customer_id,
        request=request,
    )
    return v.purpose, v.payload


class StepUpRequired(Exception):
    """Raised by admin_step_up: the request must be repeated with the code (app.main turns it
    into a 202 that the frontend's api() helper understands)."""

    def __init__(self, challenge_id: str):
        super().__init__(challenge_id)
        self.challenge_id = challenge_id


def _canonical(body) -> str:
    import json

    return json.dumps(body, sort_keys=True, default=str, separators=(",", ":"))


async def admin_step_up(conn, request, admin, body) -> None:
    """Confirm-and-retry for sensitive admin actions. The first call DMs a code bound to this
    exact method, path and body and raises StepUpRequired; the client repeats the same request
    with X-Step-Up-Challenge and X-Step-Up-Code headers, which this verifies (purpose
    admin_action is never accepted by /api/step-up/confirm, and the payload must match, so a
    code for one action cannot authorise another)."""
    from app.services import twofa

    if settings.dev_login and not admin.discord_id:
        return  # prototype login: no DMs possible; it only ever runs behind another gate
    payload = {"method": request.method, "path": request.url.path, "body": _canonical(body)}
    challenge = request.headers.get("x-step-up-challenge")
    code = request.headers.get("x-step-up-code")
    if challenge and code:
        v = await twofa.verify(
            conn,
            challenge,
            code,
            purposes=(twofa.ADMIN_ACTION,),
            customer_id=admin.customer_id,
            request=request,
        )
        if v.payload != payload:
            from app.services.audit import audit_detached

            await audit_detached(
                actor_kind="customer",
                actor_id=str(admin.customer_id),
                action="sec.step_up_refused",
                detail={"method": request.method, "path": request.url.path},
                request=request,
            )
            raise HTTPException(403, "this code was issued for a different action")
        return
    from app import db

    # Own connection: raising rolls the request's transaction back, and the challenge must
    # outlive that so the retry can find it.
    async with db.engine.begin() as c2:
        challenge_id = await start_step_up(
            c2,
            admin,
            twofa.ADMIN_ACTION,
            payload,
            f"admin action {request.method} {request.url.path}",
        )
    raise StepUpRequired(challenge_id)


async def insert_schedule(conn: AsyncConnection, customer_id: UUID, p: dict) -> dict:
    """p: from, to (account ids), amount, memo, frequency, first_run (ISO). The caller has
    already checked access and any step-up or approval the amount needs."""
    sid = (
        await conn.execute(
            text(
                "INSERT INTO scheduled_transfers (created_by, from_account, to_account, amount, "
                "memo, frequency, next_run_ts) VALUES (:c, :f, :t, :a, :m, :q, :n) RETURNING schedule_id"
            ),
            {
                "c": customer_id,
                "f": UUID(p["from"]),
                "t": UUID(p["to"]),
                "a": Decimal(p["amount"]),
                "m": p["memo"],
                "q": p["frequency"],
                "n": datetime.fromisoformat(p["first_run"]),
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer_id),
        action="schedule.created",
        target=str(sid),
    )
    return {"schedule_id": str(sid)}


def new_idem(customer_id: UUID, client_key: str | None) -> str:
    return f"api:{customer_id}:{client_key}" if client_key else f"api:{customer_id}:{uuid4()}"


def utcnow() -> datetime:
    return datetime.now(UTC)
