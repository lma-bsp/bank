"""Request authentication: cookie sessions for people, scoped API keys for machines."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import db, ratelimit
from app.config import settings
from app.security import new_token, sha256_hex

COOKIE = "bank_session"


@dataclass(frozen=True)
class Customer:
    customer_id: UUID
    handle: str
    display_name: str
    role: str
    discord_id: str | None
    visible: bool = True
    advised: bool = False


@dataclass(frozen=True)
class ApiPrincipal:
    key_id: UUID
    owner_kind: str
    owner_id: str
    scopes: frozenset[str]


async def get_conn() -> AsyncIterator[AsyncConnection]:
    """One transaction per request: commit on success, roll back on any exception."""
    async with db.engine.begin() as conn:
        yield conn


def _trusted_nets():
    import ipaddress

    return [
        ipaddress.ip_network(p.strip(), strict=False)
        for p in settings.trusted_proxies.split(",")
        if p.strip()
    ]


def _is_trusted(addr: str) -> bool:
    import ipaddress

    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in net for net in _trusted_nets())


def client_ip(request: Request) -> str:
    """Rightmost untrusted hop of X-Forwarded-For (the edge appends the real peer)."""
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted(peer):
        return peer
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    for h in reversed(hops):
        if not _is_trusted(h):
            return h
    return peer


async def create_session(
    conn: AsyncConnection, customer_id: UUID, request: Request, *, twofa_verified: bool
) -> str:
    """Only a session with twofa_verified authenticates (see current_customer)."""
    token = new_token()
    await conn.execute(
        text(
            "INSERT INTO sessions (token_hash, customer_id, expires_ts, user_agent, "
            "twofa_verified, ip_address) VALUES (:h, :c, :e, :ua, :v, :ip)"
        ),
        {
            "h": sha256_hex(token),
            "c": customer_id,
            "e": datetime.now(UTC) + timedelta(hours=settings.session_ttl_hours),
            "ua": (request.headers.get("user-agent") or "")[:200],
            "v": twofa_verified,
            "ip": client_ip(request),
        },
    )
    return token


def set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        secure=settings.public_url.startswith("https"),
        samesite="lax",
        path="/",
    )


async def current_customer(request: Request, conn: AsyncConnection = Depends(get_conn)) -> Customer:
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "not signed in")
    row = (
        await conn.execute(
            text(
                "SELECT c.customer_id, c.handle, c.display_name, c.role, c.discord_id, "
                "c.status, c.visible, c.advised_ts IS NOT NULL FROM sessions s JOIN customers c USING (customer_id) "
                "WHERE s.token_hash = :h AND s.expires_ts > now() AND s.twofa_verified"
            ),
            {"h": sha256_hex(token)},
        )
    ).first()
    if row is None:
        raise HTTPException(401, "session expired")
    if row[5] != "active":
        raise HTTPException(403, f"account {row[5]}")
    ratelimit.hit(f"cust:{row[0]}", limit=240)
    return Customer(row[0], row[1], row[2], row[3], row[4], row[6], row[7])


async def require_admin(
    request: Request, customer: Customer = Depends(current_customer)
) -> Customer:
    if customer.role != "admin":
        from app.services.audit import audit_detached

        await audit_detached(
            actor_kind="customer",
            actor_id=str(customer.customer_id),
            action="sec.admin_denied",
            detail={"path": request.url.path},
            request=request,
            throttle=f"admin_denied:{customer.customer_id}",
        )
        raise HTTPException(403, "admin only")
    return customer


def require_page(page: str):
    """Customer routes behind a page an admin can switch off. Admins always get through."""

    async def dep(
        customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
    ) -> Customer:
        from app.services import settings_admin

        if customer.role != "admin" and page in await settings_admin.disabled_pages(conn):
            raise HTTPException(403, "this feature is currently disabled")
        return customer

    return dep


def require_scope(scope: str):
    """Deny-by-default API key check. The key's scopes must include `scope`."""

    async def dep(request: Request, conn: AsyncConnection = Depends(get_conn)) -> ApiPrincipal:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            raise HTTPException(401, "missing api key")
        raw = auth[7:].strip()
        prefix = raw.split(".", 1)[0]
        row = (
            await conn.execute(
                text(
                    "SELECT key_id, key_hash, owner_kind, owner_id, scopes, status "
                    "FROM api_keys WHERE prefix = :p"
                ),
                {"p": prefix},
            )
        ).first()
        import hmac

        if row is None or not hmac.compare_digest(row[1], sha256_hex(raw)) or row[5] != "active":
            raise HTTPException(401, "invalid api key")
        if scope not in row[4]:
            raise HTTPException(403, f"api key lacks scope {scope}")
        ratelimit.hit(f"key:{row[0]}", limit=600)
        await conn.execute(
            text("UPDATE api_keys SET last_used_ts = now() WHERE key_id = :k"), {"k": row[0]}
        )
        return ApiPrincipal(row[0], row[2], row[3], frozenset(row[4]))

    return dep


async def origin_guard(request: Request, call_next):
    """CSRF defence for cookie auth: unsafe methods must be same-origin JSON requests."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.cookies.get(COOKIE):
        origin = request.headers.get("origin")
        host = request.headers.get("host", "")
        if origin and origin.split("://", 1)[-1] != host:
            return Response("cross-origin request blocked", status_code=403)
        ctype = request.headers.get("content-type", "")
        if request.headers.get("content-length", "0") not in ("0", "") and "json" not in ctype:
            return Response("json required", status_code=415)
    return await call_next(request)
