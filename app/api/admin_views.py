"""Admin read views: accounts, customer drill-down, the global ledger, logs.

Drill-downs into one customer's or account's detail (and the ledger CSV) sit behind
require_admin_view: a step-up code unlocks every customer for settings.admin_view_minutes in
this session only. Each gated read writes `admin.viewed` so who looked at whom is on record."""

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import db
from app.auth import COOKIE, Customer, get_conn, require_admin
from app.config import settings
from app.security import sha256_hex
from app.services import accounts as accts
from app.services import admin_views as av
from app.services.accounts import admin_step_up
from app.services.audit import audit

router = APIRouter(prefix="/admin", tags=["admin"])


def _token_hash(request: Request) -> str:
    return sha256_hex(request.cookies.get(COOKIE) or "")


async def _check_unlocked(conn: AsyncConnection, request: Request) -> None:
    ok = (
        await conn.execute(
            text("SELECT 1 FROM sessions WHERE token_hash = :h AND admin_view_until > now()"),
            {"h": _token_hash(request)},
        )
    ).first()
    if ok is None:
        raise HTTPException(428, "admin_view_locked")


async def require_admin_view(
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> Customer:
    await _check_unlocked(conn, request)
    return admin


async def _viewed(conn, request, admin: Customer, what: str, target: str | None, **detail):
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="admin.viewed",
        target=target,
        detail={"what": what} | {k: v for k, v in detail.items() if v not in (None, "")},
        request=request,
    )


# --- unlock gate ---------------------------------------------------------------------------


@router.get("/view-unlock")
async def view_unlock_status(
    request: Request,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    until = (
        await conn.execute(
            text(
                "SELECT admin_view_until FROM sessions WHERE token_hash = :h "
                "AND admin_view_until > now()"
            ),
            {"h": _token_hash(request)},
        )
    ).scalar()
    return {
        "unlocked": until is not None,
        "until": until.isoformat() if until else None,
        "minutes": settings.admin_view_minutes,
    }


@router.post("/view-unlock")
async def view_unlock(
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, {"unlock": "admin_view"})
    until = (
        await conn.execute(
            text(
                "UPDATE sessions SET admin_view_until = now() + make_interval(mins => :m) "
                "WHERE token_hash = :h RETURNING admin_view_until"
            ),
            {"m": settings.admin_view_minutes, "h": _token_hash(request)},
        )
    ).scalar()
    if until is None:
        raise HTTPException(401, "session expired")
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="admin.view_unlocked",
        detail={"until": until.isoformat()},
        request=request,
    )
    return {"unlocked": True, "until": until.isoformat(), "minutes": settings.admin_view_minutes}


@router.post("/view-lock")
async def view_lock(
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await conn.execute(
        text("UPDATE sessions SET admin_view_until = NULL WHERE token_hash = :h"),
        {"h": _token_hash(request)},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="admin.view_locked",
        request=request,
    )
    return {"unlocked": False, "until": None}


# --- accounts and customers ----------------------------------------------------------------


@router.get("/accounts")
async def accounts(
    q: str = "",
    owner_kind: str = "",
    kind: str = "",
    status: str = "",
    sort: str = "-balance",
    limit: int = 100,
    offset: int = 0,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    return await av.list_accounts(
        conn,
        q=q,
        owner_kind=owner_kind,
        kind=kind,
        status=status,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.get("/customers")
async def customers(
    q: str = "",
    status: str = "",
    role: str = "",
    sort: str = "-created",
    limit: int = 100,
    offset: int = 0,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    return await av.list_customers(
        conn, q=q, status=status, role=role, sort=sort, limit=limit, offset=offset
    )


@router.get("/customers/{customer_id}")
async def customer_detail(
    customer_id: UUID,
    request: Request,
    admin: Customer = Depends(require_admin_view),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    out = await av.customer_detail(conn, customer_id)
    await _viewed(conn, request, admin, "customer", str(customer_id))
    return out


@router.get("/customers/{customer_id}/withdrawals")
async def customer_withdrawals(
    customer_id: UUID,
    request: Request,
    before: str = "",
    limit: int = 50,
    admin: Customer = Depends(require_admin_view),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    out = await av.customer_withdrawals(conn, customer_id, before=before or None, limit=limit)
    await _viewed(conn, request, admin, "withdrawals", str(customer_id), before=before)
    return out


@router.get("/accounts/{account_id}")
async def account_detail(
    account_id: UUID,
    request: Request,
    admin: Customer = Depends(require_admin_view),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    out = await av.get_account(conn, account_id)
    await _viewed(conn, request, admin, "account", str(account_id))
    return out


@router.get("/accounts/{account_id}/history")
async def account_history(
    account_id: UUID,
    request: Request,
    before: int | None = None,
    limit: int = 50,
    admin: Customer = Depends(require_admin_view),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    exists = (
        await conn.execute(text("SELECT 1 FROM accounts WHERE account_id = :a"), {"a": account_id})
    ).first()
    if exists is None:
        raise HTTPException(404, "account not found")
    limit = max(1, min(limit, 200))
    items = await accts.history(conn, account_id, limit=limit, before=before, reveal=True)
    await _viewed(conn, request, admin, "history", str(account_id), before=before)
    return {"items": items, "next": items[-1]["id"] if len(items) == limit else None}


# --- ledger --------------------------------------------------------------------------------


async def _ledger_filters(conn, kind, account, customer, min, max, since, until) -> dict | None:
    """None when a given account/customer does not exist (the result is empty)."""
    acct = await av.resolve_account(conn, account)
    cust = await av.resolve_customer(conn, customer)
    if acct is False or cust is False:
        return None
    try:
        mn = Decimal(min) if min else None
        mx = Decimal(max) if max else None
    except ArithmeticError as e:
        raise HTTPException(400, "min/max must be numbers") from e
    return {
        "kind": kind or None,
        "account": acct,
        "customer": cust,
        "min_amount": mn,
        "max_amount": mx,
        "since": av.parse_ts(since, "since"),
        "until": av.parse_ts(until, "until", end=True),
    }


@router.get("/ledger")
async def ledger(
    request: Request,
    kind: str = "",
    account: str = "",
    customer: str = "",
    min: str = "",  # noqa: A002
    max: str = "",  # noqa: A002
    since: str = "",
    until: str = "",
    before: str = "",
    limit: int = 50,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if account or customer:  # one account's or customer's history is a drill-down
        await _check_unlocked(conn, request)
    f = await _ledger_filters(conn, kind, account, customer, min, max, since, until)
    cursor = av.parse_cursor(before or None)
    out = (
        {"items": [], "next": None}
        if f is None
        else await av.ledger_page(conn, before=cursor, limit=limit, **f)
    )
    if not before:
        await _viewed(
            conn,
            request,
            admin,
            "ledger",
            "ledger",
            kind=kind,
            account=account,
            customer=customer,
            min=min,
            max=max,
            since=since,
            until=until,
        )
    return out


@router.get("/journal-kinds")
async def journal_kinds(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[str]:
    return await av.journal_kinds(conn)


def _csv(gen, name: str) -> StreamingResponse:
    return StreamingResponse(
        gen,
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f'attachment; filename="{name}"'},
    )


@router.get("/ledger.csv")
async def ledger_csv(
    request: Request,
    kind: str = "",
    account: str = "",
    customer: str = "",
    min: str = "",  # noqa: A002
    max: str = "",  # noqa: A002
    since: str = "",
    until: str = "",
    admin: Customer = Depends(require_admin_view),
    conn: AsyncConnection = Depends(get_conn),
) -> StreamingResponse:
    f = await _ledger_filters(conn, kind, account, customer, min, max, since, until)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="admin.exported",
        target="ledger",
        detail={
            k: v
            for k, v in {
                "kind": kind,
                "account": account,
                "customer": customer,
                "min": min,
                "max": max,
                "since": since,
                "until": until,
            }.items()
            if v
        },
        request=request,
    )
    # unknown account/customer: header only
    gen = av.ledger_csv(db.engine, **f) if f is not None else av.ledger_csv(None, empty=True)
    return _csv(gen, "ledger.csv")


# --- audit and logs ------------------------------------------------------------------------


async def _audit_filters(conn, actor, action, target, ip, since, until) -> dict | None:
    act = await av.resolve_actor(conn, actor)
    if act is False:
        return None
    return {
        "actor": act,
        "action": action or None,
        "target": target or None,
        "ip": ip or None,
        "since": av.parse_ts(since, "since"),
        "until": av.parse_ts(until, "until", end=True),
    }


@router.get("/audit")
async def audit_log(
    limit: int = 100,
    actor: str = "",
    action: str = "",
    target: str = "",
    ip: str = "",
    since: str = "",
    until: str = "",
    before: int | None = None,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    f = await _audit_filters(conn, actor, action, target, ip, since, until)
    if f is None:
        return []
    return await av.audit_page(conn, before=before, limit=min(limit, 500), **f)


@router.get("/audit.csv")
async def audit_csv(
    request: Request,
    actor: str = "",
    action: str = "",
    target: str = "",
    ip: str = "",
    since: str = "",
    until: str = "",
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> StreamingResponse:
    f = await _audit_filters(conn, actor, action, target, ip, since, until)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="admin.exported",
        target="audit",
        detail={
            k: v
            for k, v in {
                "actor": actor,
                "action": action,
                "target": target,
                "ip": ip,
                "since": since,
                "until": until,
            }.items()
            if v
        },
        request=request,
    )
    gen = av.audit_csv(db.engine, **f) if f is not None else av.audit_csv(None, empty=True)
    return _csv(gen, "audit.csv")


@router.get("/rail-events")
async def rail_events(
    rail: str = "",
    kind: str = "",
    ok: bool | None = None,
    before: int | None = None,
    limit: int = 100,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    return await av.rail_events(conn, rail=rail, kind=kind, ok=ok, before=before, limit=limit)


@router.get("/webhook-events")
async def webhook_events(
    status: str = "",
    before_ts: str = "",
    limit: int = 100,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    return await av.webhook_events(
        conn, status=status, before_ts=av.parse_ts(before_ts, "before_ts"), limit=limit
    )


@router.get("/security-summary")
async def security_summary(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    return await av.security_summary(conn)
