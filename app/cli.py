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


async def ensure_exchange(webhook_url: str | None) -> None:
    """Create (or confirm) the Exchange's partner client and settlement account. Prints JSON;
    the secret appears only on the run that creates the client."""
    from fastapi import HTTPException

    from app.services import partners

    try:
        async with db.engine.begin() as conn:
            out = await partners.ensure_exchange(
                conn, actor_kind="operator", actor_id=None, webhook_url=webhook_url
            )
    except HTTPException as e:
        sys.exit(f"ensure-exchange failed: {e.detail}")
    print(json.dumps(out, indent=1))


async def backfill_exchange() -> None:
    """Set the Exchange's account from the firm's DC history: everything in TSEGovtBank before the
    bank's first deposit is its opening balance, then its own moves since (rails.exchange_opening).
    Safe to re-run."""
    from app.services import dc_treasury as dc
    from app.services import rails

    if not dc.configured():
        sys.exit("DC Treasury is not configured (BANK_DC_TOKEN / BANK_DC_ACCOUNT_ID)")
    items, complete = await dc.DcTreasuryRail().full_history()
    if not complete:
        sys.exit(f"history walk stopped at {dc.MAX_PAGES} pages; nothing recorded")
    try:
        async with db.engine.begin() as conn:
            out = await rails.exchange_opening(conn, items, "dc_treasury")
            await conn.execute(
                text(
                    "INSERT INTO audit_log (actor_kind, action, target, detail) "
                    "VALUES ('operator', 'exchange.backfilled', 'exchange', CAST(:d AS jsonb))"
                ),
                {"d": json.dumps(out)},
            )
    except ValueError as e:
        sys.exit(f"backfill-exchange: {e}")
    print(json.dumps(out, indent=1))


def main() -> None:
    args = sys.argv[1:]
    if len(args) == 2 and args[0] in ("make-admin", "revoke-admin"):
        asyncio.run(make_admin(args[1], revoke=args[0] == "revoke-admin"))
    elif len(args) == 2 and args[0] == "notes-export":
        asyncio.run(notes_export(args[1]))
    elif len(args) in (1, 2) and args[0] == "ensure-exchange":
        asyncio.run(ensure_exchange(args[1] if len(args) == 2 else None))
    elif args == ["backfill-exchange"]:
        asyncio.run(backfill_exchange())
    else:
        sys.exit(
            "usage: python -m app.cli make-admin|revoke-admin <handle>\n"
            "       python -m app.cli notes-export <file.json>\n"
            "       python -m app.cli ensure-exchange [webhook_url]\n"
            "       python -m app.cli backfill-exchange"
        )


if __name__ == "__main__":
    main()
