"""Signed webhook outbox. Delivery connects to a validated public IP only (SSRF guard)."""

import ipaddress
import json
import secrets
import socket
from urllib.parse import urlparse

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import db
from app.config import settings
from app.security import sign_body

MAX_ATTEMPTS = 8


def validate_url(url: str) -> None:
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname:
        raise ValueError("webhook url must be https")
    if u.username or u.password:
        raise ValueError("credentials in url not allowed")


def _resolve_public(host: str, port: int) -> str:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if settings.allow_private_webhooks:
            return str(ip)
        if not ip.is_global:
            continue
        return str(ip)
    raise ValueError("webhook host does not resolve to a public address")


async def register(conn: AsyncConnection, owner_kind: str, owner_id: str, url: str) -> dict:
    validate_url(url)
    secret = "whsec_" + secrets.token_urlsafe(24)
    eid = (
        await conn.execute(
            text(
                "INSERT INTO webhook_endpoints (owner_kind, owner_id, url, secret) "
                "VALUES (:k,:i,:u,:s) RETURNING endpoint_id"
            ),
            {"k": owner_kind, "i": owner_id, "u": url, "s": secret},
        )
    ).scalar_one()
    return {"endpoint_id": str(eid), "secret": secret, "note": "secret shown once"}


async def emit(
    conn: AsyncConnection, owner_kind: str, owner_id: str, type_: str, payload: dict
) -> int:
    r = await conn.execute(
        text(
            "INSERT INTO webhook_events (endpoint_id, type, payload) "
            "SELECT endpoint_id, :t, CAST(:p AS jsonb) FROM webhook_endpoints "
            "WHERE owner_kind=:k AND owner_id=:i AND enabled"
        ),
        {"t": type_, "p": json.dumps(payload), "k": owner_kind, "i": owner_id},
    )
    return r.rowcount


async def deliver_due(limit: int = 20) -> int:
    """Send due events. Each event is its own transaction so one bad endpoint cannot block others."""
    async with db.engine.begin() as conn:
        ids = [
            r[0]
            for r in (
                await conn.execute(
                    text(
                        "SELECT event_id FROM webhook_events WHERE status='pending' "
                        "AND next_attempt_ts <= now() ORDER BY next_attempt_ts LIMIT :l"
                    ),
                    {"l": limit},
                )
            ).all()
        ]
    sent = 0
    for eid in ids:
        async with db.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT e.type, e.payload, e.attempts, w.url, w.secret FROM webhook_events e "
                        "JOIN webhook_endpoints w USING (endpoint_id) "
                        "WHERE e.event_id=:e AND e.status='pending' FOR UPDATE OF e SKIP LOCKED"
                    ),
                    {"e": eid},
                )
            ).first()
            if row is None:
                continue
            ok, err = await _post(row[3], row[4], eid, row[0], row[1])
            attempts = row[2] + 1
            if ok:
                sent += 1
                await conn.execute(
                    text(
                        "UPDATE webhook_events SET status='delivered', attempts=:a, "
                        "delivered_ts=now(), last_error=NULL WHERE event_id=:e"
                    ),
                    {"a": attempts, "e": eid},
                )
            else:
                status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
                await conn.execute(
                    text(
                        "UPDATE webhook_events SET status=:s, attempts=:a, last_error=:err, "
                        "next_attempt_ts = now() + make_interval(secs => :d) WHERE event_id=:e"
                    ),
                    {
                        "s": status,
                        "a": attempts,
                        "err": err[:300],
                        "d": float(30 * 2**attempts),
                        "e": eid,
                    },
                )
    return sent


def sign_event(secret: str, event_id, type_: str, payload: dict, ts: str) -> tuple[bytes, dict]:
    """The exact body and headers sent to a subscriber (pure, so it can be tested)."""
    body = json.dumps({"id": str(event_id), "type": type_, "data": payload}).encode()
    return body, {
        "content-type": "application/json",
        "x-bank-timestamp": ts,
        "x-bank-signature": sign_body(secret, body, ts),
        "x-bank-event-id": str(event_id),
    }


async def _post(url: str, secret: str, event_id, type_: str, payload: dict) -> tuple[bool, str]:
    import time

    try:
        u = urlparse(url)
        port = u.port or 443
        ip = _resolve_public(u.hostname, port)
        ts = str(int(time.time()))
        body, headers = sign_event(secret, event_id, type_, payload, ts)
        target = u._replace(netloc=f"{ip}:{port}" if ":" not in ip else f"[{ip}]:{port}").geturl()
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as http:
            r = await http.post(
                target,
                content=body,
                headers={**headers, "host": u.hostname},
                extensions={"sni_hostname": u.hostname},
            )
        return (200 <= r.status_code < 300), f"http {r.status_code}"
    except Exception as e:  # network, DNS, TLS, or policy errors all mean "retry later"
        return False, f"{type(e).__name__}: {e}"
