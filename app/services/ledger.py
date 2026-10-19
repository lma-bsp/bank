"""Double-entry ledger. The only code allowed to write postings or balances."""

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


class LedgerError(Exception):
    pass


class InsufficientFunds(LedgerError):
    pass


@dataclass(frozen=True)
class Leg:
    account_id: UUID
    amount: Decimal  # positive credits the account, negative debits it


async def post_journal(
    conn: AsyncConnection,
    *,
    kind: str,
    idempotency_key: str,
    legs: list[Leg],
    memo: str | None = None,
    reverses: UUID | None = None,
    allow_overdraw: bool = False,
) -> tuple[UUID, bool]:
    """Post a balanced journal atomically (savepoint), so a rejected journal leaves no trace
    even if the caller catches the error and commits.

    Returns (journal_id, created). A repeated idempotency_key returns the original journal
    with created=False and writes nothing.
    """
    async with conn.begin_nested():
        return await _post_journal(
            conn,
            kind=kind,
            idempotency_key=idempotency_key,
            legs=legs,
            memo=memo,
            reverses=reverses,
            allow_overdraw=allow_overdraw,
        )


async def _post_journal(
    conn: AsyncConnection,
    *,
    kind: str,
    idempotency_key: str,
    legs: list[Leg],
    memo: str | None = None,
    reverses: UUID | None = None,
    allow_overdraw: bool = False,
) -> tuple[UUID, bool]:
    if len(legs) < 2:
        raise LedgerError("a journal needs at least two legs")
    if sum((leg.amount for leg in legs), Decimal(0)) != 0:
        raise LedgerError("journal does not sum to zero")
    if any(leg.amount == 0 for leg in legs):
        raise LedgerError("zero-amount leg")

    row = (
        await conn.execute(
            text(
                "INSERT INTO journals (kind, idempotency_key, memo, reverses) "
                "VALUES (:kind, :key, :memo, :rev) "
                "ON CONFLICT (idempotency_key) DO NOTHING RETURNING journal_id"
            ),
            {"kind": kind, "key": idempotency_key, "memo": memo, "rev": reverses},
        )
    ).first()
    if row is None:
        existing = (
            await conn.execute(
                text("SELECT journal_id FROM journals WHERE idempotency_key = :key"),
                {"key": idempotency_key},
            )
        ).scalar_one()
        return existing, False
    journal_id: UUID = row[0]

    # Net per account, locked in a stable order so concurrent journals cannot deadlock.
    net: dict[UUID, Decimal] = {}
    for leg in legs:
        net[leg.account_id] = net.get(leg.account_id, Decimal(0)) + leg.amount

    for account_id in sorted(net, key=str):
        await conn.execute(
            text(
                "INSERT INTO account_balances (account_id) VALUES (:a) "
                "ON CONFLICT (account_id) DO NOTHING"
            ),
            {"a": account_id},
        )
        bal = (
            await conn.execute(
                text(
                    "SELECT b.balance - b.held + a.overdraft_limit, a.allow_negative, a.status "
                    "FROM account_balances b JOIN accounts a USING (account_id) "
                    "WHERE b.account_id = :a FOR UPDATE OF b"
                ),
                {"a": account_id},
            )
        ).one()
        available, allow_negative, status = bal
        if status != "active":
            raise LedgerError(f"account {account_id} is {status}")
        if (
            net[account_id] < 0
            and not allow_negative
            and not allow_overdraw
            and available + net[account_id] < 0
        ):
            raise InsufficientFunds(f"account {account_id} would overdraw")
        await conn.execute(
            text(
                "UPDATE account_balances SET balance = balance + :d, updated_ts = now() "
                "WHERE account_id = :a"
            ),
            {"d": net[account_id], "a": account_id},
        )

    for leg in legs:
        await conn.execute(
            text("INSERT INTO postings (journal_id, account_id, amount) VALUES (:j, :a, :m)"),
            {"j": journal_id, "a": leg.account_id, "m": leg.amount},
        )
    return journal_id, True


async def reverse_journal(
    conn: AsyncConnection, journal_id: UUID, *, idempotency_key: str, memo: str | None = None
) -> tuple[UUID, bool]:
    rows = (
        await conn.execute(
            text("SELECT account_id, amount FROM postings WHERE journal_id = :j"),
            {"j": journal_id},
        )
    ).all()
    if not rows:
        raise LedgerError("unknown journal")
    # A retry with the same key replays; a second reversal under a different key (an admin
    # reversing a journal that a failed withdrawal already reversed) would create money.
    same = (
        await conn.execute(
            text("SELECT journal_id FROM journals WHERE idempotency_key = :k"),
            {"k": idempotency_key},
        )
    ).first()
    if same:
        return same[0], False
    prior = (
        await conn.execute(
            text("SELECT journal_id FROM journals WHERE reverses = :j"), {"j": journal_id}
        )
    ).first()
    if prior:
        raise LedgerError(f"journal {journal_id} was already reversed by {prior[0]}")
    return await post_journal(
        conn,
        kind="reversal",
        idempotency_key=idempotency_key,
        legs=[Leg(r[0], -r[1]) for r in rows],
        memo=memo,
        reverses=journal_id,
    )


async def reconcile(conn: AsyncConnection) -> list[tuple[UUID, Decimal, Decimal]]:
    """Return (account_id, projected, actual) for every account whose cached balance drifted."""
    rows = (
        await conn.execute(
            text(
                "SELECT b.account_id, b.balance, COALESCE(SUM(p.amount), 0) "
                "FROM account_balances b LEFT JOIN postings p USING (account_id) "
                "GROUP BY b.account_id, b.balance "
                "HAVING b.balance <> COALESCE(SUM(p.amount), 0)"
            )
        )
    ).all()
    return [(r[0], r[1], r[2]) for r in rows]


async def place_hold(conn: AsyncConnection, account_id: UUID, amount: Decimal) -> None:
    """Reserve funds (card authorization). Fails if the available balance cannot cover it."""
    row = (
        await conn.execute(
            text(
                "SELECT b.balance - b.held + a.overdraft_limit, a.allow_negative "
                "FROM account_balances b JOIN accounts a USING (account_id) "
                "WHERE b.account_id = :a FOR UPDATE OF b"
            ),
            {"a": account_id},
        )
    ).first()
    if row is None or (not row[1] and row[0] < amount):
        raise InsufficientFunds(f"account {account_id} cannot cover hold")
    await conn.execute(
        text("UPDATE account_balances SET held = held + :d WHERE account_id = :a"),
        {"d": amount, "a": account_id},
    )


async def release_hold(conn: AsyncConnection, account_id: UUID, amount: Decimal) -> None:
    await conn.execute(
        text("UPDATE account_balances SET held = GREATEST(held - :d, 0) WHERE account_id = :a"),
        {"d": amount, "a": account_id},
    )
