"""The customer's Exchange tab: link, send, pull, and collateral consents for TSE-secured loans.
Codes are confirmed at /api/step-up/confirm (purposes exchange_link, exchange_pull,
exchange_consent, and transfer for a send above the step-up threshold)."""

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, get_conn, require_page
from app.services import exchange_link as svc

router = APIRouter(prefix="/api/exchange", tags=["exchange"])
# Whole cents: the Exchange takes at most 2 decimals, and its poller credits a send to its
# settlement account in cents.
Amount = Field(gt=0, max_digits=16, decimal_places=2)


def _out(r: dict):
    if r.get("status") == "step_up_required":
        return JSONResponse(r, status_code=202)
    return r


@router.get("")
async def status(
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.status(conn, customer)


class LinkIn(BaseModel):
    account_id: UUID


@router.post("/link")
async def link(
    body: LinkIn,
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
):
    return _out(await svc.start_link(conn, customer, body.account_id))


@router.post("/unlink")
async def unlink(
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
):
    return _out(await svc.start_unlink(conn, customer))


class AmountIn(BaseModel):
    amount: Decimal = Amount


@router.post("/send")
async def send(
    body: AmountIn,
    idempotency_key: str | None = Header(default=None, max_length=80),
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
):
    return _out(await svc.send_to_exchange(conn, customer, body.amount, idempotency_key))


@router.post("/pull")
async def pull(
    body: AmountIn,
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
):
    """Always confirmed with a code. Creates a withdrawal on the Exchange that its admins
    approve; the money arrives later as a payout."""
    return _out(await svc.start_pull(conn, customer, body.amount))


@router.get("/consent-text")
async def consent_text(_: Customer = Depends(require_page("exchange"))) -> dict:
    return {"version": svc.CONSENT_VERSION, "sha256": svc.CONSENT_SHA256, "text": svc.CONSENT_TEXT}


class ConsentIn(BaseModel):
    max_obligation: Decimal = Amount
    data_access: bool
    liquidation: bool
    text_sha256: str = Field(min_length=64, max_length=64)


@router.post("/consent")
async def consent(
    body: ConsentIn,
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
):
    if not (body.data_access and body.liquidation):
        raise HTTPException(400, "tick both boxes to give this consent")
    if body.text_sha256 != svc.CONSENT_SHA256:
        raise HTTPException(409, "the consent text changed; read it again")
    return _out(await svc.start_consent(conn, customer, body.max_obligation))


@router.get("/consent/{consent_id}")
async def consent_status(
    consent_id: UUID,
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    """Checked live with the Exchange: has it been affirmed there yet."""
    return await svc.consent_status(conn, customer, consent_id)


@router.get("/consent/{consent_id}/valuation")
async def consent_valuation(
    consent_id: UUID,
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    """Eligible collateral for the loan form's LTV preview."""
    await svc.flags(conn, "secured_loans")
    c = await svc.consent_status(conn, customer, consent_id)
    if c["status"] not in ("exchange_affirmed", "bound"):
        raise HTTPException(409, "affirm this consent on the Exchange first")
    v = await svc.valuation(conn, consent_id)
    return {**v, "eligible_collateral": str(v["eligible_collateral"])}


class ConsentRef(BaseModel):
    consent_id: UUID


@router.post("/consent/revoke")
async def consent_revoke(
    body: ConsentRef,
    customer: Customer = Depends(require_page("exchange")),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.revoke_consent(conn, customer, body.consent_id)
