"""Operator commands. Run inside the api container:  python -m app.cli make-admin <handle>"""

import asyncio
import sys

from sqlalchemy import text

from app import db


async def make_admin(handle: str, revoke: bool = False) -> None:
    async with db.engine.begin() as conn:
        r = await conn.execute(
            text("UPDATE customers SET role = :r WHERE handle = :h"),
            {"r": "customer" if revoke else "admin", "h": handle.lstrip("@").lower()},
        )
        if r.rowcount == 0:
            sys.exit(f"no customer with handle {handle}")
        await conn.execute(
            text("INSERT INTO audit_log (actor_kind, action, target) VALUES ('operator', :a, :t)"),
            {"a": "admin.revoked" if revoke else "admin.granted", "t": handle},
        )
    print(("revoked admin from " if revoke else "granted admin to ") + handle)


def main() -> None:
    args = sys.argv[1:]
    if len(args) == 2 and args[0] in ("make-admin", "revoke-admin"):
        asyncio.run(make_admin(args[1], revoke=args[0] == "revoke-admin"))
    else:
        sys.exit("usage: python -m app.cli make-admin|revoke-admin <handle>")


if __name__ == "__main__":
    main()
