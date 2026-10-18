from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, get_conn, require_admin
from app.config import settings
from app.security import new_token
from app.services import accounts as accts
from app.services import lending, rails, webhooks
from app.services.audit import audit
from app.services.ledger import reverse_journal

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/summary")
async def summary(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    one = lambda r: str(r.scalar() or 0)  # noqa: E731
    return {
        "customer_balances": one(
            await conn.execute(
                text(
                    "SELECT SUM(b.balance) FROM account_balances b JOIN accounts a USING (account_id) "
                    "WHERE a.owner_kind IN ('customer','org','partner')"
                )
            )
        ),
        "loans_outstanding": one(
            await conn.execute(
                text(
                    "SELECT -SUM(b.balance) FROM account_balances b JOIN accounts a USING (account_id) "
                    "WHERE a.owner_kind='loan'"
                )
            )
        ),
        "net_deposited": one(
            await conn.execute(
                text(
                    "SELECT -SUM(b.balance) FROM account_balances b JOIN accounts a USING (account_id) "
                    "WHERE a.owner_kind='system' AND a.kind IN ('clearing_inbound','clearing_outbound')"
                )
            )
        ),
        "held_withdrawals": one(
            await conn.execute(text("SELECT count(*) FROM withdrawals WHERE status='held'"))
        ),
        "unmatched_deposits": one(
            await conn.execute(
                text("SELECT count(*) FROM rail_transactions WHERE status='unmatched'")
            )
        ),
        "pending_loans": one(
            await conn.execute(text("SELECT count(*) FROM loans WHERE status='pending'"))
        ),
        "drift": one(
            await conn.execute(
                text(
                    "SELECT count(*) FROM (SELECT b.account_id FROM account_balances b LEFT JOIN postings p "
                    "USING (account_id) GROUP BY b.account_id, b.balance "
                    "HAVING b.balance <> COALESCE(SUM(p.amount),0)) d"
                )
            )
        ),
    }


@router.get("/customers")
async def customers(
    q: str = "", _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT customer_id, handle, display_name, role, status, discord_id, created_ts "
                "FROM customers WHERE handle ILIKE :q OR display_name ILIKE :q ORDER BY created_ts DESC LIMIT 100"
            ),
            {"q": f"%{q}%"},
        )
    ).all()
    return [
        {
            "customer_id": str(r[0]),
            "handle": r[1],
            "display_name": r[2],
            "role": r[3],
            "status": r[4],
            "discord_id": r[5],
            "created": r[6].isoformat(),
        }
        for r in rows
    ]


class Status(BaseModel):
    status: str = Field(pattern="^(active|frozen|closed)$")


@router.post("/customers/{customer_id}/status")
async def customer_status(
    customer_id: UUID,
    body: Status,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if customer_id == admin.customer_id:
        raise HTTPException(400, "cannot change your own status")
    await conn.execute(
        text("UPDATE customers SET status=:s WHERE customer_id=:c"),
        {"s": body.status, "c": customer_id},
    )
    if body.status != "active":
        await conn.execute(text("DELETE FROM sessions WHERE customer_id=:c"), {"c": customer_id})
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="customer.status",
        target=str(customer_id),
        detail={"status": body.status},
    )
    return {"ok": True}


@router.post("/accounts/{account_id}/status")
async def account_status(
    account_id: UUID,
    body: Status,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await conn.execute(
        text("UPDATE accounts SET status=:s WHERE account_id=:a"),
        {"s": body.status, "a": account_id},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="account.status",
        target=str(account_id),
        detail={"status": body.status},
    )
    return {"ok": True}


class Limits(BaseModel):
    daily_out_limit: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=4)
    overdraft_limit: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=4)
    overdraft_apr: Decimal | None = Field(default=None, ge=0, le=1)
    interest_rate_apy: Decimal | None = Field(default=None, ge=0, le=1)


@router.post("/accounts/{account_id}/limits")
async def limits(
    account_id: UUID,
    body: Limits,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    changes = {k: v for k, v in body.model_dump().items() if k in body.model_fields_set}
    if not changes:
        raise HTTPException(400, "nothing to change")
    sets = ", ".join(f"{k}=:{k}" for k in changes)  # keys come from the model, not the client
    await conn.execute(
        text(f"UPDATE accounts SET {sets} WHERE account_id=:a"), {**changes, "a": account_id}
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="account.limits",
        target=str(account_id),
        detail={k: str(v) for k, v in changes.items()},
    )
    return {"ok": True}


@router.post("/journals/{journal_id}/reverse")
async def reverse(
    journal_id: UUID,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    jid, created = await reverse_journal(
        conn, journal_id, idempotency_key=f"admin-reverse:{journal_id}", memo="reversed by admin"
    )
    if created:
        await audit(
            conn,
            actor_kind="customer",
            actor_id=str(admin.customer_id),
            action="journal.reversed",
            target=str(journal_id),
        )
    return {"journal_id": str(jid), "created": created}


@router.get("/audit")
async def audit_log(
    limit: int = 100,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT ts, actor_kind, actor_id, action, target, detail FROM audit_log "
                "ORDER BY audit_id DESC LIMIT :l"
            ),
            {"l": min(limit, 500)},
        )
    ).all()
    return [
        {
            "ts": r[0].isoformat(),
            "actor_kind": r[1],
            "actor_id": r[2],
            "action": r[3],
            "target": r[4],
            "detail": r[5],
        }
        for r in rows
    ]


# --- lending -------------------------------------------------------------------------------


@router.get("/loans")
async def loans(
    status: str = "pending",
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT l.loan_id, c.handle, p.name, l.principal, l.term_months, l.score, l.status, "
                "l.created_ts FROM loans l JOIN customers c USING (customer_id) JOIN loan_products p "
                "USING (product_id) WHERE l.status=:s ORDER BY l.created_ts"
            ),
            {"s": status},
        )
    ).all()
    return [
        {
            "loan_id": str(r[0]),
            "customer": r[1],
            "product": r[2],
            "principal": str(r[3]),
            "term_months": r[4],
            "score": r[5],
            "status": r[6],
            "created": r[7].isoformat(),
        }
        for r in rows
    ]


class Decision(BaseModel):
    note: str | None = Field(default=None, max_length=200)


@router.post("/loans/{loan_id}/approve")
async def approve(
    loan_id: UUID,
    body: Decision,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await lending.disburse(conn, loan_id, decided_by=admin.customer_id, note=body.note)
    return {"status": "active"}


@router.post("/loans/{loan_id}/reject")
async def reject(
    loan_id: UUID,
    body: Decision,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await lending.reject(conn, loan_id, admin.customer_id, body.note)
    return {"status": "rejected"}


@router.post("/loans/{loan_id}/writeoff")
async def writeoff(
    loan_id: UUID,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await lending.write_off(conn, loan_id, admin.customer_id)


# --- rails ---------------------------------------------------------------------------------


@router.get("/withdrawals")
async def withdrawals(
    status: str = "held",
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT withdrawal_id, rail, destination, amount, status, error, created_ts FROM withdrawals "
                "WHERE status=:s ORDER BY created_ts"
            ),
            {"s": status},
        )
    ).all()
    return [
        {
            "withdrawal_id": str(r[0]),
            "rail": r[1],
            "destination": r[2],
            "amount": str(r[3]),
            "status": r[4],
            "error": r[5],
            "created": r[6].isoformat(),
        }
        for r in rows
    ]


class Resolve(BaseModel):
    outcome: str = Field(pattern="^(refund|completed)$")


@router.post("/withdrawals/{withdrawal_id}/resolve")
async def resolve_withdrawal(
    withdrawal_id: UUID,
    body: Resolve,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await rails.resolve_held(conn, withdrawal_id, body.outcome, admin.customer_id)


@router.get("/deposits/unmatched")
async def unmatched(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT rail, external_id, amount, reference, created_ts FROM rail_transactions "
                "WHERE status='unmatched' ORDER BY created_ts"
            )
        )
    ).all()
    return [
        {
            "rail": r[0],
            "external_id": r[1],
            "amount": str(r[2]),
            "reference": r[3],
            "created": r[4].isoformat(),
        }
        for r in rows
    ]


class ResolveDeposit(BaseModel):
    rail: str
    external_id: str
    destination: str


@router.post("/deposits/resolve")
async def resolve_deposit(
    body: ResolveDeposit,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return {
        "status": await rails.resolve_unmatched(
            conn, body.rail, body.external_id, body.destination, admin.customer_id
        )
    }


class RailClientIn(BaseModel):
    client_id: str = Field(pattern="^[a-z][a-z0-9_]{2,30}$")
    label: str = Field(default="", max_length=60)
    webhook_url: str | None = Field(default=None, max_length=300)


@router.post("/rail-clients")
async def create_rail_client(
    body: RailClientIn,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if (
        await conn.execute(
            text("SELECT 1 FROM rail_clients WHERE client_id=:c"), {"c": body.client_id}
        )
    ).first():
        raise HTTPException(409, "client exists")
    acct = await accts.open_account(
        conn,
        owner_kind="partner",
        owner_id=body.client_id,
        kind="settlement",
        nickname=body.label or body.client_id,
    )
    await conn.execute(
        text("UPDATE accounts SET daily_out_limit=NULL WHERE account_id=:a"), {"a": acct}
    )
    secret = "rcs_" + new_token(32)
    await conn.execute(
        text(
            "INSERT INTO rail_clients (client_id, secret, label, account_id) VALUES (:c,:s,:l,:a)"
        ),
        {"c": body.client_id, "s": secret, "l": body.label, "a": acct},
    )
    out = {
        "client_id": body.client_id,
        "secret": secret,
        "settlement_account_id": str(acct),
        "note": "secret shown once",
    }
    if body.webhook_url:
        try:
            out["webhook"] = await webhooks.register(
                conn, "rail_client", body.client_id, body.webhook_url
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="railclient.created",
        target=body.client_id,
    )
    return out


class MockDeposit(BaseModel):
    destination: str
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)


@router.post("/dev/mock-deposit")
async def mock_deposit(
    body: MockDeposit,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if settings.environment not in ("dev", "test") and not settings.dev_login:
        raise HTTPException(404, "not found")
    from uuid import uuid4

    return {
        "status": await rails.credit_deposit(
            conn,
            rail="mock",
            external_id=str(uuid4()),
            amount=body.amount,
            reference=body.destination,
        )
    }


@router.get("/dc/status")
async def dc_status(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    from app.services import dc_treasury as dc

    if "dc_treasury" not in rails.enabled_rails():
        return {
            "enabled": False,
            "note": "set BANK_DC_TOKEN and BANK_DC_ACCOUNT_ID, then restart api and worker",
        }
    rail = rails.get_rail("dc_treasury")
    out: dict = {"enabled": True, "healthy": await rail.health()}
    try:
        out["deposit_account_balance"] = str(await rail.get_balance())
    except dc.DcError as e:
        out["deposit_account_balance"] = f"error: {e.code}"
    out["watermark"] = (
        await conn.execute(text("SELECT cursor FROM rail_cursors WHERE rail='dc_treasury'"))
    ).scalar()
    out["credited_24h"] = str(
        (
            await conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount),0) FROM rail_transactions WHERE rail='dc_treasury' "
                    "AND status='credited' AND created_ts > now() - interval '24 hours'"
                )
            )
        ).scalar()
    )
    out["unmatched"] = (
        await conn.execute(
            text(
                "SELECT count(*) FROM rail_transactions WHERE rail='dc_treasury' AND status='unmatched'"
            )
        )
    ).scalar()
    out["links"] = (await conn.execute(text("SELECT count(*) FROM minecraft_links"))).scalar()
    return out
