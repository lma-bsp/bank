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
DEFAULT_DAILY_OUT = Decimal("25000")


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
    apy: str = "0",
    nickname: str | None = None,
) -> UUID:
    for _ in range(10):
        number = "4" + "".join(secrets.choice("0123456789") for _ in range(9))
        row = (
            await conn.execute(
                text(
                    "INSERT INTO accounts (owner_kind, owner_id, kind, number, nickname, "
                    "interest_rate_apy, daily_out_limit) "
                    "VALUES (:ok, :oi, :k, :n, :nick, :apy, :lim) "
                    "ON CONFLICT (number) WHERE number IS NOT NULL DO NOTHING RETURNING account_id"
                ),
                {
                    "ok": owner_kind,
                    "oi": owner_id,
                    "k": kind,
                    "n": number,
                    "nick": nickname,
                    "apy": apy,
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
                "COALESCE(m.role, 'owner'), a.status "
                "FROM accounts a LEFT JOIN account_balances b USING (account_id) "
                "LEFT JOIN orgs o ON a.owner_kind='org' AND o.org_id = CAST(a.owner_id AS uuid) "
                "LEFT JOIN org_members m ON a.owner_kind='org' AND m.org_id = o.org_id "
                "  AND m.customer_id = :c "
                "WHERE (a.owner_kind='customer' AND a.owner_id = CAST(:c AS text)) "
                "   OR (a.owner_kind='org' AND m.customer_id IS NOT NULL) "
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
        }
        for r in rows
    ]


async def resolve_destination(conn: AsyncConnection, ref: str) -> UUID:
    """Accept an account id, an account number, or @handle (that person's checking)."""
    ref = ref.strip()
    if ref.startswith("@"):
        row = (
            await conn.execute(
                text(
                    "SELECT a.account_id FROM accounts a JOIN customers c "
                    "ON a.owner_kind='customer' AND a.owner_id = CAST(c.customer_id AS text) "
                    "WHERE c.handle = :h AND a.kind = 'checking' AND a.status = 'active'"
                ),
                {"h": ref[1:].lower()},
            )
        ).first()
    elif ref.isdigit():
        row = (
            await conn.execute(
                text("SELECT account_id FROM accounts WHERE number = :n"), {"n": ref}
            )
        ).first()
    else:
        try:
            row = (
                await conn.execute(
                    text("SELECT account_id FROM accounts WHERE account_id = :a"),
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


@dataclass
class TransferResult:
    journal_id: UUID
    created: bool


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
                    "SELECT account_id, status, currency, daily_out_limit, owner_kind FROM accounts "
                    "WHERE account_id = ANY(:ids)"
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
    if src[3] is not None and await spent_today(conn, from_account) + amount > src[3]:
        raise HTTPException(429, "daily outgoing limit reached")
    try:
        jid, created = await post_journal(
            conn,
            kind=kind,
            idempotency_key=idempotency_key,
            legs=[Leg(from_account, -amount), Leg(to_account, amount)],
            memo=memo,
        )
    except InsufficientFunds as e:
        raise HTTPException(400, "insufficient funds") from e
    except LedgerError as e:
        raise HTTPException(400, str(e)) from e
    if created:
        await audit(
            conn,
            actor_kind="customer",
            actor_id=str(actor),
            action=f"{kind}.posted",
            target=str(jid),
            detail={"from": str(from_account), "to": str(to_account), "amount": str(amount)},
        )
    if created:
        from app.services import rails

        await rails.notify_partner_if_settlement(conn, to_account, jid, amount, memo, str(actor))
    return TransferResult(jid, created)


async def history(
    conn: AsyncConnection, account_id: UUID, limit: int = 100, before: int | None = None
):
    rows = (
        await conn.execute(
            text(
                "SELECT p.posting_id, j.created_ts, j.kind, j.memo, p.amount, "
                "(SELECT string_agg(COALESCE(c.handle, o.name, a2.kind), ', ') FROM postings p2 "
                "  JOIN accounts a2 ON a2.account_id = p2.account_id "
                "  LEFT JOIN customers c ON a2.owner_kind='customer' AND a2.owner_id = CAST(c.customer_id AS text) "
                "  LEFT JOIN orgs o ON a2.owner_kind='org' AND a2.owner_id = CAST(o.org_id AS text) "
                "  WHERE p2.journal_id = j.journal_id AND p2.account_id <> p.account_id) "
                "FROM postings p JOIN journals j USING (journal_id) "
                "WHERE p.account_id = :a AND (CAST(:b AS bigint) IS NULL OR p.posting_id < :b) "
                "ORDER BY p.posting_id DESC LIMIT :l"
            ),
            {"a": account_id, "l": min(limit, 200), "b": before},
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
        }
        for r in rows
    ]


async def balance_at(conn: AsyncConnection, account_id: UUID, ts: datetime) -> Decimal:
    return (
        await conn.execute(
            text(
                "SELECT COALESCE(SUM(p.amount),0) FROM postings p JOIN journals j USING (journal_id) "
                "WHERE p.account_id = :a AND j.created_ts < :t"
            ),
            {"a": account_id, "t": ts},
        )
    ).scalar_one()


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


async def consume_step_up(conn, customer, challenge_id: str, code: str) -> tuple[str, dict]:
    from app.services import twofa

    v = await twofa.verify(
        conn, challenge_id, code, purposes=twofa.STEP_UP, customer_id=customer.customer_id
    )
    return v.purpose, v.payload


def new_idem(customer_id: UUID, client_key: str | None) -> str:
    return f"api:{customer_id}:{client_key}" if client_key else f"api:{customer_id}:{uuid4()}"


def utcnow() -> datetime:
    return datetime.now(UTC)
