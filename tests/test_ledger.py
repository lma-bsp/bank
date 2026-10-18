import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.services.ledger import (
    InsufficientFunds,
    LedgerError,
    Leg,
    post_journal,
    reconcile,
    reverse_journal,
)


async def mk(conn, kind="checking", allow_negative=False):
    return (
        await conn.execute(
            text(
                "INSERT INTO accounts (owner_kind, kind, allow_negative) "
                "VALUES ('customer', :k, :n) RETURNING account_id"
            ),
            {"k": kind, "n": allow_negative},
        )
    ).scalar_one()


async def fund(conn, acct, amount):
    src = await mk(conn, "clearing_inbound", allow_negative=True)
    await post_journal(
        conn,
        kind="deposit",
        idempotency_key=f"t:{uuid4()}",
        legs=[Leg(src, -Decimal(amount)), Leg(acct, Decimal(amount))],
    )


async def bal(conn, acct):
    return (
        await conn.execute(
            text("SELECT balance FROM account_balances WHERE account_id=:a"), {"a": acct}
        )
    ).scalar_one()


async def test_transfer_and_idempotency(conn):
    a, b = await mk(conn), await mk(conn)
    await fund(conn, a, 100)
    key = f"t:{uuid4()}"
    legs = [Leg(a, Decimal(-30)), Leg(b, Decimal(30))]
    j1, c1 = await post_journal(conn, kind="transfer", idempotency_key=key, legs=legs)
    j2, c2 = await post_journal(conn, kind="transfer", idempotency_key=key, legs=legs)
    assert (j1, c1, c2) == (j2, True, False)
    assert await bal(conn, a) == 70 and await bal(conn, b) == 30


async def test_overdraft_rejected(conn):
    a, b = await mk(conn), await mk(conn)
    await fund(conn, a, 10)
    with pytest.raises(InsufficientFunds):
        await post_journal(
            conn,
            kind="transfer",
            idempotency_key=f"t:{uuid4()}",
            legs=[Leg(a, Decimal(-11)), Leg(b, Decimal(11))],
        )


async def test_unbalanced_rejected(conn):
    a, b = await mk(conn), await mk(conn, allow_negative=True)
    with pytest.raises(LedgerError):
        await post_journal(
            conn,
            kind="x",
            idempotency_key=f"t:{uuid4()}",
            legs=[Leg(a, Decimal(5)), Leg(b, Decimal(-4))],
        )


async def test_db_rejects_unbalanced_even_if_service_bypassed(engine):
    async with engine.connect() as c:
        a = await mk(c)
        j = (
            await c.execute(
                text(
                    "INSERT INTO journals (kind, idempotency_key) "
                    "VALUES ('x', :k) RETURNING journal_id"
                ),
                {"k": f"t:{uuid4()}"},
            )
        ).scalar_one()
        await c.execute(
            text("INSERT INTO postings (journal_id, account_id, amount) VALUES (:j,:a,5)"),
            {"j": j, "a": a},
        )
        with pytest.raises(Exception, match="does not balance"):
            await c.commit()


async def test_append_only(conn):
    a = await mk(conn)
    await fund(conn, a, 5)
    with pytest.raises(Exception, match="append-only"):
        await conn.execute(text("DELETE FROM postings WHERE account_id = :a"), {"a": a})


async def test_reversal_and_reconcile(conn):
    a, b = await mk(conn), await mk(conn)
    await fund(conn, a, 50)
    j, _ = await post_journal(
        conn,
        kind="transfer",
        idempotency_key=f"t:{uuid4()}",
        legs=[Leg(a, Decimal(-20)), Leg(b, Decimal(20))],
    )
    await reverse_journal(conn, j, idempotency_key=f"r:{j}")
    assert await bal(conn, a) == 50 and await bal(conn, b) == 0
    assert [d for d in await reconcile(conn) if d[0] in (a, b)] == []


async def test_concurrent_transfers_never_overdraw(engine):
    async with engine.begin() as c:
        a, b = await mk(c), await mk(c)
        await fund(c, a, 100)

    async def one(i):
        async with engine.begin() as c:
            try:
                await post_journal(
                    c,
                    kind="transfer",
                    idempotency_key=f"t:{uuid4()}",
                    legs=[Leg(a, Decimal(-30)), Leg(b, Decimal(30))],
                )
                return True
            except InsufficientFunds:
                return False

    results = await asyncio.gather(*(one(i) for i in range(8)))
    assert sum(results) == 3
    async with engine.connect() as c:
        assert await bal(c, a) == 10 and await bal(c, b) == 90
