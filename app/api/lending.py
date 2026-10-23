from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, current_customer, get_conn, require_page
from app.services import lending as svc

router = APIRouter(prefix="/api/loans", tags=["lending"])
_page = [Depends(require_page("loans"))]  # routes on a page admins can switch off


@router.get("/products")
async def products(conn: AsyncConnection = Depends(get_conn)) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT product_id, name, apr, min_amount, max_amount, min_term, max_term, "
                "origination_fee_pct, late_fee, min_score, collateral_kind, max_ltv "
                "FROM loan_products WHERE active ORDER BY apr DESC"
            )
        )
    ).all()
    return [
        {
            "product_id": str(r[0]),
            "name": r[1],
            "apr": str(r[2]),
            "min_amount": str(r[3]),
            "max_amount": str(r[4]),
            "min_term": r[5],
            "max_term": r[6],
            "origination_fee_pct": str(r[7]),
            "late_fee": str(r[8]),
            "min_score": r[9],
            "collateral_kind": r[10],
            "max_ltv": None if r[11] is None else str(r[11]),
        }
        for r in rows
    ]


@router.get("/score", dependencies=_page)
async def score(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    return {"score": await svc.credit_score(conn, customer.customer_id)}


class Apply(BaseModel):
    product_id: UUID
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    term_months: int = Field(ge=1, le=60)
    deposit_account: UUID
    repay_account: UUID
    consent_id: UUID | None = None  # TSE-secured products: an affirmed collateral consent


@router.post("", dependencies=_page)
async def apply(
    body: Apply,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.apply(
        conn,
        customer,
        product_id=body.product_id,
        amount=body.amount,
        term=body.term_months,
        deposit_account=body.deposit_account,
        repay_account=body.repay_account,
        consent_id=body.consent_id,
    )


@router.get("", dependencies=_page)
async def my_loans(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT l.loan_id, p.name, l.principal, l.apr, l.term_months, l.status, l.created_ts, "
                "COALESCE(-b.balance, 0), l.collateral_kind, l.consent_id, l.ltv_at_origination, "
                "l.collateral_value_at_origination, l.margin_state, l.obligation_synced_ts "
                "FROM loans l JOIN loan_products p USING (product_id) "
                "LEFT JOIN account_balances b ON b.account_id = l.loan_account "
                "WHERE l.customer_id=:c ORDER BY l.created_ts DESC"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {
            "loan_id": str(r[0]),
            "product": r[1],
            "principal": str(r[2]),
            "apr": str(r[3]),
            "term_months": r[4],
            "status": r[5],
            "created": r[6].isoformat(),
            "outstanding": str(r[7]),
            **(
                {
                    "collateral_kind": "tse",
                    "consent_id": str(r[9]) if r[9] else None,
                    "ltv_at_origination": None if r[10] is None else str(r[10]),
                    "collateral_value": None if r[11] is None else str(r[11]),
                    # What the Exchange answered on the last obligation sync (margin ratio, call).
                    "margin": r[12],
                    "margin_as_of": r[13].isoformat() if r[13] else None,
                }
                if r[8] == "tse"
                else {}
            ),
        }
        for r in rows
    ]


@router.get("/{loan_id}", dependencies=_page)
async def loan_detail(
    loan_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    own = (
        await conn.execute(
            text("SELECT 1 FROM loans WHERE loan_id=:l AND customer_id=:c"),
            {"l": loan_id, "c": customer.customer_id},
        )
    ).first()
    if not own:
        raise HTTPException(404, "loan not found")
    rows = (
        await conn.execute(
            text(
                "SELECT n, due_date, principal, interest, paid_ts FROM loan_schedule WHERE loan_id=:l "
                "ORDER BY n"
            ),
            {"l": loan_id},
        )
    ).all()
    quote = None
    if any(r[4] is None for r in rows):
        qt = await svc.payoff_quote(conn, loan_id)
        quote = {k: str(v) for k, v in qt.items()}
    return {
        "schedule": [
            {
                "n": r[0],
                "due": str(r[1]),
                "principal": str(r[2]),
                "interest": str(r[3]),
                "paid": r[4].isoformat() if r[4] else None,
            }
            for r in rows
        ],
        "payoff": quote,
    }


@router.post("/{loan_id}/payoff", dependencies=_page)
async def payoff(
    loan_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.payoff(conn, customer, loan_id)
