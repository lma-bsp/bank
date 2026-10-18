import re
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import auth
from app.auth import Customer, current_customer, get_conn
from app.config import settings
from app.security import new_totp_secret, totp_uri, totp_verify
from app.services.audit import audit

router = APIRouter(prefix="/auth", tags=["auth"])


def _handle_from(name: str) -> str:
    h = re.sub(r"[^a-z0-9_]", "", name.lower().replace(" ", "_"))[:24] or "user"
    return h if len(h) >= 2 else h + "_1"


async def upsert_customer(
    conn: AsyncConnection, *, name: str, discord_id: str | None, role: str = "customer"
) -> tuple[object, bool]:
    """Find by discord_id (or handle for dev login); otherwise create with a free handle and
    open a checking and savings account. Returns (customer_id, created)."""
    from app.services import accounts as accts

    if discord_id:
        row = (
            await conn.execute(
                text("SELECT customer_id FROM customers WHERE discord_id = :d"), {"d": discord_id}
            )
        ).first()
    else:
        row = (
            await conn.execute(
                text("SELECT customer_id FROM customers WHERE handle = :h AND discord_id IS NULL"),
                {"h": _handle_from(name)},
            )
        ).first()
    if row:
        return row[0], False
    base = _handle_from(name)
    handle = base
    for n in range(2, 100):
        taken = (
            await conn.execute(text("SELECT 1 FROM customers WHERE handle = :h"), {"h": handle})
        ).first()
        if not taken:
            break
        handle = f"{base}_{n}"
    cid = (
        await conn.execute(
            text(
                "INSERT INTO customers (discord_id, handle, display_name, role) "
                "VALUES (:d, :h, :n, :r) RETURNING customer_id"
            ),
            {"d": discord_id, "h": handle, "n": name[:40], "r": role},
        )
    ).scalar_one()
    await accts.open_account(conn, owner_kind="customer", owner_id=str(cid), kind="checking")
    await accts.open_account(
        conn, owner_kind="customer", owner_id=str(cid), kind="savings", apy="0.02"
    )
    await audit(
        conn, actor_kind="system", actor_id=None, action="customer.created", target=str(cid)
    )
    return cid, True


def _me(c: Customer) -> dict:
    return {
        "customer_id": str(c.customer_id),
        "handle": c.handle,
        "display_name": c.display_name,
        "role": c.role,
        "totp_enabled": c.totp_enabled,
    }


@router.get("/config")
async def config() -> dict:
    return {
        "discord": bool(settings.discord_client_id),
        "dev_login": settings.dev_login,
        "currency": settings.currency,
        "step_up_threshold": settings.step_up_threshold,
    }


@router.get("/me")
async def me(customer: Customer = Depends(current_customer)) -> dict:
    return _me(customer)


class DevLogin(BaseModel):
    name: str = Field(min_length=2, max_length=40)


@router.post("/dev-login")
async def dev_login(
    body: DevLogin, request: Request, response: Response, conn: AsyncConnection = Depends(get_conn)
) -> dict:
    if not settings.dev_login:
        raise HTTPException(404, "not found")
    cid, _ = await upsert_customer(conn, name=body.name.strip(), discord_id=None)
    auth.set_cookie(response, await auth.create_session(conn, cid, request))
    return {"ok": True}


@router.post("/logout")
async def logout(
    request: Request, response: Response, conn: AsyncConnection = Depends(get_conn)
) -> dict:
    from app.security import sha256_hex

    tok = request.cookies.get(auth.COOKIE)
    if tok:
        await conn.execute(
            text("DELETE FROM sessions WHERE token_hash = :h"), {"h": sha256_hex(tok)}
        )
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


# --- Discord OAuth -------------------------------------------------------------------------

DISCORD_API = "https://discord.com/api"


@router.get("/discord/login")
async def discord_login() -> RedirectResponse:
    if not settings.discord_client_id:
        raise HTTPException(404, "discord login not configured")
    state = secrets.token_urlsafe(16)
    qs = urlencode(
        {
            "client_id": settings.discord_client_id,
            "redirect_uri": f"{settings.public_url}/auth/discord/callback",
            "response_type": "code",
            "scope": "identify",
            "state": state,
        }
    )
    resp = RedirectResponse(f"{DISCORD_API}/oauth2/authorize?{qs}")
    resp.set_cookie(
        "bank_oauth_state",
        state,
        max_age=600,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/auth/discord",
    )
    return resp


@router.get("/discord/callback")
async def discord_callback(
    request: Request, code: str, state: str, conn: AsyncConnection = Depends(get_conn)
) -> RedirectResponse:
    expected = request.cookies.get("bank_oauth_state")
    if not expected or not secrets.compare_digest(expected, state):
        raise HTTPException(400, "bad oauth state")
    async with httpx.AsyncClient(timeout=10) as http:
        tok = await http.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "client_id": settings.discord_client_id,
                "client_secret": settings.discord_client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": f"{settings.public_url}/auth/discord/callback",
            },
        )
        if tok.status_code != 200:
            raise HTTPException(400, "discord token exchange failed")
        user = await http.get(
            f"{DISCORD_API}/users/@me",
            headers={"authorization": f"Bearer {tok.json()['access_token']}"},
        )
        if user.status_code != 200:
            raise HTTPException(400, "discord identity lookup failed")
    u = user.json()
    admins = {x.strip() for x in settings.admin_discord_ids.split(",") if x.strip()}
    cid, _ = await upsert_customer(
        conn,
        name=u.get("global_name") or u["username"],
        discord_id=u["id"],
        role="admin" if u["id"] in admins else "customer",
    )
    if u["id"] in admins:
        await conn.execute(
            text("UPDATE customers SET role='admin' WHERE customer_id=:c"), {"c": cid}
        )
    resp = RedirectResponse("/", status_code=303)
    auth.set_cookie(resp, await auth.create_session(conn, cid, request))
    resp.delete_cookie("bank_oauth_state", path="/auth/discord")
    return resp


# --- TOTP enrolment ------------------------------------------------------------------------


@router.post("/totp/enroll")
async def totp_enroll(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    if customer.totp_enabled:
        raise HTTPException(409, "2fa already enabled")
    secret = new_totp_secret()
    await conn.execute(
        text("UPDATE customers SET totp_secret = :s WHERE customer_id = :c"),
        {"s": secret, "c": customer.customer_id},
    )
    return {"secret": secret, "uri": totp_uri(secret, customer.handle)}


class Code(BaseModel):
    code: str = Field(min_length=6, max_length=6)


@router.post("/totp/confirm")
async def totp_confirm(
    body: Code,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    secret = (
        await conn.execute(
            text("SELECT totp_secret FROM customers WHERE customer_id = :c"),
            {"c": customer.customer_id},
        )
    ).scalar_one()
    if not secret or not totp_verify(secret, body.code):
        raise HTTPException(400, "wrong code")
    await conn.execute(
        text("UPDATE customers SET totp_enabled = TRUE WHERE customer_id = :c"),
        {"c": customer.customer_id},
    )
    await audit(
        conn, actor_kind="customer", actor_id=str(customer.customer_id), action="totp.enabled"
    )
    return {"ok": True}
