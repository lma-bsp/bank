"""Customer withdrawals and the signed partner API used by the Exchange adapter."""

import json
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import ratelimit
from app.auth import Customer, current_customer, get_conn
from app.config import settings
from app.security import verify_signature
from app.services import accounts as accts
from app.services import dc_treasury as dc
from app.services import rails

router = APIRouter(tags=["rails"])


@router.get("/api/rails")
async def list_rails() -> list[str]:
    return rails.enabled_rails()


class WithdrawIn(BaseModel):
    account_id: UUID
    rail: str
    destination: str = Field(default="", max_length=120)  # ignored for linked-account rails
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)


@router.post("/api/withdrawals")
async def withdraw(
    body: WithdrawIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
):
    await accts.require(conn, customer.customer_id, body.account_id, "pay")
    rail = rails.get_rail(body.rail)
    destination = body.destination
    if getattr(rail, "uses_linked_minecraft", False):
        # Payouts go only to the customer's own verified Minecraft account, never to a
        # destination the client names.
        link = await dc.linked_uuid(conn, customer.customer_id)
        if link is None:
            raise HTTPException(409, "link your Minecraft account first (Security tab)")
        wait = dc.cooldown_remaining(link[1])
        if wait.total_seconds() > 0:
            hours = int(wait.total_seconds() // 3600) + 1
            raise HTTPException(403, f"newly linked accounts can be paid out in about {hours}h")
        destination = link[0]
    payload = {
        "account_id": str(body.account_id),
        "rail": body.rail,
        "destination": destination,
        "amount": str(body.amount),
        "withdrawal_id": str(uuid4()),
    }
    if accts.needs_step_up(body.amount):
        to = (
            "your linked Minecraft account"
            if getattr(rail, "uses_linked_minecraft", False)
            else destination
        )
        cid = await accts.start_step_up(
            conn,
            customer,
            "withdrawal",
            payload,
            f"a withdrawal of {body.amount} {settings.currency} via {body.rail} to {to}",
        )
        return JSONResponse(
            {"status": "step_up_required", "challenge_id": str(cid)}, status_code=202
        )
    return await rails.execute_withdrawal(conn, customer.customer_id, payload)


@router.get("/api/withdrawals")
async def my_withdrawals(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT withdrawal_id, rail, destination, amount, status, created_ts FROM withdrawals "
                "WHERE customer_id=:c ORDER BY created_ts DESC LIMIT 50"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {
            "withdrawal_id": str(r[0]),
            "rail": r[1],
            "destination": r[2],
            "amount": str(r[3]),
            "status": r[4],
            "created": r[5].isoformat(),
        }
        for r in rows
    ]


# --- partner API ---------------------------------------------------------------------------


async def partner(request: Request, conn: AsyncConnection = Depends(get_conn)):
    """HMAC auth: X-Rail-Client, X-Rail-Timestamp, X-Rail-Signature over `timestamp.body`
    (GET requests sign the raw query string)."""
    cid = request.headers.get("x-rail-client", "")
    row = (
        await conn.execute(
            text("SELECT secret, account_id, enabled FROM rail_clients WHERE client_id=:c"),
            {"c": cid},
        )
    ).first()
    body = await request.body() if request.method != "GET" else request.url.query.encode()
    ok = (
        row is not None
        and row[2]
        and verify_signature(
            row[0],
            body,
            request.headers.get("x-rail-timestamp", ""),
            request.headers.get("x-rail-signature", ""),
        )
    )
    if not ok:
        raise HTTPException(401, "bad signature")
    ratelimit.hit(f"rail:{cid}", limit=300)
    return {"client_id": cid, "account_id": row[1]}


@router.get("/rail/v1/balance")
async def rail_balance(
    p: dict = Depends(partner), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    b = (
        await conn.execute(
            text("SELECT balance FROM account_balances WHERE account_id=:a"), {"a": p["account_id"]}
        )
    ).scalar() or Decimal(0)
    return {"balance": str(b), "currency": "BCR"}


@router.get("/rail/v1/transactions")
async def rail_transactions(
    after: int = 0,
    limit: int = 100,
    p: dict = Depends(partner),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    rows = (
        await conn.execute(
            text(
                "SELECT p.posting_id, p.amount, j.memo, j.kind, j.created_ts, j.journal_id, "
                "(SELECT string_agg(COALESCE(c.handle, a2.number, a2.kind), ',') FROM postings p2 "
                " JOIN accounts a2 ON a2.account_id = p2.account_id "
                " LEFT JOIN customers c ON a2.owner_kind='customer' AND a2.owner_id = CAST(c.customer_id AS text) "
                " WHERE p2.journal_id = j.journal_id AND p2.account_id <> p.account_id) "
                "FROM postings p JOIN journals j USING (journal_id) "
                "WHERE p.account_id=:a AND p.posting_id > :after ORDER BY p.posting_id LIMIT :l"
            ),
            {"a": p["account_id"], "after": after, "l": min(limit, 500)},
        )
    ).all()
    items = [
        {
            "id": r[0],
            "amount": str(r[1]),
            "memo": r[2],
            "kind": r[3],
            "ts": r[4].isoformat(),
            "journal_id": str(r[5]),
            "counterparty": r[6],
        }
        for r in rows
    ]
    return {"items": items, "next": items[-1]["id"] if items else after}


class PayoutIn(BaseModel):
    destination: str = Field(min_length=1, max_length=64)
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    idempotency_key: str = Field(min_length=8, max_length=80)
    note: str | None = Field(default=None, max_length=80)


@router.post("/rail/v1/payouts")
async def rail_payout(
    body: PayoutIn, p: dict = Depends(partner), conn: AsyncConnection = Depends(get_conn)
):
    prior = (
        await conn.execute(
            text("SELECT response FROM partner_payouts WHERE client_id=:c AND idem_key=:k"),
            {"c": p["client_id"], "k": body.idempotency_key},
        )
    ).scalar()
    if prior:
        return {**prior, "replayed": True}
    dest = await accts.resolve_destination(conn, body.destination)
    r = await accts.transfer(
        conn,
        actor=UUID(int=0),
        from_account=p["account_id"],
        to_account=dest,
        amount=body.amount,
        memo=body.note or f"payout from {p['client_id']}",
        idempotency_key=f"rail:{p['client_id']}:{body.idempotency_key}",
        kind="payment",
        check_access=False,
    )
    resp = {"status": "posted", "journal_id": str(r.journal_id)}
    await conn.execute(
        text(
            "INSERT INTO partner_payouts (client_id, idem_key, response) VALUES (:c,:k,CAST(:r AS jsonb)) "
            "ON CONFLICT DO NOTHING"
        ),
        {"c": p["client_id"], "k": body.idempotency_key, "r": json.dumps(resp)},
    )
    return resp


# --- Minecraft account link (DC Treasury) --------------------------------------------------


@router.get("/api/minecraft/link")
async def link_status(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    link = await dc.linked_uuid(conn, customer.customer_id)
    if link:
        name = (
            await conn.execute(
                text("SELECT mc_username FROM minecraft_links WHERE customer_id=:c"),
                {"c": customer.customer_id},
            )
        ).scalar()
        wait = dc.cooldown_remaining(link[1])
        return {
            "linked": True,
            "username": name,
            "uuid": link[0],
            "payout_ready": wait.total_seconds() <= 0,
            "payout_wait_hours": round(wait.total_seconds() / 3600, 1),
        }
    pending = (
        await conn.execute(
            text(
                "SELECT amount, expires_ts FROM minecraft_link_challenges WHERE customer_id=:c "
                "AND status='pending' AND expires_ts > now()"
            ),
            {"c": customer.customer_id},
        )
    ).first()
    return {
        "linked": False,
        "enabled": "dc_treasury" in rails.enabled_rails(),
        "pending": dc._challenge(pending[0], pending[1]) if pending else None,
    }


@router.post("/api/minecraft/link")
async def link_start(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    if "dc_treasury" not in rails.enabled_rails():
        raise HTTPException(409, "DC Treasury is not connected yet")
    return await dc.start_link(conn, customer)


@router.post("/api/minecraft/unlink")
async def link_remove(
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
):
    """Always confirmed with a code DM'd on Discord; the unlink runs at /api/step-up/confirm."""
    if not (
        await conn.execute(
            text("SELECT 1 FROM minecraft_links WHERE customer_id=:c"), {"c": customer.customer_id}
        )
    ).first():
        raise HTTPException(409, "no Minecraft account linked")
    cid = await accts.start_step_up(
        conn, customer, "minecraft_unlink", {}, "unlinking your Minecraft account from the bank"
    )
    return JSONResponse({"status": "step_up_required", "challenge_id": cid}, status_code=202)
