"""2FA codes DM'd on Discord, same rules as the Exchange.

6 digits, 5 minutes, 5 wrong tries per code, at most 3 codes per purpose per 10 minutes through
resend. Only a hash is stored; the plaintext exists only in the DM. A code is accepted only by
the flow that minted it (`purpose`)."""

import hashlib
import json
import logging
import secrets
from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import db
from app.auth import client_ip
from app.services import discord
from app.services.audit import audit

log = logging.getLogger("bank.twofa")

CODE_LENGTH = 6
CODE_TTL_SECONDS = 300
MAX_ATTEMPTS = 5
RESEND_WINDOW_SECONDS = 600
MAX_RESENDS_PER_WINDOW = 3
# Admins confirm every sensitive action with a fresh code, so a working session mints codes
# far faster than a customer resending a login code does.
ADMIN_MAX_RESENDS_PER_WINDOW = 30

LOGIN = "login"
STEP_UP = (
    "transfer",
    "withdrawal",
    "invoice",
    "minecraft_unlink",
    "account_close",
    "schedule",
    "checkout",
    "exchange_link",  # link or unlink the Exchange (app/services/exchange_link.py)
    "exchange_pull",  # ask the Exchange to pay out to BANK. (always confirmed, any amount)
    "exchange_consent",  # assent to TSE holdings securing a loan
)
ADMIN_ACTION = "admin_action"  # confirmed through headers on the retried request, never /confirm


async def check_budget(conn: AsyncConnection, customer_id, purpose: str) -> None:
    """At most MAX_RESENDS_PER_WINDOW codes per purpose per window (ADMIN_MAX_RESENDS_PER_WINDOW
    for admin actions), counting fresh challenges too: an attacker with a session could otherwise
    mint unlimited codes to guess at (and flood the victim's DMs)."""
    recent = (
        await conn.execute(
            text(
                "SELECT count(*) FROM twofa_challenges WHERE customer_id = :c AND purpose = :p "
                "AND created_ts >= now() - make_interval(secs => :w)"
            ),
            {"c": customer_id, "p": purpose, "w": RESEND_WINDOW_SECONDS},
        )
    ).scalar_one()
    cap = ADMIN_MAX_RESENDS_PER_WINDOW if purpose == ADMIN_ACTION else MAX_RESENDS_PER_WINDOW
    if recent >= cap:
        raise HTTPException(429, "resend_rate_limit")


@dataclass(frozen=True)
class Verified:
    customer_id: object
    discord_id: str
    purpose: str
    payload: dict


def _hash(challenge_id: str, code: str) -> str:
    return hashlib.sha256(f"{challenge_id}:{code}".encode()).hexdigest()


def _message(purpose: str, code: str, context: str) -> str:
    mins = CODE_TTL_SECONDS // 60
    if purpose == LOGIN:
        return (
            f"**Bank login code: `{code}`**\n"
            f"This code expires in {mins} minutes.\n"
            "If you didn't try to log in, ignore this message and rotate your Discord password."
        )
    return (
        f"**Bank confirmation code: `{code}`**\n"
        f"This authorises {context}.\n"
        f"The code expires in {mins} minutes.\n"
        "**If you did not request this, do NOT share this code** "
        "— someone may have access to your account. Contact staff immediately."
    )


def delivery_error(status: str) -> HTTPException:
    if status == discord.BLOCKED:
        return HTTPException(403, "twofa_dm_blocked")
    return HTTPException(503, "twofa_bot_unavailable")


async def issue(
    conn: AsyncConnection,
    *,
    customer_id,
    discord_id: str,
    purpose: str,
    request: Request | None,
    payload: dict | None = None,
    context: str = "",
) -> tuple[str | None, str]:
    """Store a challenge and DM its code. Returns (challenge_id, delivery status); on anything
    but DELIVERED the challenge is deleted again and the id is None (fail closed)."""
    await check_budget(conn, customer_id, purpose)
    challenge_id = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(10**CODE_LENGTH):0{CODE_LENGTH}d}"
    await conn.execute(
        text(
            "INSERT INTO twofa_challenges (challenge_id, customer_id, discord_id, code_hash, "
            "purpose, payload, context, max_attempts, expires_ts, ip_address, user_agent) "
            "VALUES (:i, :c, :d, :h, :p, CAST(:pl AS jsonb), :ctx, :m, "
            "now() + make_interval(secs => :ttl), :ip, :ua)"
        ),
        {
            "i": challenge_id,
            "c": customer_id,
            "d": discord_id,
            "h": _hash(challenge_id, code),
            "p": purpose,
            "pl": json.dumps(payload or {}),
            "ctx": context,
            "m": MAX_ATTEMPTS,
            "ttl": CODE_TTL_SECONDS,
            "ip": client_ip(request) if request else None,
            "ua": (request.headers.get("user-agent") or "")[:200] if request else None,
        },
    )
    status = await discord.send_dm(discord_id, _message(purpose, code, context))
    if status != discord.DELIVERED:
        await conn.execute(
            text("DELETE FROM twofa_challenges WHERE challenge_id = :i"), {"i": challenge_id}
        )
        return None, status
    return challenge_id, status


async def resend(
    conn: AsyncConnection,
    challenge_id: str,
    *,
    purposes: tuple[str, ...],
    request: Request,
    customer_id=None,
) -> str:
    """New code for an unconsumed challenge (it may have expired). The old one stays valid if
    the new DM cannot be delivered."""
    row = (
        await conn.execute(
            text(
                "SELECT customer_id, discord_id, purpose, payload, context FROM twofa_challenges "
                "WHERE challenge_id = :i AND consumed_ts IS NULL"
            ),
            {"i": challenge_id},
        )
    ).first()
    if row is None or row[2] not in purposes or (customer_id and row[0] != customer_id):
        raise HTTPException(404, "unknown")
    new_id, status = await issue(  # issue() enforces the per-window budget
        conn,
        customer_id=row[0],
        discord_id=row[1],
        purpose=row[2],
        request=request,
        payload=row[3],
        context=row[4],
    )
    if new_id is None:
        raise delivery_error(status)
    # Retired, not deleted: it must keep counting towards the resend limit above. (The Exchange
    # deletes it, which keeps that count at 1 and makes resends unlimited.)
    await conn.execute(
        text("UPDATE twofa_challenges SET consumed_ts = now() WHERE challenge_id = :i"),
        {"i": challenge_id},
    )
    return new_id


async def verify(
    conn: AsyncConnection,
    challenge_id: str,
    code: str,
    *,
    purposes: tuple[str, ...],
    customer_id=None,
    request=None,
) -> Verified:
    """Consume the challenge or raise 401 bad_code / 429 too_many_attempts /
    410 expired|already_used|unknown.

    A purpose (or owner) mismatch looks exactly like a missing challenge and burns no attempt,
    so probing someone else's challenge id learns nothing and cannot lock it."""
    # No row lock: a wrong code is counted on a second connection (so it survives the request
    # rollback), which would wait forever on a lock held here. Single use is the atomic UPDATE.
    row = (
        await conn.execute(
            text(
                "SELECT customer_id, discord_id, purpose, payload, code_hash, attempts, "
                "max_attempts, consumed_ts IS NOT NULL, expires_ts <= now() "
                "FROM twofa_challenges WHERE challenge_id = :i"
            ),
            {"i": challenge_id},
        )
    ).first()
    if row is None or row[2] not in purposes or (customer_id and row[0] != customer_id):
        raise HTTPException(410, "unknown")
    if row[7]:
        raise HTTPException(410, "already_used")
    if row[8]:
        raise HTTPException(410, "expired")
    if row[5] >= row[6]:
        raise HTTPException(429, "too_many_attempts")
    if not secrets.compare_digest(_hash(challenge_id, code.strip()), row[4]):
        async with db.engine.begin() as c2:
            attempts = (
                await c2.execute(
                    text(
                        "UPDATE twofa_challenges SET attempts = attempts + 1 "
                        "WHERE challenge_id = :i RETURNING attempts"
                    ),
                    {"i": challenge_id},
                )
            ).scalar_one()
            # Same connection as the count, so the log row survives the rollback with it; in a
            # savepoint so a failed log row can never undo the attempt count.
            try:
                async with c2.begin_nested():
                    await audit(
                        c2,
                        actor_kind="anonymous" if row[2] == LOGIN else "customer",
                        actor_id=None if row[2] == LOGIN else str(row[0]),
                        action="sec.code_locked" if attempts >= row[6] else "sec.bad_code",
                        target=str(row[0]),
                        detail={"purpose": row[2], "attempts": attempts},
                        request=request,
                    )
            except Exception:
                log.exception("bad-code audit failed")
        if attempts >= row[6]:
            raise HTTPException(429, "too_many_attempts")
        raise HTTPException(401, "bad_code")
    won = (
        await conn.execute(
            text(
                "UPDATE twofa_challenges SET consumed_ts = now() WHERE challenge_id = :i "
                "AND consumed_ts IS NULL AND attempts < max_attempts RETURNING 1"
            ),
            {"i": challenge_id},
        )
    ).first()
    if won is None:
        raise HTTPException(410, "already_used")
    return Verified(row[0], row[1], row[2], row[3])
