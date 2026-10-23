"""Read-only SQL behind the admin views (app/api/admin_views.py). Nothing here selects card
numbers, pan/cvv hashes, session token hashes, partner or webhook secrets, or webhook payloads."""

import csv
import io
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# Who owns an account, as a person reads it. Needs the joins in ACCOUNT_JOINS.
OWNER_LABEL = (
    "CASE a.owner_kind "
    "  WHEN 'customer' THEN '@' || c.handle "
    "  WHEN 'org' THEN o.name || COALESCE(' (' || o.business_name || ')', '') "
    "  WHEN 'partner' THEN COALESCE(NULLIF(rc.label, ''), a.owner_id) "
    "  WHEN 'loan' THEN 'loan · @' || lc.handle "
    "  ELSE COALESCE(a.nickname, a.kind) END"
)
ACCOUNT_JOINS = (
    "LEFT JOIN account_balances b ON b.account_id = a.account_id "
    "LEFT JOIN customers c ON a.owner_kind='customer' AND a.owner_id = CAST(c.customer_id AS text) "
    "LEFT JOIN orgs o ON a.owner_kind='org' AND a.owner_id = CAST(o.org_id AS text) "
    "LEFT JOIN rail_clients rc ON a.owner_kind='partner' AND rc.client_id = a.owner_id "
    "LEFT JOIN loans l ON a.owner_kind='loan' AND a.owner_id = CAST(l.loan_id AS text) "
    "LEFT JOIN customers lc ON lc.customer_id = l.customer_id "
)
ACCOUNT_COLS = (
    "a.account_id, a.owner_kind, a.owner_id, " + OWNER_LABEL + ", a.number, a.nickname, a.kind, "
    "a.status, COALESCE(b.balance, 0), COALESCE(b.held, 0), a.overdraft_limit, "
    "COALESCE(b.balance, 0) - COALESCE(b.held, 0) + a.overdraft_limit, a.created_ts, "
    "COALESCE(c.customer_id, lc.customer_id), "
    "a.interest_rate_apy, a.daily_out_limit, a.overdraft_apr, a.custom_terms, a.allow_negative"
)
ACCOUNT_SORTS = {
    "balance": "COALESCE(b.balance, 0)",
    "available": "COALESCE(b.balance, 0) - COALESCE(b.held, 0) + a.overdraft_limit",
    "held": "COALESCE(b.held, 0)",
    "overdraft": "a.overdraft_limit",
    "created": "a.created_ts",
    "number": "a.number",
    "kind": "a.kind",
    "owner_kind": "a.owner_kind",
    "status": "a.status",
    "label": "lower(" + OWNER_LABEL + ")",
}
CUSTOMER_SORTS = {
    "created": "c.created_ts",
    "handle": "c.handle",
    "balance": "t.total",
    "last_login": "ll.ts",
}


def like(q: str) -> str:
    """ILIKE pattern for a substring search, with the client's wildcards taken literally."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _iso(v) -> str | None:
    return v.isoformat() if v is not None else None


def _s(v) -> str | None:
    return str(v) if v is not None else None


def parse_ts(v: str | None, name: str, *, end: bool = False) -> datetime | None:
    """ISO timestamp or a plain date. A date as an upper bound (`end`) means the whole day, and
    a time without a zone is UTC rather than the database server's zone."""
    if not v:
        return None
    v = v.strip().replace(" ", "+")  # an unencoded '+' in a query string arrives as a space
    try:
        ts = datetime.fromisoformat(v)
    except ValueError as e:
        raise HTTPException(400, f"bad {name}: expected an ISO timestamp") from e
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    if end and len(v) == 10:
        ts += timedelta(days=1)
    return ts


def parse_cursor(before: str | None) -> tuple[datetime | None, UUID | None]:
    """'<iso ts>|<uuid>' keyset cursor (as returned in `next`)."""
    if not before:
        return None, None
    ts, _, ident = before.rpartition("|")
    try:
        return parse_ts(ts, "before"), UUID(ident)
    except ValueError as e:
        raise HTTPException(400, "bad before: expected '<iso ts>|<id>'") from e


def _account(r) -> dict:
    return {
        "account_id": str(r[0]),
        "owner_kind": r[1],
        "owner_id": r[2],
        "owner_label": r[3],
        "number": r[4],
        "nickname": r[5],
        "kind": r[6],
        "status": r[7],
        "balance": str(r[8]),
        "held": str(r[9]),
        "overdraft_limit": str(r[10]),
        "available": str(r[11]),
        "created": r[12].isoformat(),
        "customer_id": _s(r[13]),
    }


def _account_full(r) -> dict:
    return _account(r) | {
        "interest_rate_apy": str(r[14]),
        "daily_out_limit": _s(r[15]),
        "overdraft_apr": str(r[16]),
        "custom_terms": r[17],
        "allow_negative": r[18],
    }


# --- accounts ------------------------------------------------------------------------------

ACCOUNT_FILTER = (
    "WHERE (CAST(:q AS text) IS NULL OR a.number = :q OR CAST(a.account_id AS text) = :q "
    "  OR c.handle ILIKE :qp OR lc.handle ILIKE :qp OR o.name ILIKE :qp OR o.handle ILIKE :qp "
    "  OR o.business_name ILIKE :qp "
    "  OR a.nickname ILIKE :qp OR rc.label ILIKE :qp OR a.owner_id = :q) "
    "AND (CAST(:ok AS text) IS NULL OR a.owner_kind = :ok) "
    "AND (CAST(:k AS text) IS NULL OR a.kind = :k) "
    "AND (CAST(:st AS text) IS NULL OR a.status = :st) "
)


async def list_accounts(
    conn: AsyncConnection,
    *,
    q: str = "",
    owner_kind: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    sort: str = "-balance",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    desc = sort.startswith("-")
    key = sort.lstrip("-+")
    if key not in ACCOUNT_SORTS:
        raise HTTPException(400, f"sort must be one of {sorted(ACCOUNT_SORTS)} (prefix - for desc)")
    q = q.strip().lstrip("@")
    p = {
        "q": q or None,
        "qp": like(q),
        "ok": owner_kind or None,
        "k": kind or None,
        "st": status or None,
    }
    order = f"{ACCOUNT_SORTS[key]} {'DESC' if desc else 'ASC'} NULLS LAST, a.account_id"
    rows = (
        await conn.execute(
            text(
                f"SELECT {ACCOUNT_COLS} FROM accounts a {ACCOUNT_JOINS} {ACCOUNT_FILTER} "
                f"ORDER BY {order} LIMIT :l OFFSET :o"
            ),
            p | {"l": max(1, min(limit, 500)), "o": max(0, offset)},
        )
    ).all()
    agg = (
        await conn.execute(
            text(
                "SELECT a.owner_kind, count(*), COALESCE(SUM(b.balance), 0), "
                "COALESCE(SUM(b.held), 0), "
                "COALESCE(SUM(COALESCE(b.balance, 0) - COALESCE(b.held, 0) + a.overdraft_limit), 0) "
                f"FROM accounts a {ACCOUNT_JOINS} {ACCOUNT_FILTER} GROUP BY a.owner_kind "
                "ORDER BY a.owner_kind"
            ),
            p,
        )
    ).all()
    return {
        "items": [_account(r) for r in rows],
        "total": sum(r[1] for r in agg),
        "totals": {
            r[0]: {"count": r[1], "balance": str(r[2]), "held": str(r[3]), "available": str(r[4])}
            for r in agg
        },
    }


async def get_account(conn: AsyncConnection, account_id: UUID) -> dict:
    r = (
        await conn.execute(
            text(f"SELECT {ACCOUNT_COLS} FROM accounts a {ACCOUNT_JOINS} WHERE a.account_id = :a"),
            {"a": account_id},
        )
    ).first()
    if r is None:
        raise HTTPException(404, "account not found")
    out = _account_full(r)
    stats = (
        await conn.execute(
            text(
                "SELECT count(*), max(j.created_ts) FROM postings p "
                "JOIN journals j USING (journal_id) WHERE p.account_id = :a"
            ),
            {"a": account_id},
        )
    ).one()
    cards = (
        await conn.execute(
            text(
                "SELECT card_id, customer_id, label, last4, status FROM cards WHERE account_id = :a "
                "ORDER BY created_ts DESC"
            ),
            {"a": account_id},
        )
    ).all()
    return out | {
        "postings": stats[0],
        "last_activity": _iso(stats[1]),
        "cards": [
            {
                "card_id": str(c[0]),
                "customer_id": str(c[1]),
                "label": c[2],
                "last4": c[3],
                "status": c[4],
            }
            for c in cards
        ],
    }


# --- customers -----------------------------------------------------------------------------


async def list_customers(
    conn: AsyncConnection,
    *,
    q: str = "",
    status: str | None = None,
    role: str | None = None,
    sort: str = "-created",
    limit: int = 100,
    offset: int = 0,
) -> list[dict]:
    desc = sort.startswith("-")
    key = sort.lstrip("-+")
    if key not in CUSTOMER_SORTS:
        raise HTTPException(
            400, f"sort must be one of {sorted(CUSTOMER_SORTS)} (prefix - for desc)"
        )
    q = q.strip().lstrip("@")
    rows = (
        await conn.execute(
            text(
                "SELECT c.customer_id, c.handle, c.display_name, c.role, c.status, c.discord_id, "
                "c.created_ts, c.visible, t.total, t.n, m.mc_username, ll.ts "
                "FROM customers c "
                "LEFT JOIN minecraft_links m ON m.customer_id = c.customer_id "
                "CROSS JOIN LATERAL (SELECT COALESCE(SUM(b.balance), 0) AS total, count(a.account_id) AS n "
                "  FROM accounts a LEFT JOIN account_balances b ON b.account_id = a.account_id "
                "  WHERE a.owner_kind='customer' AND a.owner_id = CAST(c.customer_id AS text)) t "
                # login rows (Discord) or, for dev login and older data, the newest live session
                "CROSS JOIN LATERAL (SELECT GREATEST("
                "  (SELECT al.ts FROM audit_log al WHERE al.action='login' "
                "   AND al.actor_id = CAST(c.customer_id AS text) ORDER BY al.audit_id DESC LIMIT 1), "
                "  (SELECT max(s.created_ts) FROM sessions s WHERE s.customer_id = c.customer_id) "
                ") AS ts) ll "
                "WHERE (CAST(:q AS text) IS NULL OR c.handle ILIKE :qp OR c.display_name ILIKE :qp "
                "  OR c.discord_id = :q OR m.mc_username ILIKE :qp OR CAST(c.customer_id AS text) = :q) "
                "AND (CAST(:st AS text) IS NULL OR c.status = :st) "
                "AND (CAST(:r AS text) IS NULL OR c.role = :r) "
                f"ORDER BY {CUSTOMER_SORTS[key]} {'DESC' if desc else 'ASC'} NULLS LAST, c.customer_id "
                "LIMIT :l OFFSET :o"
            ),
            {
                "q": q or None,
                "qp": like(q),
                "st": status or None,
                "r": role or None,
                "l": max(1, min(limit, 500)),
                "o": max(0, offset),
            },
        )
    ).all()
    return [
        {
            "customer_id": str(r[0]),
            "handle": r[1],
            "display_name": r[2],
            "role": r[3],
            "status": r[4],
            "discord_id": r[5],
            "created": r[6].isoformat(),
            "visible": r[7],
            "total_balance": str(r[8]),
            "accounts": r[9],
            "mc_username": r[10],
            "last_login": _iso(r[11]),
        }
        for r in rows
    ]


WITHDRAWAL_COLS = (
    "w.withdrawal_id, w.account_id, a.number, w.rail, w.destination, w.amount, w.fee, w.status, "
    "w.purpose, w.memo, w.rail_ref, w.error, w.journal_id, w.created_ts, w.updated_ts"
)


def _withdrawal(r) -> dict:
    return {
        "withdrawal_id": str(r[0]),
        "account_id": str(r[1]),
        "number": r[2],
        "rail": r[3],
        "destination": r[4],
        "amount": str(r[5]),
        "fee": str(r[6]),
        "status": r[7],
        "purpose": r[8],
        "memo": r[9],
        "rail_ref": r[10],
        "error": r[11],
        "journal_id": _s(r[12]),
        "created": r[13].isoformat(),
        "updated": r[14].isoformat(),
    }


async def customer_withdrawals(
    conn: AsyncConnection, customer_id: UUID, *, before: str | None = None, limit: int = 50
) -> dict:
    bts, bid = parse_cursor(before)
    limit = max(1, min(limit, 200))
    rows = (
        await conn.execute(
            text(
                f"SELECT {WITHDRAWAL_COLS} FROM withdrawals w "
                "JOIN accounts a ON a.account_id = w.account_id WHERE w.customer_id = :c "
                "AND (CAST(:bts AS timestamptz) IS NULL "
                "  OR (w.created_ts, w.withdrawal_id) < (CAST(:bts AS timestamptz), CAST(:bid AS uuid))) "
                "ORDER BY w.created_ts DESC, w.withdrawal_id DESC LIMIT :l"
            ),
            {"c": customer_id, "bts": bts, "bid": bid, "l": limit},
        )
    ).all()
    items = [_withdrawal(r) for r in rows]
    nxt = f"{items[-1]['created']}|{items[-1]['withdrawal_id']}" if len(items) == limit else None
    return {"items": items, "next": nxt}


async def customer_detail(conn: AsyncConnection, customer_id: UUID) -> dict:
    cid = str(customer_id)
    p = (
        await conn.execute(
            text(
                "SELECT customer_id, handle, display_name, role, status, discord_id, visible, "
                "advised_ts, totp_enabled, created_ts FROM customers WHERE customer_id = :c"
            ),
            {"c": customer_id},
        )
    ).first()
    if p is None:
        raise HTTPException(404, "customer not found")
    profile = {
        "customer_id": str(p[0]),
        "handle": p[1],
        "display_name": p[2],
        "role": p[3],
        "status": p[4],
        "discord_id": p[5],
        "visible": p[6],
        "advised": _iso(p[7]),
        "totp_enabled": p[8],
        "created": p[9].isoformat(),
    }
    accounts = (
        await conn.execute(
            text(
                f"SELECT {ACCOUNT_COLS} FROM accounts a {ACCOUNT_JOINS} "
                "WHERE (a.owner_kind='customer' AND a.owner_id = :cid) "
                "OR (a.owner_kind='org' AND a.owner_id IN "
                "  (SELECT CAST(org_id AS text) FROM org_members WHERE customer_id = :c)) "
                "OR (a.owner_kind='loan' AND a.owner_id IN "
                "  (SELECT CAST(loan_id AS text) FROM loans WHERE customer_id = :c)) "
                "ORDER BY CASE a.owner_kind WHEN 'customer' THEN 0 WHEN 'org' THEN 1 ELSE 2 END, "
                "a.created_ts"
            ),
            {"cid": cid, "c": customer_id},
        )
    ).all()
    orgs = (
        await conn.execute(
            text(
                "SELECT o.org_id, o.name, o.handle, o.business_name, o.status, m.role, "
                "o.created_by = m.customer_id, m.added_ts FROM org_members m "
                "JOIN orgs o USING (org_id) WHERE m.customer_id = :c ORDER BY m.added_ts"
            ),
            {"c": customer_id},
        )
    ).all()
    loans = (
        await conn.execute(
            text(
                "SELECT l.loan_id, p.name, l.principal, l.apr, l.term_months, l.status, l.score, "
                "l.loan_account, -COALESCE(b.balance, 0), l.created_ts, l.disbursed_ts, "
                "l.decision_note FROM loans l JOIN loan_products p USING (product_id) "
                "LEFT JOIN account_balances b ON b.account_id = l.loan_account "
                "WHERE l.customer_id = :c ORDER BY l.created_ts DESC"
            ),
            {"c": customer_id},
        )
    ).all()
    cards = (
        await conn.execute(
            text(
                "SELECT k.card_id, k.account_id, a.number, k.label, k.last4, k.exp_month, "
                "k.exp_year, k.status, k.cvv_failures, k.per_txn_limit, k.daily_limit, k.created_ts "
                "FROM cards k JOIN accounts a ON a.account_id = k.account_id "
                "WHERE k.customer_id = :c ORDER BY k.created_ts DESC"
            ),
            {"c": customer_id},
        )
    ).all()
    mc = (
        await conn.execute(
            text(
                "SELECT mc_uuid, mc_username, verified_ts FROM minecraft_links WHERE customer_id = :c"
            ),
            {"c": customer_id},
        )
    ).first()
    sessions = (
        await conn.execute(
            text(
                "SELECT created_ts, expires_ts, user_agent, ip_address, twofa_verified, "
                "admin_view_until FROM sessions WHERE customer_id = :c ORDER BY created_ts DESC "
                "LIMIT 50"
            ),
            {"c": customer_id},
        )
    ).all()
    audit_rows = (
        await conn.execute(
            text(
                f"SELECT {AUDIT_COLS} FROM audit_log al {AUDIT_JOINS} "
                "WHERE al.actor_id = :cid OR al.target = :cid OR al.target IN "
                "  (SELECT CAST(account_id AS text) FROM accounts "
                "   WHERE owner_kind='customer' AND owner_id = :cid) "
                "ORDER BY al.audit_id DESC LIMIT 50"
            ),
            {"cid": cid},
        )
    ).all()
    return {
        "profile": profile,
        "accounts": [_account_full(r) for r in accounts],
        "orgs": [
            {
                "org_id": str(r[0]),
                "name": r[1],
                "handle": r[2],
                "business_name": r[3],
                "status": r[4],
                "role": r[5],
                "creator": r[6],
                "added": r[7].isoformat(),
            }
            for r in orgs
        ],
        "loans": [
            {
                "loan_id": str(r[0]),
                "product": r[1],
                "principal": str(r[2]),
                "apr": str(r[3]),
                "term_months": r[4],
                "status": r[5],
                "score": r[6],
                "loan_account": _s(r[7]),
                "outstanding": str(r[8]),
                "created": r[9].isoformat(),
                "disbursed": _iso(r[10]),
                "decision_note": r[11],
            }
            for r in loans
        ],
        "cards": [
            {
                "card_id": str(r[0]),
                "account_id": str(r[1]),
                "number": r[2],
                "label": r[3],
                "last4": r[4],
                "exp_month": r[5],
                "exp_year": r[6],
                "status": r[7],
                "cvv_failures": r[8],
                "per_txn_limit": _s(r[9]),
                "daily_limit": _s(r[10]),
                "created": r[11].isoformat(),
            }
            for r in cards
        ],
        "withdrawals": await customer_withdrawals(conn, customer_id, limit=50),
        "minecraft": (
            {"mc_uuid": mc[0], "mc_username": mc[1], "verified": mc[2].isoformat()} if mc else None
        ),
        "sessions": [
            {
                "created": r[0].isoformat(),
                "expires": r[1].isoformat(),
                "user_agent": r[2],
                "ip": r[3],
                "twofa_verified": r[4],
                "admin_view_until": _iso(r[5]),
            }
            for r in sessions
        ],
        "audit": [_audit(r) for r in audit_rows],
    }


# --- ledger --------------------------------------------------------------------------------


async def resolve_account(conn: AsyncConnection, ref: str | None) -> UUID | None | bool:
    """uuid or 10-digit number -> account_id; False if given but unknown."""
    if not ref:
        return None
    ref = ref.strip()
    try:
        return UUID(ref)
    except ValueError:
        pass
    if not re.fullmatch(r"\d{10}", ref):
        raise HTTPException(400, "account must be an account id or a 10-digit number")
    aid = (
        await conn.execute(text("SELECT account_id FROM accounts WHERE number = :n"), {"n": ref})
    ).scalar()
    return aid or False


async def resolve_customer(conn: AsyncConnection, ref: str | None) -> UUID | None | bool:
    """@handle, handle or customer uuid -> customer_id; False if given but unknown."""
    if not ref:
        return None
    ref = ref.strip()
    try:
        return UUID(ref)
    except ValueError:
        pass
    cid = (
        await conn.execute(
            text("SELECT customer_id FROM customers WHERE handle = :h"),
            {"h": ref.lstrip("@").lower()},
        )
    ).scalar()
    return cid or False


GROSS = (
    "(SELECT SUM(gp.amount) FROM postings gp WHERE gp.journal_id = j.journal_id AND gp.amount > 0)"
)


async def ledger_page(
    conn: AsyncConnection,
    *,
    kind: str | None = None,
    account: UUID | None = None,
    customer: UUID | None = None,
    min_amount: Decimal | None = None,
    max_amount: Decimal | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    before: tuple[datetime | None, UUID | None] = (None, None),
    limit: int = 50,
) -> dict:
    """Journals newest first, keyset on (created_ts, journal_id) (journals_created_idx)."""
    limit = max(1, min(limit, 1000))
    rows = (
        await conn.execute(
            text(
                f"SELECT j.journal_id, j.created_ts, j.kind, j.memo, j.reverses, {GROSS} "
                "FROM journals j "
                "WHERE (CAST(:k AS text) IS NULL OR j.kind = :k) "
                "AND (CAST(:acct AS uuid) IS NULL OR EXISTS (SELECT 1 FROM postings fp "
                "  WHERE fp.journal_id = j.journal_id AND fp.account_id = CAST(:acct AS uuid))) "
                "AND (CAST(:cust AS text) IS NULL OR EXISTS (SELECT 1 FROM postings fp "
                "  JOIN accounts fa ON fa.account_id = fp.account_id WHERE fp.journal_id = j.journal_id "
                "  AND fa.owner_kind = 'customer' AND fa.owner_id = CAST(:cust AS text))) "
                f"AND (CAST(:mn AS numeric) IS NULL OR {GROSS} >= CAST(:mn AS numeric)) "
                f"AND (CAST(:mx AS numeric) IS NULL OR {GROSS} <= CAST(:mx AS numeric)) "
                "AND (CAST(:since AS timestamptz) IS NULL OR j.created_ts >= CAST(:since AS timestamptz)) "
                "AND (CAST(:until AS timestamptz) IS NULL OR j.created_ts < CAST(:until AS timestamptz)) "
                "AND (CAST(:bts AS timestamptz) IS NULL "
                "  OR (j.created_ts, j.journal_id) < (CAST(:bts AS timestamptz), CAST(:bid AS uuid))) "
                "ORDER BY j.created_ts DESC, j.journal_id DESC LIMIT :l"
            ),
            {
                "k": kind or None,
                "acct": account,
                "cust": str(customer) if customer else None,
                "mn": min_amount,
                "mx": max_amount,
                "since": since,
                "until": until,
                "bts": before[0],
                "bid": before[1],
                "l": limit,
            },
        )
    ).all()
    ids = [r[0] for r in rows]
    legs: dict[UUID, list[dict]] = {i: [] for i in ids}
    reversed_ids: set[UUID] = set()
    if ids:
        for lr in (
            await conn.execute(
                text(
                    f"SELECT p.journal_id, a.account_id, a.number, {OWNER_LABEL}, a.owner_kind, "
                    f"a.kind, p.amount FROM postings p JOIN accounts a ON a.account_id = p.account_id "
                    f"{ACCOUNT_JOINS} WHERE p.journal_id = ANY(CAST(:ids AS uuid[])) "
                    "ORDER BY p.posting_id"
                ),
                {"ids": ids},
            )
        ).all():
            legs[lr[0]].append(
                {
                    "account_id": str(lr[1]),
                    "number": lr[2],
                    "label": lr[3],
                    "owner_kind": lr[4],
                    "kind": lr[5],
                    "amount": str(lr[6]),
                }
            )
        reversed_ids = set(
            (
                await conn.execute(
                    text(
                        "SELECT reverses FROM journals WHERE reverses = ANY(CAST(:ids AS uuid[]))"
                    ),
                    {"ids": ids},
                )
            ).scalars()
        )
    items = [
        {
            "journal_id": str(r[0]),
            "ts": r[1].isoformat(),
            "kind": r[2],
            "memo": r[3],
            "reverses": _s(r[4]),
            "reversed": r[0] in reversed_ids,
            "gross": str(r[5] or 0),
            "legs": legs[r[0]],
        }
        for r in rows
    ]
    nxt = f"{items[-1]['ts']}|{items[-1]['journal_id']}" if len(items) == limit else None
    return {"items": items, "next": nxt}


async def journal_kinds(conn: AsyncConnection) -> list[str]:
    # Loose index scan: one probe per distinct kind on journals_kind_created_idx.
    return list(
        (
            await conn.execute(
                text(
                    "WITH RECURSIVE k AS ("
                    "  (SELECT kind FROM journals ORDER BY kind LIMIT 1) "
                    "  UNION ALL "
                    "  SELECT (SELECT j.kind FROM journals j WHERE j.kind > k.kind "
                    "          ORDER BY j.kind LIMIT 1) FROM k WHERE k.kind IS NOT NULL) "
                    "SELECT kind FROM k WHERE kind IS NOT NULL"
                )
            )
        ).scalars()
    )


# --- audit and logs ------------------------------------------------------------------------

AUDIT_COLS = (
    "al.audit_id, al.ts, al.actor_kind, al.actor_id, ac.handle, al.action, al.target, "
    "al.detail, al.ip, al.user_agent"
)
AUDIT_JOINS = (
    "LEFT JOIN customers ac ON al.actor_kind = 'customer' "
    "AND al.actor_id = CAST(ac.customer_id AS text) "
)


def _audit(r) -> dict:
    return {
        "audit_id": r[0],
        "ts": r[1].isoformat(),
        "actor_kind": r[2],
        "actor_id": r[3],
        "actor_handle": r[4],
        "action": r[5],
        "target": r[6],
        "detail": r[7],
        "ip": r[8],
        "user_agent": r[9],
    }


async def resolve_actor(conn: AsyncConnection, actor: str | None) -> str | None | bool:
    """'@handle' -> that customer's id (False if unknown); anything else is a raw actor_id."""
    if not actor:
        return None
    actor = actor.strip()
    if not actor.startswith("@"):
        return actor
    cid = await resolve_customer(conn, actor)
    return str(cid) if cid else False


async def audit_page(
    conn: AsyncConnection,
    *,
    actor: str | None = None,
    action: str | None = None,
    target: str | None = None,
    ip: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    before: int | None = None,
    limit: int = 100,
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                f"SELECT {AUDIT_COLS} FROM audit_log al {AUDIT_JOINS} "
                "WHERE (CAST(:act AS text) IS NULL OR al.actor_id = CAST(:act AS text)) "
                "AND (CAST(:p AS text) IS NULL OR left(al.action, length(CAST(:p AS text))) = CAST(:p AS text)) "
                "AND (CAST(:t AS text) IS NULL OR al.target = CAST(:t AS text)) "
                "AND (CAST(:ip AS text) IS NULL OR al.ip = CAST(:ip AS text)) "
                "AND (CAST(:since AS timestamptz) IS NULL OR al.ts >= CAST(:since AS timestamptz)) "
                "AND (CAST(:until AS timestamptz) IS NULL OR al.ts < CAST(:until AS timestamptz)) "
                "AND (CAST(:b AS bigint) IS NULL OR al.audit_id < CAST(:b AS bigint)) "
                "ORDER BY al.audit_id DESC LIMIT :l"
            ),
            {
                "act": actor or None,
                "p": action or None,
                "t": target or None,
                "ip": ip or None,
                "since": since,
                "until": until,
                "b": before,
                "l": max(1, min(limit, 1000)),
            },
        )
    ).all()
    return [_audit(r) for r in rows]


async def rail_events(
    conn: AsyncConnection,
    *,
    rail: str | None = None,
    kind: str | None = None,
    ok: bool | None = None,
    before: int | None = None,
    limit: int = 100,
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT event_id, ts, rail, kind, ok, ref, amount, detail FROM rail_events "
                "WHERE (CAST(:r AS text) IS NULL OR rail = CAST(:r AS text)) "
                "AND (CAST(:k AS text) IS NULL OR kind = CAST(:k AS text)) "
                "AND (CAST(:ok AS boolean) IS NULL OR ok = CAST(:ok AS boolean)) "
                "AND (CAST(:b AS bigint) IS NULL OR event_id < CAST(:b AS bigint)) "
                "ORDER BY event_id DESC LIMIT :l"
            ),
            {
                "r": rail or None,
                "k": kind or None,
                "ok": ok,
                "b": before,
                "l": max(1, min(limit, 500)),
            },
        )
    ).all()
    return [
        {
            "event_id": r[0],
            "ts": r[1].isoformat(),
            "rail": r[2],
            "kind": r[3],
            "ok": r[4],
            "ref": r[5],
            "amount": _s(r[6]),
            "detail": r[7],
        }
        for r in rows
    ]


async def webhook_events(
    conn: AsyncConnection,
    *,
    status: str | None = None,
    before_ts: datetime | None = None,
    limit: int = 100,
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT e.event_id, e.endpoint_id, e.type, e.status, e.attempts, e.next_attempt_ts, "
                "e.last_error, e.created_ts, e.delivered_ts, w.owner_kind, w.owner_id, w.url, "
                "w.enabled, COALESCE(o.name, rc.label) "
                "FROM webhook_events e JOIN webhook_endpoints w USING (endpoint_id) "
                "LEFT JOIN orgs o ON w.owner_kind='org' AND w.owner_id = CAST(o.org_id AS text) "
                "LEFT JOIN rail_clients rc ON w.owner_kind='rail_client' AND rc.client_id = w.owner_id "
                "WHERE (CAST(:s AS text) IS NULL OR e.status = CAST(:s AS text)) "
                "AND (CAST(:b AS timestamptz) IS NULL OR e.created_ts < CAST(:b AS timestamptz)) "
                "ORDER BY e.created_ts DESC LIMIT :l"
            ),
            {"s": status or None, "b": before_ts, "l": max(1, min(limit, 500))},
        )
    ).all()
    return [
        {
            "event_id": str(r[0]),
            "endpoint_id": str(r[1]),
            "type": r[2],
            "status": r[3],
            "attempts": r[4],
            "next_attempt": _iso(r[5]),
            "last_error": r[6],
            "created": r[7].isoformat(),
            "delivered": _iso(r[8]),
            "owner_kind": r[9],
            "owner_id": r[10],
            "url_host": urlsplit(r[11]).hostname,  # host only: paths can carry tokens
            "endpoint_enabled": r[12],
            "owner_label": r[13],
        }
        for r in rows
    ]


async def security_summary(conn: AsyncConnection) -> dict:
    by_action = (
        await conn.execute(
            text(
                "SELECT action, count(*) FROM audit_log WHERE ts > now() - interval '24 hours' "
                "AND left(action, 4) = 'sec.' GROUP BY action ORDER BY count(*) DESC, action"
            )
        )
    ).all()
    ips = (
        await conn.execute(
            text(
                "SELECT ip, count(*) FROM audit_log WHERE ts > now() - interval '24 hours' "
                "AND left(action, 4) = 'sec.' AND ip IS NOT NULL GROUP BY ip "
                "ORDER BY count(*) DESC, ip LIMIT 10"
            )
        )
    ).all()
    return {
        "hours": 24,
        "total": sum(r[1] for r in by_action),
        "by_action": [{"action": r[0], "count": r[1]} for r in by_action],
        "top_ips": [{"ip": r[0], "count": r[1]} for r in ips],
    }


# --- CSV -----------------------------------------------------------------------------------

CSV_MAX = 100_000
CSV_CHUNK = 1000


def csv_cell(v) -> str:
    """Formula-injection guard: a text cell a spreadsheet would evaluate gets a leading quote.
    Amounts we format ourselves (Decimal) are left numeric."""
    if v is None:
        return ""
    if isinstance(v, Decimal | int | float | bool):
        return str(v)
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def csv_line(cells) -> str:
    buf = io.StringIO()
    csv.writer(buf).writerow([csv_cell(c) for c in cells])
    return buf.getvalue()


async def ledger_csv(engine, *, empty: bool = False, **filters) -> AsyncIterator[str]:
    """One line per posting. Own connection: the response streams after the request's
    transaction has ended."""
    yield csv_line(
        [
            "ts",
            "journal_id",
            "kind",
            "memo",
            "reverses",
            "reversed",
            "account_id",
            "number",
            "label",
            "owner_kind",
            "account_kind",
            "amount",
        ]
    )
    if empty:
        return
    before: tuple = (None, None)
    sent = 0
    async with engine.connect() as conn:
        while sent < CSV_MAX:
            page = await ledger_page(
                conn, before=before, limit=min(CSV_CHUNK, CSV_MAX - sent), **filters
            )
            out = []
            for j in page["items"]:
                for leg in j["legs"]:
                    out.append(
                        csv_line(
                            [
                                j["ts"],
                                j["journal_id"],
                                j["kind"],
                                j["memo"],
                                j["reverses"],
                                j["reversed"],
                                leg["account_id"],
                                leg["number"],
                                leg["label"],
                                leg["owner_kind"],
                                leg["kind"],
                                Decimal(leg["amount"]),
                            ]
                        )
                    )
            if out:
                yield "".join(out)
            sent += len(page["items"])
            if not page["next"]:
                break
            before = parse_cursor(page["next"])


async def audit_csv(engine, *, empty: bool = False, **filters) -> AsyncIterator[str]:
    yield csv_line(
        [
            "audit_id",
            "ts",
            "actor_kind",
            "actor_id",
            "actor_handle",
            "action",
            "target",
            "detail",
            "ip",
            "user_agent",
        ]
    )
    if empty:
        return
    import json

    before = None
    sent = 0
    async with engine.connect() as conn:
        while sent < CSV_MAX:
            n = min(CSV_CHUNK, CSV_MAX - sent)
            rows = await audit_page(conn, before=before, limit=n, **filters)
            if rows:
                yield "".join(
                    csv_line(
                        [
                            r["audit_id"],
                            r["ts"],
                            r["actor_kind"],
                            r["actor_id"],
                            r["actor_handle"],
                            r["action"],
                            r["target"],
                            json.dumps(r["detail"], default=str),
                            r["ip"],
                            r["user_agent"],
                        ]
                    )
                    for r in rows
                )
            sent += len(rows)
            if len(rows) < n:
                break
            before = rows[-1]["audit_id"]
