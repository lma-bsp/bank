"""Operator commands. Run inside the api container:  python -m app.cli make-admin <handle>"""

import asyncio
import json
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


async def notes_export(path: str) -> None:
    """Dump the DC payout account's outgoing history (which carries the balance notes) as JSON,
    for `app/notecodec.py recover`. Needs only the DC token, not the database."""
    from app.services import dc_treasury as dc

    if not dc.configured():
        sys.exit("DC Treasury is not configured (BANK_DC_TOKEN / BANK_DC_ACCOUNT_ID)")
    items, complete = await dc.DcTreasuryRail().payout_history(None)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=1)
    note = "" if complete else f" (stopped at {dc.MAX_PAGES} pages: older history not included)"
    print(f"wrote {len(items)} payouts to {path}{note}")


def main() -> None:
    args = sys.argv[1:]
    if len(args) == 2 and args[0] in ("make-admin", "revoke-admin"):
        asyncio.run(make_admin(args[1], revoke=args[0] == "revoke-admin"))
    elif len(args) == 2 and args[0] == "notes-export":
        asyncio.run(notes_export(args[1]))
    else:
        sys.exit(
            "usage: python -m app.cli make-admin|revoke-admin <handle>\n"
            "       python -m app.cli notes-export <file.json>"
        )


if __name__ == "__main__":
    main()
