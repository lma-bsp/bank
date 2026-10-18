import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def audit(
    conn: AsyncConnection,
    *,
    actor_kind: str,
    actor_id: str | None,
    action: str,
    target: str | None = None,
    detail: dict | None = None,
) -> None:
    """Written on the caller's connection so it commits or rolls back with the action."""
    await conn.execute(
        text(
            "INSERT INTO audit_log (actor_kind, actor_id, action, target, detail) "
            "VALUES (:k, :i, :a, :t, CAST(:d AS jsonb))"
        ),
        {"k": actor_kind, "i": actor_id, "a": action, "t": target, "d": json.dumps(detail or {})},
    )
