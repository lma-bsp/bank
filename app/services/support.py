"""Support tickets, ported from the Exchange (backend/app/services/support_ticket_service.py).

A ticket belongs to a Discord user, not to a bank customer: anyone in the guild can open one from
the #bank_support panel (app/support_bot.py), and signed-in customers can open one on the web.
customer_id is filled in when that Discord id is a bank customer, and only then does the ticket
carry a snapshot of their accounts.

Each ticket gets a private thread under #bank_support with the opener and every staff member in
it. Everything sent to Discord goes over REST (app/services/discord.py) from whichever process
made the change; the bot only feeds thread replies and button presses back in here. The Discord
side is best effort: the ticket and its conversation live in Postgres."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.config import settings
from app.services import admin_views, discord
from app.services.audit import audit

log = logging.getLogger("bank.support")

CATEGORIES = {
    "account": "Account",
    "deposit": "Deposits",
    "withdrawal": "Withdrawals",
    "transfer": "Transfers / Payments",
    "card": "Cards",
    "loan": "Loans",
    "business": "Business",
    "bug": "Bug report",
    "other": "Other",
}
PRIORITIES = ("low", "normal", "high", "urgent")
STATUSES = ("open", "in_progress", "awaiting_user", "resolved", "closed")
SUBJECT_LEN = (3, 150)
BODY_LEN = (5, 4000)
MAX_OPEN = 5  # open tickets per Discord user: anyone in the guild can open one
CLOSE_DELAY = timedelta(hours=24)
KV_CHANNEL = "support:channel"

_PRIORITY_COLORS = {"low": 0x95A5A6, "normal": 0x3498DB, "high": 0xE67E22, "urgent": 0xE74C3C}
# Persistent buttons on each ticket's first thread message; app/support_bot.py handles them.
CLOSE_BUTTONS = [
    {
        "type": 1,
        "components": [
            {"type": 2, "style": 4, "label": "Close Ticket", "custom_id": "bank_ticket_close"},
            {"type": 2, "style": 2, "label": "Close in 24h", "custom_id": "bank_ticket_close_24h"},
        ],
    }
]
_tasks: set[asyncio.Task] = set()  # delayed thread deletes, held so they are not collected


def _now() -> datetime:
    return datetime.now(UTC)


def _ids(csv: str) -> set[str]:
    return {x.strip() for x in csv.split(",") if x.strip()}


# --- small state ---------------------------------------------------------------------------


async def kv_get(conn: AsyncConnection, key: str) -> str | None:
    return (await conn.execute(text("SELECT value FROM bot_kv WHERE key=:k"), {"k": key})).scalar()


async def kv_set(conn: AsyncConnection, key: str, value: str) -> None:
    await conn.execute(
        text(
            "INSERT INTO bot_kv (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_ts=now()"
        ),
        {"k": key, "v": value},
    )


async def support_channel(conn: AsyncConnection) -> str | None:
    """#bank_support's id: the configured one, else the remembered one, else found by name or
    created (and remembered)."""
    if settings.support_channel_id:
        return settings.support_channel_id
    cid = await kv_get(conn, KV_CHANNEL)
    if cid:
        return cid
    cid = await discord.find_or_create_text_channel(settings.support_channel_name)
    if cid:
        await kv_set(conn, KV_CHANNEL, cid)
    return cid


# --- who is who ----------------------------------------------------------------------------


async def customer_for(conn: AsyncConnection, discord_id: str) -> tuple[UUID, str] | None:
    r = (
        await conn.execute(
            text("SELECT customer_id, handle FROM customers WHERE discord_id=:d"), {"d": discord_id}
        )
    ).first()
    return (r[0], r[1]) if r else None


async def is_staff(conn: AsyncConnection, discord_id: str) -> bool:
    """Bank admins (by role or BANK_ADMIN_DISCORD_IDS) and holders of a support staff role."""
    if discord_id in _ids(settings.admin_discord_ids):
        return True
    admin = (
        await conn.execute(
            text(
                "SELECT 1 FROM customers WHERE discord_id=:d AND role='admin' AND status='active'"
            ),
            {"d": discord_id},
        )
    ).first()
    if admin:
        return True
    roles = _ids(settings.support_staff_role_ids)
    if not roles:
        return False
    return bool(roles & set(await discord.member_roles(discord_id) or []))


async def staff_discord_ids(conn: AsyncConnection) -> set[str]:
    ids = _ids(settings.admin_discord_ids)
    ids |= set(
        (
            await conn.execute(
                text(
                    "SELECT discord_id FROM customers WHERE role='admin' AND status='active' "
                    "AND discord_id IS NOT NULL"
                )
            )
        ).scalars()
    )
    ids |= set(await discord.members_with_roles(_ids(settings.support_staff_role_ids)))
    return ids


# --- snapshot ------------------------------------------------------------------------------


async def snapshot(conn: AsyncConnection, discord_id: str, name: str) -> dict:
    """What staff see next to the ticket: the opener's bank profile, accounts, loans, cards,
    withdrawals and businesses as they were when the ticket was opened (or last refreshed)."""
    snap: dict = {"captured_at": _now().isoformat(), "discord_id": discord_id, "name": name}
    cust = await customer_for(conn, discord_id)
    snap["linked"] = cust is not None
    if cust is None:
        return snap
    try:
        async with conn.begin_nested():
            d = await admin_views.customer_detail(conn, cust[0])
    except Exception as e:  # a broken section must not stop the ticket
        log.warning("support snapshot failed for %s: %s", cust[0], e)
        snap["error"] = "snapshot unavailable"
        snap["profile"] = {"customer_id": str(cust[0]), "handle": cust[1]}
        return snap
    for k in ("sessions", "audit"):
        d.pop(k, None)
    return snap | d


# --- reading -------------------------------------------------------------------------------

TICKET_COLS = (
    "t.ticket_id, t.opener_discord_id, t.opener_name, t.customer_id, c.handle, t.category, "
    "t.priority, t.status, t.subject, t.source, t.assigned_admin_id, a.handle, t.created_ts, "
    "t.updated_ts, t.resolved_ts, t.closed_ts, t.discord_thread_id, t.pending_close_at, "
    "t.pending_close_by_name, t.context_snapshot"
)
TICKET_JOINS = (
    "LEFT JOIN customers c ON c.customer_id = t.customer_id "
    "LEFT JOIN customers a ON a.customer_id = t.assigned_admin_id"
)


def _ticket(r, *, with_snapshot: bool) -> dict:
    out = {
        "ticket_id": r[0],
        "opener_discord_id": r[1],
        "opener_name": r[2],
        "customer_id": admin_views._s(r[3]),
        "customer_handle": r[4],
        "category": r[5],
        "priority": r[6],
        "status": r[7],
        "subject": r[8],
        "source": r[9],
        "assigned_admin_id": admin_views._s(r[10]),
        "assigned_handle": r[11],
        "created": r[12].isoformat(),
        "updated": r[13].isoformat(),
        "resolved": admin_views._iso(r[14]),
        "closed": admin_views._iso(r[15]),
        "has_thread": r[16] is not None,
        "pending_close_at": admin_views._iso(r[17]),
        "pending_close_by": r[18],
    }
    if with_snapshot:
        out["snapshot"] = r[19]
    return out


async def _row(conn: AsyncConnection, ticket_id: str, *, lock: bool = False):
    return (
        await conn.execute(
            text(
                f"SELECT {TICKET_COLS} FROM support_tickets t {TICKET_JOINS} "
                "WHERE t.ticket_id=:t" + (" FOR UPDATE OF t" if lock else "")
            ),
            {"t": ticket_id},
        )
    ).first()


async def messages(conn: AsyncConnection, ticket_id: str) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT message_id, author_name, author_role, body, created_ts "
                "FROM support_ticket_messages WHERE ticket_id=:t ORDER BY created_ts, message_id"
            ),
            {"t": ticket_id},
        )
    ).all()
    return [
        {
            "message_id": str(r[0]),
            "author": r[1],
            "role": r[2],
            "body": r[3],
            "created": r[4].isoformat(),
        }
        for r in rows
    ]


async def get_ticket(conn: AsyncConnection, ticket_id: str, *, with_snapshot: bool) -> dict:
    r = await _row(conn, ticket_id)
    if r is None:
        raise HTTPException(404, "ticket not found")
    return _ticket(r, with_snapshot=with_snapshot) | {"messages": await messages(conn, ticket_id)}


async def ticket_by_thread(conn: AsyncConnection, thread_id: str) -> dict | None:
    r = (
        await conn.execute(
            text(
                f"SELECT {TICKET_COLS} FROM support_tickets t {TICKET_JOINS} "
                "WHERE t.discord_thread_id=:th"
            ),
            {"th": thread_id},
        )
    ).first()
    return _ticket(r, with_snapshot=False) if r else None


def owns(ticket: dict, customer_id: UUID, discord_id: str | None) -> bool:
    return ticket["customer_id"] == str(customer_id) or (
        discord_id is not None and ticket["opener_discord_id"] == discord_id
    )


SORTS = {
    "created": "t.created_ts",
    "-created": "t.created_ts DESC",
    "updated": "t.updated_ts",
    "-updated": "t.updated_ts DESC",
    "priority": "CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 "
    "ELSE 3 END, t.created_ts",
}


async def list_tickets(
    conn: AsyncConnection,
    *,
    customer_id: UUID | None = None,
    discord_id: str | None = None,
    status: str = "",
    category: str = "",
    priority: str = "",
    assigned: str = "",
    q: str = "",
    sort: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Admin list (no customer_id) or one customer's own tickets. The admin list leaves closed
    tickets out unless asked for a status."""
    where, p = [], {"lim": limit, "off": offset}
    if customer_id is not None:
        where.append("(t.customer_id = :cid OR t.opener_discord_id = :did)")
        p |= {"cid": customer_id, "did": discord_id or ""}
    elif not status:
        where.append("t.status <> 'closed'")
    for col, v in (("status", status), ("category", category), ("priority", priority)):
        if v:
            where.append(f"t.{col} = :{col}")
            p[col] = v
    if assigned == "none":
        where.append("t.assigned_admin_id IS NULL")
    elif assigned:
        where.append("t.assigned_admin_id = CAST(:asg AS uuid)")
        p["asg"] = assigned
    if q:
        where.append(
            "(t.search_tsv @@ websearch_to_tsquery('english', :q) OR t.ticket_id ILIKE :ql "
            "OR t.subject ILIKE :ql OR t.opener_name ILIKE :ql OR c.handle ILIKE :ql "
            "OR t.opener_discord_id = :q OR EXISTS (SELECT 1 FROM support_ticket_messages m "
            "WHERE m.ticket_id = t.ticket_id AND m.body ILIKE :ql))"
        )
        p |= {"q": q, "ql": admin_views.like(q)}
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    rows = (
        await conn.execute(
            text(
                f"SELECT {TICKET_COLS}, count(*) OVER () FROM support_tickets t {TICKET_JOINS} "
                f"{sql_where} ORDER BY {SORTS.get(sort, SORTS['-updated'])}, t.ticket_id "
                "LIMIT :lim OFFSET :off"
            ),
            p,
        )
    ).all()
    total = rows[0][-1] if rows else 0
    return {"rows": [_ticket(r, with_snapshot=False) for r in rows], "total": total}


# --- Discord side --------------------------------------------------------------------------


def _embed(description: str, *, author: str | None = None, color: int = 0x3498DB, **kw) -> dict:
    e = {"description": description[:3900], "color": color, **kw}
    if author:
        e["author"] = {"name": author[:250]}
    return e


async def _post(ticket_id: str, thread_id: str | None, embed: dict) -> None:
    if thread_id and not await discord.post_message(thread_id, embeds=[embed]):
        log.info("could not post to the thread of %s", ticket_id)


async def _open_thread(conn: AsyncConnection, t: dict, body: str) -> str | None:
    """Private thread `BNK-000001: subject` with the opener and staff in it."""
    channel = await support_channel(conn)
    if not channel:
        log.warning(
            "no #%s channel; %s has no thread", settings.support_channel_name, t["ticket_id"]
        )
        return None
    thread = await discord.create_private_thread(
        channel, f"{t['ticket_id']}: {' '.join(t['subject'].split())}"
    )
    if not thread:
        return None
    await conn.execute(
        text("UPDATE support_tickets SET discord_thread_id=:th WHERE ticket_id=:t"),
        {"th": thread, "t": t["ticket_id"]},
    )
    color = _PRIORITY_COLORS.get(t["priority"], 0x3498DB)
    who = f"@{t['customer_handle']} (bank customer)" if t["customer_handle"] else "no bank account"
    starter = {
        "title": f"🎫 New Support Ticket — {t['ticket_id']}",
        "description": f"**{t['subject']}**",
        "color": color,
        "fields": [
            {"name": "User", "value": f"<@{t['opener_discord_id']}>", "inline": True},
            {"name": "Category", "value": CATEGORIES[t["category"]], "inline": True},
            {"name": "Priority", "value": t["priority"].upper(), "inline": True},
            {"name": "Source", "value": t["source"], "inline": True},
            {"name": "Bank", "value": who, "inline": True},
        ],
    }
    await discord.post_message(thread, embeds=[starter])
    await discord.post_message(
        thread,
        embeds=[_embed(f"**Initial report**\n\n{body}", author=t["opener_name"], color=color)],
        components=CLOSE_BUTTONS,
    )
    for uid in {t["opener_discord_id"]} | await staff_discord_ids(conn):
        await discord.add_thread_member(thread, uid)
    return thread


async def _delete_thread_later(thread_id: str, delay: float = 10.0) -> None:
    await asyncio.sleep(delay)
    await discord.delete_channel(thread_id)


def _schedule_delete(thread_id: str) -> None:
    task = asyncio.get_running_loop().create_task(_delete_thread_later(thread_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def transcript(conn: AsyncConnection, ticket_id: str) -> str:
    """The human conversation, without the system lines."""
    blocks = []
    for m in await messages(conn, ticket_id):
        if m["role"] == "system":
            continue
        who = (
            f"Support · {m['author'] or 'Staff'}" if m["role"] == "admin" else m["author"] or "You"
        )
        stamp = datetime.fromisoformat(m["created"]).strftime("%Y-%m-%d %H:%M UTC")
        blocks.append(f"[{stamp}] {who}:\n{m['body'].strip()}")
    return "\n\n".join(blocks)


async def _send_transcript(conn: AsyncConnection, t: dict) -> None:
    head = f"Your bank support ticket **{t['ticket_id']}** ({t['subject']}) was closed.\n"
    body = await transcript(conn, t["ticket_id"])
    if not body:
        await discord.send_dm(t["opener_discord_id"], head)
        return
    # DMs are capped at 2000 characters; send the transcript in code-block chunks.
    chunks = [body[i : i + 1850] for i in range(0, len(body), 1850)][:5]
    await discord.send_dm(t["opener_discord_id"], head + "Transcript:")
    for c in chunks:
        fenced = c.replace("```", "'''")
        await discord.send_dm(t["opener_discord_id"], f"```\n{fenced}\n```")


# --- writing -------------------------------------------------------------------------------


def _check_text(subject: str, body: str) -> tuple[str, str]:
    subject, body = subject.strip(), body.strip()
    if not SUBJECT_LEN[0] <= len(subject) <= SUBJECT_LEN[1]:
        raise HTTPException(400, f"subject must be {SUBJECT_LEN[0]}–{SUBJECT_LEN[1]} characters")
    if not BODY_LEN[0] <= len(body) <= BODY_LEN[1]:
        raise HTTPException(400, f"description must be {BODY_LEN[0]}–{BODY_LEN[1]} characters")
    return subject, body


async def create_ticket(
    conn: AsyncConnection,
    *,
    discord_id: str,
    name: str,
    category: str,
    priority: str,
    subject: str,
    body: str,
    source: str,
    request=None,
) -> dict:
    """No bank or Exchange account needed: the Discord id is the identity."""
    if category not in CATEGORIES:
        raise HTTPException(400, "unknown category")
    if priority not in PRIORITIES:
        raise HTTPException(400, "unknown priority")
    subject, body = _check_text(subject, body)
    # One at a time per person, so the ban and open-ticket checks cannot be raced.
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(727010, hashtext(:d))"), {"d": discord_id}
    )
    ban = (
        await conn.execute(
            text("SELECT reason FROM support_ticket_bans WHERE discord_id=:d"), {"d": discord_id}
        )
    ).first()
    if ban:
        raise HTTPException(
            403,
            "You are banned from opening support tickets."
            + (f" Reason: {ban[0]}" if ban[0] else ""),
        )
    n_open = (
        await conn.execute(
            text(
                "SELECT count(*) FROM support_tickets WHERE opener_discord_id=:d "
                "AND status <> 'closed'"
            ),
            {"d": discord_id},
        )
    ).scalar_one()
    if n_open >= MAX_OPEN:
        raise HTTPException(
            429, f"You already have {n_open} open tickets. Reply in one of those instead."
        )
    cust = await customer_for(conn, discord_id)
    snap = await snapshot(conn, discord_id, name)
    n = (await conn.execute(text("SELECT nextval('support_ticket_seq')"))).scalar_one()
    ticket_id = f"BNK-{n:06d}"
    await conn.execute(
        text(
            "INSERT INTO support_tickets (ticket_id, opener_discord_id, opener_name, customer_id, "
            "category, priority, subject, source, context_snapshot) "
            "VALUES (:t, :d, :n, :c, :cat, :p, :s, :src, CAST(:snap AS jsonb))"
        ),
        {
            "t": ticket_id,
            "d": discord_id,
            "n": name,
            "c": cust[0] if cust else None,
            "cat": category,
            "p": priority,
            "s": subject,
            "src": source,
            "snap": _json(snap),
        },
    )
    await _insert_message(
        conn, ticket_id, discord_id, cust[0] if cust else None, name, "user", body
    )
    await audit(
        conn,
        actor_kind="customer" if cust else "discord",
        actor_id=str(cust[0]) if cust else discord_id,
        action="support.ticket_opened",
        target=ticket_id,
        detail={"category": category, "priority": priority, "source": source},
        request=request,
    )
    t = _ticket(await _row(conn, ticket_id), with_snapshot=False)
    await _open_thread(conn, t, body)
    return await get_ticket(conn, ticket_id, with_snapshot=False)


def _json(v) -> str:
    return json.dumps(v, default=str)


async def _insert_message(
    conn: AsyncConnection,
    ticket_id: str,
    discord_id: str | None,
    customer_id: UUID | None,
    name: str,
    role: str,
    body: str,
) -> None:
    await conn.execute(
        text(
            "INSERT INTO support_ticket_messages (ticket_id, author_discord_id, "
            "author_customer_id, author_name, author_role, body) "
            "VALUES (:t, :d, :c, :n, :r, :b)"
        ),
        {"t": ticket_id, "d": discord_id, "c": customer_id, "n": name, "r": role, "b": body},
    )


async def cancel_pending_close(conn: AsyncConnection, ticket_id: str, by: str) -> bool:
    """Someone wrote in the ticket: a 'close in 24h' no longer applies. True if one was pending."""
    r = (
        await conn.execute(
            text(
                "UPDATE support_tickets SET pending_close_at=NULL, pending_close_by=NULL, "
                "pending_close_by_name=NULL WHERE ticket_id=:t AND pending_close_at IS NOT NULL "
                "RETURNING discord_thread_id"
            ),
            {"t": ticket_id},
        )
    ).first()
    if r is None:
        return False
    await _post(
        ticket_id,
        r[0],
        _embed(f"Scheduled close cancelled: {by} replied.", author="⚙️ System", color=0x7F8C8D),
    )
    return True


async def add_message(
    conn: AsyncConnection,
    ticket_id: str,
    *,
    discord_id: str | None,
    customer_id: UUID | None,
    name: str,
    role: str,
    body: str,
    notify: bool = True,
) -> dict:
    """notify=False for replies that came from the thread itself (no echo back into it)."""
    body = body.strip()
    if not 1 <= len(body) <= BODY_LEN[1]:
        raise HTTPException(400, f"message must be 1–{BODY_LEN[1]} characters")
    r = await _row(conn, ticket_id, lock=True)
    if r is None:
        raise HTTPException(404, "ticket not found")
    t = _ticket(r, with_snapshot=False)
    if t["status"] == "closed":
        raise HTTPException(409, "this ticket is closed")
    new = t["status"]
    if role == "admin" and new == "open":
        new = "in_progress"
    elif role == "admin" and new == "in_progress":
        new = "awaiting_user"
    elif role == "user" and new in ("awaiting_user", "resolved"):
        new = "open"
    await _insert_message(conn, ticket_id, discord_id, customer_id, name, role, body)
    await conn.execute(
        text("UPDATE support_tickets SET status=:s, updated_ts=now() WHERE ticket_id=:t"),
        {"s": new, "t": ticket_id},
    )
    await cancel_pending_close(conn, ticket_id, name)
    thread = r[16]
    if notify and thread:
        prefix, color = ("🛠️ Staff", 0x9B59B6) if role == "admin" else ("👤 User", 0x2ECC71)
        await _post(ticket_id, thread, _embed(body, author=f"{prefix} · {name}", color=color))
    return {"status": new}


async def update_ticket(
    conn: AsyncConnection,
    ticket_id: str,
    *,
    actor_discord_id: str | None,
    actor_customer_id: UUID | None,
    actor_name: str,
    status: str | None = None,
    priority: str | None = None,
    assigned_admin_id: str | None = None,
    owner_close: bool = False,
    request=None,
) -> dict:
    """Staff changes (and the opener closing their own ticket, owner_close). One system line per
    change. Closing deletes the thread shortly after and, when staff closed it, DMs the opener a
    transcript."""
    if status is not None and status not in STATUSES:
        raise HTTPException(400, "unknown status")
    if priority is not None and priority not in PRIORITIES:
        raise HTTPException(400, "unknown priority")
    r = await _row(conn, ticket_id, lock=True)
    if r is None:
        raise HTTPException(404, "ticket not found")
    t = _ticket(r, with_snapshot=False)
    sets, p, changes = ["updated_ts = now()"], {"t": ticket_id}, []
    if status is not None and status != t["status"]:
        sets.append("status = :status")
        p["status"] = status
        if status == "resolved":
            sets.append("resolved_ts = now()")
        if status == "closed":
            sets += [
                "closed_ts = now()",
                "pending_close_at = NULL",
                "pending_close_by = NULL",
                "pending_close_by_name = NULL",
            ]
        changes.append(f"status: {t['status']} → {status}")
    if priority is not None and priority != t["priority"]:
        sets.append("priority = :priority")
        p["priority"] = priority
        changes.append(f"priority: {t['priority']} → {priority}")
    if assigned_admin_id is not None and (assigned_admin_id or None) != t["assigned_admin_id"]:
        new_handle = None
        if assigned_admin_id:
            try:
                aid = UUID(assigned_admin_id)
            except ValueError as e:
                raise HTTPException(400, "bad assignee") from e
            new_handle = (
                await conn.execute(
                    text("SELECT handle FROM customers WHERE customer_id=:a AND role='admin'"),
                    {"a": aid},
                )
            ).scalar()
            if new_handle is None:
                raise HTTPException(400, "assignee must be an admin")
            p["asg"] = aid
        else:
            p["asg"] = None
        sets.append("assigned_admin_id = :asg")
        old = f"@{t['assigned_handle']}" if t["assigned_handle"] else "none"
        changes.append(f"assigned: {old} → {'@' + new_handle if new_handle else 'none'}")
    if not changes:
        return await get_ticket(conn, ticket_id, with_snapshot=False)
    await conn.execute(text(f"UPDATE support_tickets SET {', '.join(sets)} WHERE ticket_id=:t"), p)
    for change in changes:
        await _insert_message(
            conn,
            ticket_id,
            actor_discord_id,
            actor_customer_id,
            actor_name,
            "system",
            f"{actor_name} changed {change}",
        )
    await audit(
        conn,
        actor_kind="customer" if actor_customer_id else "discord",
        actor_id=str(actor_customer_id) if actor_customer_id else actor_discord_id,
        action="support.ticket_updated",
        target=ticket_id,
        detail={"changes": changes, "owner_close": owner_close},
        request=request,
    )
    thread = r[16]
    if "status" in p:
        await _post(
            ticket_id,
            thread,
            _embed(
                f"Status: `{t['status']}` → `{status}` (by {actor_name})",
                author="⚙️ Status changed",
                color=0x7F8C8D,
            ),
        )
        if status == "closed":
            if thread:
                _schedule_delete(thread)
            if not owner_close:
                await _send_transcript(conn, t)
    return await get_ticket(conn, ticket_id, with_snapshot=False)


async def schedule_close(
    conn: AsyncConnection, ticket_id: str, by_discord_id: str, by_name: str
) -> datetime:
    """'Close in 24h': pressing again re-arms it; any reply in the meantime cancels it."""
    at = _now() + CLOSE_DELAY
    r = (
        await conn.execute(
            text(
                "UPDATE support_tickets SET pending_close_at=:at, pending_close_by=:b, "
                "pending_close_by_name=:n, updated_ts=now() WHERE ticket_id=:t "
                "AND status <> 'closed' RETURNING discord_thread_id"
            ),
            {"at": at, "b": by_discord_id, "n": by_name, "t": ticket_id},
        )
    ).first()
    if r is None:
        raise HTTPException(409, "this ticket is closed")
    await _post(
        ticket_id,
        r[0],
        _embed(
            f"{by_name} scheduled this ticket to close <t:{int(at.timestamp())}:R>. "
            "Any reply here cancels it.",
            author="⏳ Closing in 24h",
            color=0x7F8C8D,
        ),
    )
    return at


async def run_autoclose(conn: AsyncConnection, now: datetime) -> int:
    """Worker job: close tickets whose 'close in 24h' came due."""
    due = (
        await conn.execute(
            text(
                "SELECT ticket_id, pending_close_by, pending_close_by_name, opener_discord_id "
                "FROM support_tickets WHERE pending_close_at <= :now AND status <> 'closed' "
                "ORDER BY pending_close_at LIMIT 50 FOR UPDATE SKIP LOCKED"
            ),
            {"now": now},
        )
    ).all()
    for tid, by, by_name, opener in due:
        cust = await customer_for(conn, by) if by else None
        await update_ticket(
            conn,
            tid,
            actor_discord_id=by,
            actor_customer_id=cust[0] if cust else None,
            actor_name=by_name or "system",
            status="closed",
            owner_close=by == opener,
        )
    return len(due)


async def refresh_snapshot(
    conn: AsyncConnection, ticket_id: str, actor_name: str, actor_customer_id: UUID | None
) -> dict:
    r = await _row(conn, ticket_id, lock=True)
    if r is None:
        raise HTTPException(404, "ticket not found")
    snap = await snapshot(conn, r[1], r[2])
    cust = await customer_for(conn, r[1])
    await conn.execute(
        text(
            "UPDATE support_tickets SET context_snapshot=CAST(:s AS jsonb), customer_id=:c, "
            "updated_ts=now() WHERE ticket_id=:t"
        ),
        {"s": _json(snap), "c": cust[0] if cust else None, "t": ticket_id},
    )
    await _insert_message(
        conn,
        ticket_id,
        None,
        actor_customer_id,
        actor_name,
        "system",
        f"{actor_name} refreshed the account snapshot",
    )
    return await get_ticket(conn, ticket_id, with_snapshot=True)


# --- bans ----------------------------------------------------------------------------------


async def list_bans(conn: AsyncConnection) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT b.discord_id, b.reason, c.handle, b.banned_ts FROM support_ticket_bans b "
                "LEFT JOIN customers c ON c.customer_id = b.banned_by ORDER BY b.banned_ts DESC"
            )
        )
    ).all()
    return [
        {"discord_id": r[0], "reason": r[1], "banned_by": r[2], "banned": r[3].isoformat()}
        for r in rows
    ]


async def set_ban(conn: AsyncConnection, discord_id: str, reason: str, by: UUID) -> None:
    await conn.execute(
        text(
            "INSERT INTO support_ticket_bans (discord_id, reason, banned_by) VALUES (:d, :r, :b) "
            "ON CONFLICT (discord_id) DO UPDATE SET reason=EXCLUDED.reason, "
            "banned_by=EXCLUDED.banned_by, banned_ts=now()"
        ),
        {"d": discord_id, "r": reason, "b": by},
    )


async def lift_ban(conn: AsyncConnection, discord_id: str) -> bool:
    r = await conn.execute(
        text("DELETE FROM support_ticket_bans WHERE discord_id=:d"), {"d": discord_id}
    )
    return r.rowcount > 0
