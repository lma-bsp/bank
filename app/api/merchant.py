"""Merchant API (API-key auth, scope merchant:checkout) and the public pay pages."""

from decimal import Decimal
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import ratelimit
from app.auth import ApiPrincipal, Customer, client_ip, current_customer, get_conn, require_scope
from app.services import business as biz
from app.services import cards as svc
from app.services import webhooks

router = APIRouter(tags=["merchant"])
Amount = Field(gt=0, max_digits=16, decimal_places=4)
STATIC = Path(__file__).resolve().parent.parent / "static"


def merchant_org(p: ApiPrincipal) -> UUID:
    if p.owner_kind != "org":
        raise HTTPException(403, "key is not bound to an organization")
    return UUID(p.owner_id)


class CheckoutIn(BaseModel):
    amount: Decimal = Amount
    description: str | None = Field(default=None, max_length=200)
    reference: str | None = Field(default=None, max_length=80)
    success_url: str | None = Field(default=None, max_length=300)


@router.post("/merchant/v1/checkouts")
async def create_checkout(
    body: CheckoutIn,
    p: ApiPrincipal = Depends(require_scope("merchant:checkout")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    try:
        return await svc.create_checkout(
            conn,
            merchant_org(p),
            amount=body.amount,
            description=body.description,
            reference=body.reference,
            success_url=body.success_url,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/merchant/v1/checkouts/{token}")
async def get_checkout(
    token: str,
    p: ApiPrincipal = Depends(require_scope("merchant:checkout")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    row = (
        await conn.execute(
            text("SELECT status, amount, reference FROM checkouts WHERE token=:t AND org_id=:o"),
            {"t": token, "o": merchant_org(p)},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "checkout not found")
    return {"status": row[0], "amount": str(row[1]), "reference": row[2]}


class ChargeIn(BaseModel):
    card_number: str = Field(pattern=r"^\d{16}$")
    cvv: str = Field(pattern=r"^\d{3}$")
    exp_month: int = Field(ge=1, le=12)
    exp_year: int = Field(ge=2000, le=2100)
    amount: Decimal = Amount
    description: str | None = Field(default=None, max_length=120)
    capture: bool = False


@router.post("/merchant/v1/charges")
async def charge(
    body: ChargeIn,
    idempotency_key: str = Header(min_length=8, max_length=80),
    p: ApiPrincipal = Depends(require_scope("payments:write")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    org = merchant_org(p)
    a = await svc.authorize(
        conn,
        org_id=org,
        pan=body.card_number,
        cvv=body.cvv,
        exp_month=body.exp_month,
        exp_year=body.exp_year,
        amount=body.amount,
        idem_key=idempotency_key,
        description=body.description,
    )
    if body.capture and a["status"] == "authorized":
        return await svc.capture(conn, org_id=org, auth_id=UUID(a["auth_id"]), amount=None)
    return a


class CaptureIn(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=4)


@router.post("/merchant/v1/charges/{auth_id}/capture")
async def capture(
    auth_id: UUID,
    body: CaptureIn,
    p: ApiPrincipal = Depends(require_scope("payments:write")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.capture(conn, org_id=merchant_org(p), auth_id=auth_id, amount=body.amount)


@router.post("/merchant/v1/charges/{auth_id}/void")
async def void(
    auth_id: UUID,
    p: ApiPrincipal = Depends(require_scope("payments:write")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.void(conn, org_id=merchant_org(p), auth_id=auth_id)


@router.post("/merchant/v1/charges/{auth_id}/refund")
async def refund(
    auth_id: UUID,
    body: CaptureIn,
    idempotency_key: str = Header(min_length=8, max_length=80),
    p: ApiPrincipal = Depends(require_scope("payments:write")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.refund(
        conn, org_id=merchant_org(p), auth_id=auth_id, amount=body.amount, idem=idempotency_key
    )


class WebhookIn(BaseModel):
    org_id: UUID
    url: str = Field(max_length=300)


@router.post("/api/webhooks")
async def register_webhook(
    body: WebhookIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await biz.require_org_perm(conn, body.org_id, customer.customer_id, "manage")
    try:
        return await webhooks.register(conn, "org", str(body.org_id), body.url)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


# --- public pay page -----------------------------------------------------------------------


@router.get("/pay/{token}")
async def pay_page(token: str) -> FileResponse:
    return FileResponse(STATIC / "pay.html")


@router.get("/api/checkouts/{token}")
async def checkout_info(token: str, conn: AsyncConnection = Depends(get_conn)) -> dict:
    row = (
        await conn.execute(
            text(
                "SELECT c.amount, c.description, c.status, o.name FROM checkouts c "
                "JOIN orgs o USING (org_id) WHERE c.token=:t"
            ),
            {"t": token},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "checkout not found")
    return {"amount": str(row[0]), "description": row[1], "status": row[2], "merchant": row[3]}


class PayAccount(BaseModel):
    from_account: UUID


@router.post("/api/checkouts/{token}/pay")
async def pay_with_account(
    token: str,
    body: PayAccount,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    from fastapi.responses import JSONResponse

    from app.config import settings
    from app.services import accounts as accts

    # Same rule as a direct payment of this size: the checkout is somebody else's account.
    amt = (
        await conn.execute(
            text("SELECT amount FROM checkouts WHERE token=:t AND status='open'"), {"t": token}
        )
    ).scalar()
    if amt is not None:
        await accts.require(conn, customer.customer_id, body.from_account, "pay")
        held = await biz.maybe_queue_for_approval(
            conn,
            customer=customer,
            from_account=body.from_account,
            amount=amt,
            kind="checkout",
            payload={
                "token": token,
                "from": str(body.from_account),
                "amount": str(amt),
                "idem": f"checkout:{token}:{body.from_account}",
            },
        )
        if held:
            return JSONResponse(
                {"status": "pending_approval", "action_id": str(held)}, status_code=202
            )
    if amt is not None and accts.needs_step_up(amt):
        cid = await accts.start_step_up(
            conn,
            customer,
            "checkout",
            {"token": token, "from": str(body.from_account)},
            f"a checkout payment of {amt} {settings.currency}",
        )
        return JSONResponse(
            {"status": "step_up_required", "challenge_id": str(cid)}, status_code=202
        )
    return await svc.pay_checkout_with_account(conn, customer, token, body.from_account)


class PayCard(BaseModel):
    card_number: str = Field(pattern=r"^\d{16}$")
    cvv: str = Field(pattern=r"^\d{3}$")
    exp_month: int = Field(ge=1, le=12)
    exp_year: int = Field(ge=2000, le=2100)


@router.post("/api/checkouts/{token}/card")
async def pay_with_card(
    token: str, body: PayCard, request: Request, conn: AsyncConnection = Depends(get_conn)
) -> dict:
    # Public endpoint: throttle per card number and per source address.
    ratelimit.hit(f"pan:{body.card_number}", limit=10, per=300)
    ratelimit.hit(f"ip:{client_ip(request)}:card", limit=30, per=300)
    return await svc.pay_checkout_with_card(
        conn,
        token,
        pan=body.card_number,
        cvv=body.cvv,
        exp_month=body.exp_month,
        exp_year=body.exp_year,
    )
