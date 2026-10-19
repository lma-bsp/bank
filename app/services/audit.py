import json
import logging
import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

log = logging.getLogger("bank.audit")

# throttle key -> monotonic time of the last write; bounded so a flood cannot grow it forever
_recent: dict[str, float] = {}
_RECENT_MAX = 10_000


def _origin(request) -> tuple[str | None, str | None]:
    if request is None:
        return None, None
    from app.auth import client_ip  # lazy: app.auth imports services that import this module

    return client_ip(request), (request.headers.get("user-agent") or "")[:200] or None


async def audit(
    conn: AsyncConnection,
    *,
    actor_kind: str,
    actor_id: str | None,
    action: str,
    target: str | None = None,
    detail: dict | None = None,
    request=None,
) -> None:
    """Written on the caller's connection so it commits or rolls back with the action."""
    ip, ua = _origin(request)
    await conn.execute(
        text(
            "INSERT INTO audit_log (actor_kind, actor_id, action, target, detail, ip, user_agent) "
            "VALUES (:k, :i, :a, :t, CAST(:d AS jsonb), :ip, :ua)"
        ),
        {
            "k": actor_kind,
            "i": actor_id,
            "a": action,
            "t": target,
            "d": json.dumps(detail or {}, default=str),
            "ip": ip,
            "ua": ua,
        },
    )


def _throttled(key: str, every: float) -> bool:
    now = time.monotonic()
    if now - _recent.get(key, float("-inf")) < every:
        return True
    if len(_recent) >= _RECENT_MAX:
        _recent.clear()
    _recent[key] = now
    return False


async def audit_detached(
    *,
    actor_kind: str,
    actor_id: str | None,
    action: str,
    target: str | None = None,
    detail: dict | None = None,
    request=None,
    throttle: str | None = None,
    every: float = 60,
) -> None:
    """Own connection and commit, so the row survives the request rolling back (failed logins,
    refused codes, 429s). Never raises: losing a log row must not mask the real error."""
    if throttle and _throttled(throttle, every):
        return
    from app import db

    try:
        async with db.engine.begin() as c2:
            await audit(
                c2,
                actor_kind=actor_kind,
                actor_id=actor_id,
                action=action,
                target=target,
                detail=detail,
                request=request,
            )
    except Exception:
        log.exception("audit_detached failed for %s", action)
