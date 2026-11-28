"""Admin-only invoicing: docket import, logo, drafts, signing, voiding.

Nothing here is reachable by regular users yet; every route is behind require_admin. Signing and
voiding issue or cancel a payable demand, so they use the same DM'd step-up code as other
sensitive admin actions (accounts.admin_step_up)."""

import base64
import binascii
from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, get_conn, require_admin
from app.services import docket, invoicing
from app.services.accounts import admin_step_up

router = APIRouter(prefix="/admin", tags=["admin-invoices"])


class DocketIn(BaseModel):
    url: str = Field(max_length=300)


class Line(BaseModel):
    description: str = Field(min_length=1, max_length=200)
    qty: Decimal = Field(default=Decimal(1), gt=0, max_digits=12, decimal_places=4)
    unit_price: Decimal = Field(gt=0, max_digits=16, decimal_places=4)


class Receiver(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    firm: str | None = Field(default=None, max_length=200)
    docket_no: str | None = Field(default=None, max_length=40)
    docket_url: str | None = Field(default=None, max_length=300)
    details: dict[str, str] = Field(default_factory=dict, max_length=12)


class InvoiceIn(BaseModel):
    org_id: UUID | None = None  # the issuing business; required on create
    receiver: Receiver
    lines: list[Line] = Field(min_length=1, max_length=50)
    due: date | None = None
    notes: str | None = Field(default=None, max_length=1000)
    bill_to: str | None = Field(default=None, max_length=64)  # restricts who may pay


class SignIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)


class LogoIn(BaseModel):
    data: str = Field(max_length=invoicing.MAX_LOGO * 4 // 3 + 16)  # base64


def _parts(b: InvoiceIn) -> dict:
    r = b.receiver
    if r.docket_url:
        r.docket_url = docket.check_url(r.docket_url)  # only ever link to the register
    details = {k[:40]: v[:300] for k, v in r.details.items()}
    return {
        "receiver": {**r.model_dump(), "details": details},
        "lines": [ln.model_dump() for ln in b.lines],
        "due": b.due,
        "notes": b.notes,
        "bill_to": b.bill_to,
    }


@router.post("/invoices/docket")
async def import_docket(body: DocketIn, _: Customer = Depends(require_admin)) -> dict:
    return await docket.lookup(body.url)


@router.get("/invoices/orgs")
async def issuers(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = await conn.execute(
        text(
            "SELECT org_id, name, handle, business_name, logo IS NOT NULL FROM orgs "
            "WHERE status='active' ORDER BY name LIMIT 500"
        )
    )
    return [
        {"org_id": str(r[0]), "name": r[1], "handle": r[2], "business_name": r[3], "has_logo": r[4]}
        for r in rows
    ]


@router.get("/invoices")
async def list_invoices(
    org_id: UUID | None = None,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    return await invoicing.listing(conn, org_id)


@router.post("/invoices")
async def create_invoice(
    body: InvoiceIn,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if body.org_id is None:
        raise HTTPException(400, "choose the issuing business")
    return await invoicing.create_draft(conn, admin, body.org_id, **_parts(body))


@router.patch("/invoices/{invoice_id}")
async def edit_invoice(
    invoice_id: UUID,
    body: InvoiceIn,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await invoicing.update_draft(conn, admin, invoice_id, **_parts(body))


@router.post("/invoices/{invoice_id}/sign")
async def sign_invoice(
    invoice_id: UUID,
    body: SignIn,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, {"invoice": str(invoice_id), "name": body.name})
    return await invoicing.sign(conn, admin, invoice_id, body.name, request)


@router.post("/invoices/{invoice_id}/void")
async def void_invoice(
    invoice_id: UUID,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, {"invoice": str(invoice_id)})
    return await invoicing.void(conn, admin, invoice_id, request)


@router.get("/invoices/{invoice_id}/verify")
async def verify_invoice(
    invoice_id: UUID,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await invoicing.verify(conn, invoice_id)


@router.post("/orgs/{org_id}/logo")
async def upload_logo(
    org_id: UUID,
    body: LogoIn,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    try:
        data = base64.b64decode(body.data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "the logo is not valid base64") from None
    await invoicing.set_logo(conn, admin, org_id, data)
    return {"status": "saved"}
