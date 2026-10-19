from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, current_customer, get_conn, require_page
from app.services import cards as svc

router = APIRouter(
    prefix="/api/cards", tags=["cards"], dependencies=[Depends(require_page("cards"))]
)
Opt = Field(default=None, gt=0, max_digits=16, decimal_places=4)


class CardIn(BaseModel):
    account_id: UUID
    label: str = Field(default="", max_length=40)
    per_txn_limit: Decimal | None = Opt
    daily_limit: Decimal | None = Opt


@router.post("")
async def issue(
    body: CardIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.issue_card(
        conn, customer, body.account_id, body.label, body.per_txn_limit, body.daily_limit
    )


@router.get("")
async def list_cards(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT card_id, account_id, label, last4, exp_month, exp_year, status, "
                "per_txn_limit, daily_limit FROM cards WHERE customer_id=:c AND status<>'closed' "
                "ORDER BY created_ts DESC"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {
            "card_id": str(r[0]),
            "account_id": str(r[1]),
            "label": r[2],
            "last4": r[3],
            "exp": f"{r[4]:02d}/{r[5]}",
            "status": r[6],
            "per_txn_limit": str(r[7]) if r[7] is not None else None,
            "daily_limit": str(r[8]) if r[8] is not None else None,
        }
        for r in rows
    ]


class CardPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|frozen|closed)$")
    per_txn_limit: Decimal | None = Opt
    daily_limit: Decimal | None = Opt


@router.patch("/{card_id}")
async def patch_card(
    card_id: UUID,
    body: CardPatch,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    cur = (
        await conn.execute(
            text("SELECT status FROM cards WHERE card_id=:i AND customer_id=:c FOR UPDATE"),
            {"i": card_id, "c": customer.customer_id},
        )
    ).first()
    if cur is None:
        raise HTTPException(404, "card not found")
    if cur[0] == "closed":
        raise HTTPException(409, "card is closed")
    sets, params = [], {"i": card_id}
    if body.status:
        sets.append("status=:s, cvv_failures=0")
        params["s"] = body.status
    for f in ("per_txn_limit", "daily_limit"):
        if f in body.model_fields_set:
            sets.append(f"{f}=:{f}")
            params[f] = getattr(body, f)
    if sets:
        await conn.execute(text(f"UPDATE cards SET {', '.join(sets)} WHERE card_id=:i"), params)
    return {"ok": True}
