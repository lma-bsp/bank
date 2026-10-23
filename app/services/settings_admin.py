"""Admin-tunable settings: pages that can be switched off, account products, withdrawal methods,
the weekly balance note schedule, moving money between your own accounts."""

import json
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# Accounts, Security and Admin cannot be switched off.
PAGES = ("cards", "loans", "business", "withdraw", "support", "exchange")
PRODUCT_KINDS = ("checking", "savings")
# Product fields copied onto every account of the type (the rest are read when charged).
ACCOUNT_TERMS = ("interest_rate_apy", "daily_out_limit", "overdraft_limit", "overdraft_apr")
PRODUCT_FIELDS = (
    *ACCOUNT_TERMS,
    "monthly_fee",
    "monthly_fee_waive_min",
    "transfer_fee_flat",
    "transfer_fee_pct",
)
METHOD_FIELDS = ("enabled", "label", "note", "min_amount", "max_amount", "fee_flat", "fee_pct")


def fee(amount: Decimal, flat: Decimal, pct: Decimal) -> Decimal:
    return (Decimal(flat) + Decimal(amount) * Decimal(pct)).quantize(Decimal("0.0001"))


# --- weekly balance note schedule (app/services/notes.py) -----------------------------------

# Off until an admin turns it on: every linked player with money pays 0.01 per note.
NOTE_SCHEDULE_DEFAULT = {"enabled": False, "weekday": 0, "hour": 0}  # weekday 0 = Monday, UTC


async def note_schedule(conn: AsyncConnection) -> dict:
    v = (
        await conn.execute(text("SELECT value FROM bank_settings WHERE key='note_schedule'"))
    ).scalar()
    return {**NOTE_SCHEDULE_DEFAULT, **(v or {})}


async def save_note_schedule(conn: AsyncConnection, sched: dict) -> dict:
    out = {k: sched[k] for k in NOTE_SCHEDULE_DEFAULT}
    await conn.execute(
        text(
            "INSERT INTO bank_settings (key, value) VALUES ('note_schedule', CAST(:v AS jsonb)) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_ts=now()"
        ),
        {"v": json.dumps(out)},
    )
    return out


# --- transfers between a customer's own accounts (POST /api/transfers/own) -----------------

# Off until an admin turns it on.
OWN_TRANSFERS_DEFAULT = {"enabled": False}


async def own_transfers(conn: AsyncConnection) -> dict:
    v = (
        await conn.execute(text("SELECT value FROM bank_settings WHERE key='own_transfers'"))
    ).scalar()
    return {**OWN_TRANSFERS_DEFAULT, **(v or {})}


async def save_own_transfers(conn: AsyncConnection, cfg: dict) -> dict:
    out = {k: cfg[k] for k in OWN_TRANSFERS_DEFAULT}
    await conn.execute(
        text(
            "INSERT INTO bank_settings (key, value) VALUES ('own_transfers', CAST(:v AS jsonb)) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_ts=now()"
        ),
        {"v": json.dumps(out)},
    )
    return out


# --- the Exchange link (app/services/exchange_link.py) --------------------------------------

# All off until an admin turns them on (rollout order: enabled, deposits, pulls, secured_loans).
EXCHANGE_DEFAULT = {"enabled": False, "deposits": False, "pulls": False, "secured_loans": False}


async def exchange_settings(conn: AsyncConnection) -> dict:
    v = (await conn.execute(text("SELECT value FROM bank_settings WHERE key='exchange'"))).scalar()
    return {
        **EXCHANGE_DEFAULT,
        **{k: bool(x) for k, x in (v or {}).items() if k in EXCHANGE_DEFAULT},
    }


async def save_exchange_settings(conn: AsyncConnection, cfg: dict) -> dict:
    out = {k: bool(cfg[k]) for k in EXCHANGE_DEFAULT}
    await conn.execute(
        text(
            "INSERT INTO bank_settings (key, value) VALUES ('exchange', CAST(:v AS jsonb)) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_ts=now()"
        ),
        {"v": json.dumps(out)},
    )
    return out


# --- pages ---------------------------------------------------------------------------------


async def disabled_pages(conn: AsyncConnection) -> set[str]:
    v = (
        await conn.execute(text("SELECT value FROM bank_settings WHERE key='disabled_pages'"))
    ).scalar()
    return set(v or []) & set(PAGES)


async def set_disabled_pages(conn: AsyncConnection, pages: set[str]) -> list[str]:
    out = sorted(pages & set(PAGES))
    await conn.execute(
        text(
            "INSERT INTO bank_settings (key, value) VALUES ('disabled_pages', CAST(:v AS jsonb)) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_ts=now()"
        ),
        {"v": json.dumps(out)},
    )
    return out


# --- account products ----------------------------------------------------------------------


async def get_product(conn: AsyncConnection, kind: str) -> dict | None:
    row = (
        (
            await conn.execute(
                text(f"SELECT {', '.join(PRODUCT_FIELDS)} FROM account_products WHERE kind=:k"),
                {"k": kind},
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


async def list_products(conn: AsyncConnection) -> list[dict]:
    rows = (
        (
            await conn.execute(
                text(
                    f"SELECT kind, {', '.join(PRODUCT_FIELDS)} FROM account_products ORDER BY kind"
                )
            )
        )
        .mappings()
        .all()
    )
    return [{k: (str(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in rows]


async def save_product(conn: AsyncConnection, kind: str, fields: dict) -> int:
    """Update the product and every customer/org account of that type without custom terms.
    Returns how many accounts changed. `fields` keys must come from PRODUCT_FIELDS."""
    assert set(fields) <= set(PRODUCT_FIELDS)
    if fields:
        sets = ", ".join(f"{k}=:{k}" for k in fields)
        await conn.execute(
            text(f"UPDATE account_products SET {sets}, updated_ts=now() WHERE kind=:kind"),
            {**fields, "kind": kind},
        )
    terms = {k: v for k, v in fields.items() if k in ACCOUNT_TERMS}
    if not terms:
        return 0
    sets = ", ".join(f"{k}=:{k}" for k in terms)
    return (
        await conn.execute(
            text(
                f"UPDATE accounts SET {sets} WHERE kind=:kind AND owner_kind IN ('customer','org') "
                "AND NOT custom_terms"
            ),
            {**terms, "kind": kind},
        )
    ).rowcount


async def reset_terms(conn: AsyncConnection, account_id) -> bool:
    """Drop an account's custom terms and copy its product's back. False if it has no product."""
    sets = ", ".join(f"{k}=p.{k}" for k in ACCOUNT_TERMS)
    return (
        await conn.execute(
            text(
                f"UPDATE accounts a SET custom_terms=FALSE, {sets} FROM account_products p "
                "WHERE p.kind=a.kind AND a.account_id=:a"
            ),
            {"a": account_id},
        )
    ).rowcount == 1


# --- withdrawal methods --------------------------------------------------------------------

_DEFAULT_METHOD = {
    "enabled": True,
    "label": None,
    "note": None,
    "min_amount": None,
    "max_amount": None,
    "fee_flat": Decimal(0),
    "fee_pct": Decimal(0),
}


async def get_method(conn: AsyncConnection, rail: str) -> dict:
    row = (
        (
            await conn.execute(
                text(f"SELECT {', '.join(METHOD_FIELDS)} FROM withdrawal_methods WHERE rail=:r"),
                {"r": rail},
            )
        )
        .mappings()
        .first()
    )
    return {**_DEFAULT_METHOD, **(dict(row) if row else {})}


async def list_methods(conn: AsyncConnection) -> list[dict]:
    """Every registered rail with its settings (registered = configured on this server)."""
    from app.services import rails

    out = []
    for key in rails.enabled_rails():
        m = await get_method(conn, key)
        out.append(
            {
                "key": key,
                **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in m.items()},
                "linked_minecraft": bool(
                    getattr(rails.get_rail(key), "uses_linked_minecraft", False)
                ),
            }
        )
    return out


async def save_method(conn: AsyncConnection, rail: str, fields: dict) -> None:
    assert set(fields) <= set(METHOD_FIELDS)
    row = {**(await get_method(conn, rail)), **fields}
    cols = ", ".join(METHOD_FIELDS)
    await conn.execute(
        text(
            f"INSERT INTO withdrawal_methods (rail, {cols}) VALUES (:rail, "
            + ", ".join(f":{k}" for k in METHOD_FIELDS)
            + ") ON CONFLICT (rail) DO UPDATE SET "
            + ", ".join(f"{k}=EXCLUDED.{k}" for k in METHOD_FIELDS)
            + ", updated_ts=now()"
        ),
        {**row, "rail": rail},
    )


def check_method(method: dict, amount: Decimal) -> None:
    """Raise if this method cannot take a withdrawal of `amount`."""
    from fastapi import HTTPException

    if not method["enabled"]:
        raise HTTPException(409, "this withdrawal method is unavailable")
    lo, hi = method["min_amount"], method["max_amount"]
    if lo is not None and amount < lo:
        raise HTTPException(400, f"minimum for this method is {lo.normalize():f}")
    if hi is not None and amount > hi:
        raise HTTPException(400, f"maximum for this method is {hi.normalize():f}")
