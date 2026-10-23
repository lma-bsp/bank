import re
import secrets
from dataclasses import replace
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import auth, db, ratelimit
from app.auth import Customer, client_ip, current_customer, get_conn
from app.config import settings
from app.services import discord, twofa
from app.services.audit import audit, audit_detached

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
    await accts.open_account(conn, owner_kind="customer", owner_id=str(cid), kind="savings")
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
        "discord": c.discord_id is not None,
        "visible": c.visible,
        "advised": c.advised,
    }


def _limit(request: Request) -> None:
    ratelimit.hit(f"auth:{client_ip(request)}", limit=settings.auth_rate_per_minute)


@router.get("/config")
async def config(conn: AsyncConnection = Depends(get_conn)) -> dict:
    from app.services import settings_admin

    return {
        "discord": bool(settings.discord_client_id),
        "dev_login": settings.dev_login,
        "currency": settings.currency,
        "step_up_threshold": settings.step_up_threshold,
        "disabled_pages": sorted(await settings_admin.disabled_pages(conn)),
        # Balance notes (app/notecodec.py): shown in the onboarding advisement and on Security.
        "notes": {"on": bool(settings.note_key), **await settings_admin.note_schedule(conn)},
        "own_transfers": (await settings_admin.own_transfers(conn))["enabled"],
        "exchange": await settings_admin.exchange_settings(conn),
    }


@router.get("/me")
async def me(request: Request, customer: Customer = Depends(current_customer)) -> dict:
    # Same as the Exchange: someone who gets the blacklist role is signed out everywhere.
    if customer.discord_id and await discord.is_blacklisted(customer.discord_id) is True:
        async with db.engine.begin() as c2:  # own connection: survives the 403 rollback
            await c2.execute(
                text("DELETE FROM sessions WHERE customer_id = :c"), {"c": customer.customer_id}
            )
        await audit_detached(
            actor_kind="customer",
            actor_id=str(customer.customer_id),
            action="sec.blacklisted",
            target=customer.discord_id,
            detail={"at": "session"},
            request=request,
        )
        raise HTTPException(403, "blacklisted")
    return _me(customer)


class Prefs(BaseModel):
    visible: bool


@router.patch("/me")
async def update_me(
    body: Prefs,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await conn.execute(
        text("UPDATE customers SET visible = :v WHERE customer_id = :c"),
        {"v": body.visible, "c": customer.customer_id},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="customer.visibility",
        target=str(customer.customer_id),
        detail={"visible": body.visible},
    )
    return _me(replace(customer, visible=body.visible))


@router.post("/me/advised")
async def acknowledge_advisement(
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    """The customer read the onboarding advisement (what the bank is, 2FA, the weekly balance
    notes and who can read them). Recorded once; the console shows the advisement until then."""
    await conn.execute(
        text(
            "UPDATE customers SET advised_ts = COALESCE(advised_ts, now()) WHERE customer_id = :c"
        ),
        {"c": customer.customer_id},
    )
    if not customer.advised:
        await audit(
            conn,
            actor_kind="customer",
            actor_id=str(customer.customer_id),
            action="customer.advised",
            target=str(customer.customer_id),
            detail={},
        )
    return _me(replace(customer, advised=True))


class DevLogin(BaseModel):
    name: str = Field(min_length=2, max_length=40)


@router.post("/dev-login")
async def dev_login(
    body: DevLogin, request: Request, response: Response, conn: AsyncConnection = Depends(get_conn)
) -> dict:
    if not settings.dev_login:
        raise HTTPException(404, "not found")
    cid, _ = await upsert_customer(conn, name=body.name.strip(), discord_id=None)
    # The prototype login has no second factor and nothing in front of the app gates it: dev only.
    auth.set_cookie(response, await auth.create_session(conn, cid, request, twofa_verified=True))
    return {"ok": True}


@router.post("/logout")
async def logout(
    request: Request, response: Response, conn: AsyncConnection = Depends(get_conn)
) -> dict:
    from app.security import sha256_hex

    tok = request.cookies.get(auth.COOKIE)
    if tok:
        cid = (
            await conn.execute(
                text("DELETE FROM sessions WHERE token_hash = :h RETURNING customer_id"),
                {"h": sha256_hex(tok)},
            )
        ).scalar()
        if cid is not None:
            await audit(
                conn, actor_kind="customer", actor_id=str(cid), action="logout", request=request
            )
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


# --- Discord OAuth + 2FA (the Exchange's flow) ---------------------------------------------
#
# 1. /discord/login       -> Discord consent (scope identify, single-use 5 minute state)
# 2. /discord/callback    -> identity, blacklist gate, customer, code DM'd by the bot.
#                            Redirects to /accounts#2fa=<challenge_id>. No session yet.
# 3. POST /2fa/verify     -> code checked, session cookie issued
#    POST /2fa/resend     -> new code (3 per 10 minutes)
# Failures redirect to /accounts#login_error=<code>.

STATE_COOKIE = "bank_oauth_state"


@router.get("/discord/login")
async def discord_login(request: Request, conn: AsyncConnection = Depends(get_conn)):
    if not settings.discord_client_id:
        raise HTTPException(404, "discord login not configured")
    _limit(request)
    state = secrets.token_urlsafe(32)
    await conn.execute(text("INSERT INTO oauth_states (state) VALUES (:s)"), {"s": state})
    qs = urlencode(
        {
            "client_id": settings.discord_client_id,
            "redirect_uri": discord.redirect_uri(),
            "response_type": "code",
            "scope": "identify",
            "state": state,
        }
    )
    resp = RedirectResponse(f"https://discord.com/api/oauth2/authorize?{qs}")
    # Also bound to this browser, so a state minted by someone else cannot be completed here.
    resp.set_cookie(
        STATE_COOKIE,
        state,
        max_age=300,
        httponly=True,
        secure=settings.public_url.startswith("https"),
        samesite="lax",
        path="/auth/discord",
    )
    return resp


def _back(fragment: dict) -> RedirectResponse:
    resp = RedirectResponse(f"/accounts#{urlencode(fragment)}", status_code=303)
    resp.delete_cookie(STATE_COOKIE, path="/auth/discord")
    return resp


async def _fail(
    conn: AsyncConnection, request: Request, reason: str, discord_id: str | None = None
) -> RedirectResponse:
    """Failed sign-in: logged on the request's connection (the redirect commits it; a second
    pooled connection here would let anonymous callers exhaust the pool), then back to the
    console with the error code."""
    await audit(
        conn,
        actor_kind="anonymous",
        actor_id=None,
        action="sec.login_failed",
        target=discord_id,
        detail={"reason": reason},
        request=request,
    )
    return _back({"login_error": reason})


@router.get("/discord/callback")
async def discord_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    conn: AsyncConnection = Depends(get_conn),
) -> RedirectResponse:
    _limit(request)
    if error or not code or not state:
        return await _fail(conn, request, "discord_denied")
    bound = request.cookies.get(STATE_COOKIE)
    fresh = (
        await conn.execute(
            text("DELETE FROM oauth_states WHERE state = :s RETURNING expires_ts > now()"),
            {"s": state},
        )
    ).scalar()
    if not fresh or not bound or not secrets.compare_digest(bound, state):
        return await _fail(conn, request, "bad_state")
    u = await discord.exchange_identity(code)
    if u is None:
        return await _fail(conn, request, "discord_failed")

    blacklisted = await discord.is_blacklisted(u["id"], fresh=True)
    if blacklisted is None:
        return await _fail(conn, request, "twofa_bot_unavailable", u["id"])
    if blacklisted:
        await audit(
            conn,
            actor_kind="anonymous",
            actor_id=None,
            action="sec.blacklisted",
            target=u["id"],
            detail={"at": "login"},
            request=request,
        )
        return _back({"login_error": "blacklisted"})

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
    status = (
        await conn.execute(text("SELECT status FROM customers WHERE customer_id=:c"), {"c": cid})
    ).scalar_one()
    if status != "active":
        return await _fail(conn, request, "account_" + status, u["id"])

    challenge_id, delivery = await twofa.issue(
        conn, customer_id=cid, discord_id=u["id"], purpose=twofa.LOGIN, request=request
    )
    if challenge_id is None:
        return await _fail(conn, request, twofa.delivery_error(delivery).detail, u["id"])
    return _back({"2fa": challenge_id, "expires_in": twofa.CODE_TTL_SECONDS})


class Verify(BaseModel):
    challenge_id: str = Field(min_length=10, max_length=100)
    code: str = Field(min_length=6, max_length=6)


@router.post("/2fa/verify")
async def twofa_verify(
    body: Verify, request: Request, response: Response, conn: AsyncConnection = Depends(get_conn)
) -> dict:
    _limit(request)
    v = await twofa.verify(
        conn, body.challenge_id, body.code, purposes=(twofa.LOGIN,), request=request
    )
    status = (
        await conn.execute(
            text("SELECT status FROM customers WHERE customer_id=:c"), {"c": v.customer_id}
        )
    ).scalar_one()
    if status != "active":
        raise HTTPException(403, f"account {status}")
    auth.set_cookie(
        response, await auth.create_session(conn, v.customer_id, request, twofa_verified=True)
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(v.customer_id),
        action="login",
        detail={"ip": client_ip(request)},
        request=request,
    )
    return {"ok": True}


class Resend(BaseModel):
    challenge_id: str = Field(min_length=10, max_length=100)


@router.post("/2fa/resend")
async def twofa_resend(
    body: Resend, request: Request, conn: AsyncConnection = Depends(get_conn)
) -> dict:
    _limit(request)
    new_id = await twofa.resend(conn, body.challenge_id, purposes=(twofa.LOGIN,), request=request)
    return {"twofa_required": True, "challenge_id": new_id, "expires_in": twofa.CODE_TTL_SECONDS}
