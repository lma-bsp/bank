import re
from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, current_customer, get_conn, require_page
from app.config import settings
from app.services import accounts as accts
from app.services import business as biz
from app.services.audit import audit

router = APIRouter(prefix="/api", tags=["business"])
_page = [Depends(require_page("business"))]  # routes on a page admins can switch off
Amount = Field(gt=0, max_digits=16, decimal_places=4)


class OrgIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    handle: str = Field(pattern="^[a-z0-9][a-z0-9_]{1,31}$")


@router.post("/orgs", dependencies=_page)
async def create_org(
    body: OrgIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return {"org_id": str(await biz.create_org(conn, customer.customer_id, body.name, body.handle))}


@router.get("/orgs", dependencies=_page)
async def my_orgs(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT o.org_id, o.name, o.handle, m.role, o.approval_threshold, o.business_name "
                "FROM orgs o "
                "JOIN org_members m USING (org_id) WHERE m.customer_id=:c ORDER BY o.name"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {
            "org_id": str(r[0]),
            "name": r[1],
            "handle": r[2],
            "role": r[3],
            "approval_threshold": str(r[4]) if r[4] is not None else None,
            "business_name": r[5],
        }
        for r in rows
    ]


class OrgSettings(BaseModel):
    approval_threshold: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=4)


@router.patch("/orgs/{org_id}", dependencies=_page)
async def org_settings(
    org_id: UUID,
    body: OrgSettings,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    # Owners only: the threshold is the control on everyone else, so an admin member must not be
    # able to switch it off and then pay themselves.
    if await biz.require_org_perm(conn, org_id, customer.customer_id, "manage") != "owner":
        raise HTTPException(403, "only the owner can change the approval threshold")
    await conn.execute(
        text("UPDATE orgs SET approval_threshold=:t WHERE org_id=:o"),
        {"t": body.approval_threshold, "o": org_id},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="org.approval_threshold",
        target=str(org_id),
        detail={"threshold": str(body.approval_threshold)},
    )
    return {"ok": True}


# Same rules as the Exchange's business name: 2-64 of these characters, no "->" (it would break
# "Business payment: PAYER -> FIRM" memo parsing), unique ignoring case.
BUSINESS_NAME_RE = re.compile(r"^[A-Za-z0-9 ._&'-]+$")


class BusinessNameIn(BaseModel):
    business_name: str | None = Field(default=None, max_length=200)

    @field_validator("business_name")
    @classmethod
    def clean(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = " ".join(v.split())
        if not v:
            return None
        if not 2 <= len(v) <= 64:
            raise ValueError("Business name must be 2-64 characters.")
        if not BUSINESS_NAME_RE.match(v) or "->" in v:
            raise ValueError("Use letters, numbers, spaces and . _ & ' - only.")
        return v


@router.put("/orgs/{org_id}/business-name", dependencies=_page)
async def set_business_name(
    org_id: UUID,
    body: BusinessNameIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    """The business's in-game company name. Owners and admins of the business, or bank admins,
    may set it."""
    if customer.role != "admin":
        await biz.require_org_perm(conn, org_id, customer.customer_id, "manage")
    if body.business_name and body.business_name.lower() == settings.dc_firm_name.lower():
        raise HTTPException(409, "That business name is already taken.")  # the bank's own firm
    try:
        async with conn.begin_nested():
            r = await conn.execute(
                text("UPDATE orgs SET business_name=:n WHERE org_id=:o"),
                {"n": body.business_name, "o": org_id},
            )
    except IntegrityError as e:
        raise HTTPException(409, "That business name is already taken.") from e
    if r.rowcount != 1:
        raise HTTPException(404, "business not found")
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="org.business_name",
        target=str(org_id),
        detail={"business_name": body.business_name},
    )
    return {"business_name": body.business_name}


@router.get("/orgs/{org_id}/members", dependencies=_page)
async def members(
    org_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    await biz.require_org_perm(conn, org_id, customer.customer_id, "view")
    rows = (
        await conn.execute(
            text(
                "SELECT c.handle, c.display_name, m.role FROM org_members m "
                "JOIN customers c USING (customer_id) WHERE m.org_id=:o ORDER BY c.handle"
            ),
            {"o": org_id},
        )
    ).all()
    return [{"handle": r[0], "display_name": r[1], "role": r[2]} for r in rows]


class MemberIn(BaseModel):
    handle: str
    role: str = Field(pattern="^(admin|accountant|viewer)$")


@router.post("/orgs/{org_id}/members", dependencies=_page)
async def add_member(
    org_id: UUID,
    body: MemberIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await biz.require_org_perm(conn, org_id, customer.customer_id, "manage")
    cid = (
        await conn.execute(
            text("SELECT customer_id FROM customers WHERE handle=:h"),
            {"h": body.handle.lstrip("@").lower()},
        )
    ).scalar()
    if cid is None:
        raise HTTPException(404, "no such user")
    existing = await biz.member_role(conn, org_id, cid)
    if existing == "owner":
        raise HTTPException(409, "cannot change an owner")
    await conn.execute(
        text(
            "INSERT INTO org_members (org_id, customer_id, role) VALUES (:o,:c,:r) "
            "ON CONFLICT (org_id, customer_id) DO UPDATE SET role = EXCLUDED.role"
        ),
        {"o": org_id, "c": cid, "r": body.role},
    )
    return {"ok": True}


@router.delete("/orgs/{org_id}/members/{handle}", dependencies=_page)
async def remove_member(
    org_id: UUID,
    handle: str,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await biz.require_org_perm(conn, org_id, customer.customer_id, "manage")
    cid = (
        await conn.execute(
            text("SELECT customer_id FROM customers WHERE handle=:h"),
            {"h": handle.lstrip("@").lower()},
        )
    ).scalar()
    if cid and await biz.member_role(conn, org_id, cid) == "owner":
        raise HTTPException(409, "cannot remove an owner")
    await conn.execute(
        text("DELETE FROM org_members WHERE org_id=:o AND customer_id=:c"), {"o": org_id, "c": cid}
    )
    return {"ok": True}


class SubAccount(BaseModel):
    nickname: str = Field(min_length=1, max_length=40)


@router.post("/orgs/{org_id}/accounts", dependencies=_page)
async def sub_account(
    org_id: UUID,
    body: SubAccount,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await biz.require_org_perm(conn, org_id, customer.customer_id, "manage")
    aid = await accts.open_account(
        conn, owner_kind="org", owner_id=str(org_id), kind="checking", nickname=body.nickname
    )
    return {"account_id": str(aid)}


# --- approvals -----------------------------------------------------------------------------


@router.get("/orgs/{org_id}/approvals", dependencies=_page)
async def approvals(
    org_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    await biz.require_org_perm(conn, org_id, customer.customer_id, "view")
    rows = (
        await conn.execute(
            text(
                "SELECT p.action_id, p.kind, p.payload, p.status, p.created_ts, c.handle FROM pending_actions p "
                "JOIN customers c ON c.customer_id = p.requested_by "
                "WHERE p.org_id=:o ORDER BY p.created_ts DESC LIMIT 50"
            ),
            {"o": org_id},
        )
    ).all()
    return [
        {
            "action_id": str(r[0]),
            "kind": r[1],
            "payload": r[2],
            "status": r[3],
            "created": r[4].isoformat(),
            "requested_by": r[5],
        }
        for r in rows
    ]


@router.post("/approvals/{action_id}/{decision}", dependencies=_page)
async def decide(
    action_id: UUID,
    decision: str,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if decision not in ("approve", "reject"):
        raise HTTPException(404, "not found")
    return await biz.decide(conn, customer, action_id, decision == "approve")


# --- invoices ------------------------------------------------------------------------------


class InvoiceIn(BaseModel):
    amount: Decimal = Amount
    description: str = Field(max_length=200)
    bill_to: str | None = Field(default=None, max_length=64)
    due: date | None = None


@router.post("/orgs/{org_id}/invoices", dependencies=_page)
async def create_invoice(
    org_id: UUID,
    body: InvoiceIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await biz.create_invoice(
        conn,
        customer,
        org_id,
        amount=body.amount,
        description=body.description,
        bill_to=body.bill_to,
        due=body.due,
    )


@router.get("/orgs/{org_id}/invoices", dependencies=_page)
async def list_invoices(
    org_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    await biz.require_org_perm(conn, org_id, customer.customer_id, "view")
    rows = (
        await conn.execute(
            text(
                "SELECT number, amount, status, description, token, due_date FROM invoices "
                "WHERE org_id=:o ORDER BY created_ts DESC"
            ),
            {"o": org_id},
        )
    ).all()
    return [
        {
            "number": r[0],
            "amount": str(r[1]),
            "status": r[2],
            "description": r[3],
            "link": f"/invoice/{r[4]}",
            "due": str(r[5]) if r[5] else None,
        }
        for r in rows
    ]


@router.get("/invoices/{token}")
async def view_invoice(token: str, conn: AsyncConnection = Depends(get_conn)) -> dict:
    row = (
        await conn.execute(
            text(
                "SELECT i.number, i.amount, i.status, i.description, i.due_date, o.name "
                "FROM invoices i JOIN orgs o USING (org_id) WHERE i.token=:t"
            ),
            {"t": token},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "invoice not found")
    return {
        "number": row[0],
        "amount": str(row[1]),
        "status": row[2],
        "description": row[3],
        "due": str(row[4]) if row[4] else None,
        "from": row[5],
    }


class PayInvoice(BaseModel):
    from_account: UUID


@router.post("/invoices/{token}/pay")
async def pay_invoice(
    token: str,
    body: PayInvoice,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    from fastapi.responses import JSONResponse

    await accts.require(conn, customer.customer_id, body.from_account, "pay")
    amt = (
        await conn.execute(text("SELECT amount FROM invoices WHERE token=:t"), {"t": token})
    ).scalar()
    if amt is not None:
        held = await biz.maybe_queue_for_approval(
            conn,
            customer=customer,
            from_account=body.from_account,
            amount=amt,
            kind="invoice",
            payload={
                "token": token,
                "from": str(body.from_account),
                "amount": str(amt),
                "idem": f"invoice:{token}:{body.from_account}",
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
            "invoice",
            {"token": token, "from": str(body.from_account)},
            f"paying an invoice of {amt} {settings.currency}",
        )
        return JSONResponse(
            {"status": "step_up_required", "challenge_id": str(cid)}, status_code=202
        )
    return await biz.pay_invoice(conn, customer, token, body.from_account, "")


# --- payroll -------------------------------------------------------------------------------


class PayrollLine(BaseModel):
    to: str = Field(max_length=64)
    amount: Decimal = Amount
    memo: str | None = Field(default=None, max_length=60)


class PayrollIn(BaseModel):
    from_account: UUID
    label: str = Field(min_length=1, max_length=60)
    lines: list[PayrollLine] = Field(min_length=1, max_length=500)


@router.post("/orgs/{org_id}/payroll", dependencies=_page)
async def create_payroll(
    org_id: UUID,
    body: PayrollIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await biz.require_org_perm(conn, org_id, customer.customer_id, "pay")
    await accts.require(conn, customer.customer_id, body.from_account, "pay")
    org = await biz.org_of_account(conn, body.from_account)
    if not org or org[0] != org_id:
        raise HTTPException(400, "from_account must belong to this organization")
    total = sum((accts.money(line.amount) for line in body.lines), Decimal(0))
    bid = (
        await conn.execute(
            text(
                "INSERT INTO payroll_batches (org_id, from_account, label, total, created_by) "
                "VALUES (:o,:f,:l,:t,:c) RETURNING batch_id"
            ),
            {
                "o": org_id,
                "f": body.from_account,
                "l": body.label,
                "t": total,
                "c": customer.customer_id,
            },
        )
    ).scalar_one()
    for line in body.lines:
        dest = await accts.resolve_destination(conn, line.to)
        await conn.execute(
            text(
                "INSERT INTO payroll_items (batch_id, to_account, amount, memo) VALUES (:b,:t,:a,:m)"
            ),
            {"b": bid, "t": dest, "a": line.amount, "m": line.memo},
        )
    return {"batch_id": str(bid), "total": str(total)}


@router.post("/payroll/{batch_id}/submit", dependencies=_page)
async def submit_payroll(
    batch_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await biz.submit_payroll(conn, customer, batch_id)


# --- api keys ------------------------------------------------------------------------------


class KeyIn(BaseModel):
    org_id: UUID | None = None
    label: str = Field(default="", max_length=60)
    scopes: list[str]


@router.post("/keys", dependencies=_page)
async def create_key(
    body: KeyIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if body.org_id:
        await biz.require_org_perm(conn, body.org_id, customer.customer_id, "manage")
        return await biz.create_api_key(
            conn, customer, "org", str(body.org_id), body.scopes, body.label
        )
    return await biz.create_api_key(
        conn, customer, "customer", str(customer.customer_id), body.scopes, body.label
    )


@router.get("/keys", dependencies=_page)
async def list_keys(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT key_id, prefix, owner_kind, owner_id, label, scopes, status, last_used_ts "
                "FROM api_keys WHERE created_by=:c ORDER BY created_ts DESC"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {
            "key_id": str(r[0]),
            "prefix": r[1],
            "owner_kind": r[2],
            "owner_id": r[3],
            "label": r[4],
            "scopes": r[5],
            "status": r[6],
            "last_used": r[7].isoformat() if r[7] else None,
        }
        for r in rows
    ]


@router.delete("/keys/{key_id}", dependencies=_page)
async def revoke_key(
    key_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await conn.execute(
        text("UPDATE api_keys SET status='revoked' WHERE key_id=:k AND created_by=:c"),
        {"k": key_id, "c": customer.customer_id},
    )
    return {"ok": True}
