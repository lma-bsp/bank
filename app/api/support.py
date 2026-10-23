"""Support tickets on the web: customers see and answer their own, admins work the queue.

Tickets opened from #bank_support on Discord need no bank account; on the web the customer must
have signed in with Discord, since the ticket (and its private thread) belongs to that Discord id.
The ticket detail an admin opens carries the opener's account snapshot, so it sits behind the
same drill-down unlock as the customer pages (require_admin_view)."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.admin_views import _viewed, require_admin_view
from app.auth import Customer, current_customer, get_conn, require_admin, require_page
from app.services import support as svc
from app.services.audit import audit

router = APIRouter(tags=["support"])
customer_dep = [Depends(require_page("support"))]

Category = Literal[tuple(svc.CATEGORIES)]  # type: ignore[valid-type]
Priority = Literal[svc.PRIORITIES]  # type: ignore[valid-type]
Status = Literal[svc.STATUSES]  # type: ignore[valid-type]


class TicketIn(BaseModel):
    category: Category
    priority: Priority = "normal"
    subject: str = Field(min_length=svc.SUBJECT_LEN[0], max_length=svc.SUBJECT_LEN[1])
    body: str = Field(min_length=svc.BODY_LEN[0], max_length=svc.BODY_LEN[1])


class MessageIn(BaseModel):
    body: str = Field(min_length=1, max_length=svc.BODY_LEN[1])


class TicketPatch(BaseModel):
    status: Status | None = None
    priority: Priority | None = None
    assigned_admin_id: str | None = None  # "" unassigns


class BanIn(BaseModel):
    discord_id: str = Field(pattern=r"^\d{15,22}$")
    reason: str = Field(default="", max_length=500)


@router.get("/api/support/meta")
async def meta(_: Customer = Depends(current_customer)) -> dict:
    return {
        "categories": [{"value": k, "label": v} for k, v in svc.CATEGORIES.items()],
        "priorities": list(svc.PRIORITIES),
        "statuses": list(svc.STATUSES),
    }


# --- customers -----------------------------------------------------------------------------


async def _own(conn, customer: Customer, ticket_id: str) -> dict:
    t = await svc.get_ticket(conn, ticket_id, with_snapshot=False)
    if not svc.owns(t, customer.customer_id, customer.discord_id):
        raise HTTPException(404, "ticket not found")
    return t


@router.post("/api/support/tickets", dependencies=customer_dep)
async def open_ticket(
    body: TicketIn,
    request: Request,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if not customer.discord_id:
        raise HTTPException(409, "Sign in with Discord to open a ticket.")
    return await svc.create_ticket(
        conn,
        discord_id=customer.discord_id,
        name=customer.handle,
        category=body.category,
        priority=body.priority,
        subject=body.subject,
        body=body.body,
        source="web",
        request=request,
    )


@router.get("/api/support/tickets", dependencies=customer_dep)
async def my_tickets(
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    return await svc.list_tickets(
        conn,
        customer_id=customer.customer_id,
        discord_id=customer.discord_id,
        limit=limit,
        offset=offset,
    )


@router.get("/api/support/tickets/{ticket_id}", dependencies=customer_dep)
async def my_ticket(
    ticket_id: str,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await _own(conn, customer, ticket_id)


@router.post("/api/support/tickets/{ticket_id}/messages", dependencies=customer_dep)
async def reply(
    ticket_id: str,
    body: MessageIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await _own(conn, customer, ticket_id)
    await svc.add_message(
        conn,
        ticket_id,
        discord_id=customer.discord_id,
        customer_id=customer.customer_id,
        name=customer.handle,
        role="user",
        body=body.body,
    )
    return await svc.get_ticket(conn, ticket_id, with_snapshot=False)


@router.post("/api/support/tickets/{ticket_id}/close", dependencies=customer_dep)
async def close_mine(
    ticket_id: str,
    request: Request,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await _own(conn, customer, ticket_id)
    return await svc.update_ticket(
        conn,
        ticket_id,
        actor_discord_id=customer.discord_id,
        actor_customer_id=customer.customer_id,
        actor_name=customer.handle,
        status="closed",
        owner_close=True,
        request=request,
    )


# --- admins --------------------------------------------------------------------------------


@router.get("/admin/support/tickets")
async def admin_list(
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
    status: Status | Literal[""] = "",
    category: Category | Literal[""] = "",
    priority: Priority | Literal[""] = "",
    assigned: str = Query("", max_length=40),
    q: str = Query("", max_length=200),
    sort: Literal[tuple(svc.SORTS)] | Literal[""] = "",  # type: ignore[valid-type]
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    return await svc.list_tickets(
        conn,
        status=status,
        category=category,
        priority=priority,
        assigned=assigned,
        q=q.strip(),
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.get("/admin/support/admins")
async def admin_list_admins(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT customer_id, handle FROM customers WHERE role='admin' "
                "AND status='active' ORDER BY handle"
            )
        )
    ).all()
    return [{"customer_id": str(r[0]), "handle": r[1]} for r in rows]


@router.get("/admin/support/tickets/{ticket_id}")
async def admin_get(
    ticket_id: str,
    request: Request,
    admin: Customer = Depends(require_admin_view),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    t = await svc.get_ticket(conn, ticket_id, with_snapshot=True)
    await _viewed(conn, request, admin, "support_ticket", ticket_id, customer=t["customer_id"])
    return t


@router.patch("/admin/support/tickets/{ticket_id}")
async def admin_patch(
    ticket_id: str,
    body: TicketPatch,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.update_ticket(
        conn,
        ticket_id,
        actor_discord_id=admin.discord_id,
        actor_customer_id=admin.customer_id,
        actor_name=admin.handle,
        status=body.status,
        priority=body.priority,
        assigned_admin_id=body.assigned_admin_id,
        request=request,
    )


@router.post("/admin/support/tickets/{ticket_id}/messages")
async def admin_reply(
    ticket_id: str,
    body: MessageIn,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await svc.add_message(
        conn,
        ticket_id,
        discord_id=admin.discord_id,
        customer_id=admin.customer_id,
        name=admin.handle,
        role="admin",
        body=body.body,
    )
    return await svc.get_ticket(conn, ticket_id, with_snapshot=False)


@router.post("/admin/support/tickets/{ticket_id}/snapshot")
async def admin_refresh_snapshot(
    ticket_id: str,
    admin: Customer = Depends(require_admin_view),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await svc.refresh_snapshot(conn, ticket_id, admin.handle, admin.customer_id)


@router.get("/admin/support/bans")
async def admin_bans(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    return await svc.list_bans(conn)


@router.post("/admin/support/bans")
async def admin_ban(
    body: BanIn,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await svc.set_ban(conn, body.discord_id, body.reason.strip(), admin.customer_id)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="support.ban",
        target=body.discord_id,
        detail={"reason": body.reason.strip()},
        request=request,
    )
    return {"banned": body.discord_id}


@router.delete("/admin/support/bans/{discord_id}")
async def admin_unban(
    discord_id: str,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if not await svc.lift_ban(conn, discord_id):
        raise HTTPException(404, "not banned")
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="support.unban",
        target=discord_id,
        request=request,
    )
    return {"lifted": discord_id}
