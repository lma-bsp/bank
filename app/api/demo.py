"""Dev-only endpoints backing the low-fi UI. No auth: mounted only when environment == dev."""

from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.db import engine
from app.services.ledger import InsufficientFunds, LedgerError, Leg, post_journal

router = APIRouter(prefix="/api")


class Signup(BaseModel):
    name: str = Field(min_length=1, max_length=40)


class Money(BaseModel):
    account_id: UUID
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)


class Transfer(BaseModel):
    from_account: UUID
    to_account: UUID
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    memo: str | None = Field(default=None, max_length=80)


async def _system_account(conn, kind: str) -> UUID:
    row = (
        await conn.execute(
            text("SELECT account_id FROM accounts WHERE owner_kind='system' AND kind=:k"),
            {"k": kind},
        )
    ).first()
    if row:
        return row[0]
    return (
        await conn.execute(
            text(
                "INSERT INTO accounts (owner_kind, kind, allow_negative) "
                "VALUES ('system', :k, TRUE) RETURNING account_id"
            ),
            {"k": kind},
        )
    ).scalar_one()


@router.post("/signup")
async def signup(body: Signup) -> dict:
    name = body.name.strip()
    async with engine.begin() as conn:
        # one advisory lock per name so double-clicks cannot create duplicates
        await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:n))"), {"n": name})
        rows = (
            await conn.execute(
                text(
                    "SELECT account_id, kind FROM accounts "
                    "WHERE owner_kind='customer' AND owner_id=:n"
                ),
                {"n": name},
            )
        ).all()
        if not rows:
            for kind in ("checking", "savings"):
                await conn.execute(
                    text(
                        "INSERT INTO accounts (owner_kind, owner_id, kind) "
                        "VALUES ('customer', :n, :k)"
                    ),
                    {"n": name, "k": kind},
                )
    return await accounts_for(name)


@router.get("/accounts")
async def accounts_for(owner: str) -> dict:
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT a.account_id, a.kind, COALESCE(b.balance,0) FROM accounts a "
                    "LEFT JOIN account_balances b USING (account_id) "
                    "WHERE a.owner_kind='customer' AND a.owner_id=:o ORDER BY a.kind"
                ),
                {"o": owner},
            )
        ).all()
    return {
        "owner": owner,
        "accounts": [{"account_id": str(r[0]), "kind": r[1], "balance": str(r[2])} for r in rows],
    }


@router.get("/directory")
async def directory() -> list[dict]:
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT account_id, owner_id, kind FROM accounts "
                    "WHERE owner_kind='customer' AND kind='checking' ORDER BY owner_id"
                )
            )
        ).all()
    return [{"account_id": str(r[0]), "owner": r[1], "kind": r[2]} for r in rows]


@router.post("/deposit")
async def deposit(body: Money) -> dict:
    """Mock rail: money appears from the clearing_inbound system account."""
    async with engine.begin() as conn:
        src = await _system_account(conn, "clearing_inbound")
        try:
            await post_journal(
                conn,
                kind="deposit",
                idempotency_key=f"demo:dep:{uuid4()}",
                legs=[Leg(src, -body.amount), Leg(body.account_id, body.amount)],
                memo="mock deposit",
            )
        except LedgerError as e:
            raise HTTPException(400, str(e)) from e
    return {"ok": True}


@router.post("/withdraw")
async def withdraw(body: Money) -> dict:
    async with engine.begin() as conn:
        dst = await _system_account(conn, "clearing_outbound")
        try:
            await post_journal(
                conn,
                kind="withdrawal",
                idempotency_key=f"demo:wd:{uuid4()}",
                legs=[Leg(body.account_id, -body.amount), Leg(dst, body.amount)],
                memo="mock withdrawal",
            )
        except InsufficientFunds as e:
            raise HTTPException(400, "insufficient funds") from e
        except LedgerError as e:
            raise HTTPException(400, str(e)) from e
    return {"ok": True}


@router.post("/transfer")
async def transfer(body: Transfer) -> dict:
    if body.from_account == body.to_account:
        raise HTTPException(400, "same account")
    async with engine.begin() as conn:
        try:
            await post_journal(
                conn,
                kind="transfer",
                idempotency_key=f"demo:xfer:{uuid4()}",
                legs=[Leg(body.from_account, -body.amount), Leg(body.to_account, body.amount)],
                memo=body.memo,
            )
        except InsufficientFunds as e:
            raise HTTPException(400, "insufficient funds") from e
        except LedgerError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # unknown destination violates the FK
            if "foreign key" in str(e).lower():
                raise HTTPException(404, "unknown account") from e
            raise
    return {"ok": True}


@router.get("/accounts/{account_id}/history")
async def history(account_id: UUID) -> list[dict]:
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT j.created_ts, j.kind, j.memo, p.amount, "
                    "(SELECT string_agg(COALESCE(a2.owner_id, a2.kind), ', ') FROM postings p2 "
                    " JOIN accounts a2 ON a2.account_id = p2.account_id "
                    " WHERE p2.journal_id = j.journal_id AND p2.account_id <> p.account_id) "
                    "FROM postings p JOIN journals j USING (journal_id) "
                    "WHERE p.account_id = :a ORDER BY p.posting_id DESC LIMIT 50"
                ),
                {"a": account_id},
            )
        ).all()
    return [
        {"ts": r[0].isoformat(), "kind": r[1], "memo": r[2], "amount": str(r[3]), "other": r[4]}
        for r in rows
    ]
