"""Business banking: orgs, members, maker-checker approvals, invoices, payroll."""

import json
import re
import secrets
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services import accounts as accts
from app.services.audit import audit


async def org_of_account(
    conn: AsyncConnection, account_id: UUID
) -> tuple[UUID, Decimal | None] | None:
    row = (
        await conn.execute(
            text(
                "SELECT o.org_id, o.approval_threshold FROM accounts a "
                "JOIN orgs o ON a.owner_kind='org' AND a.owner_id = CAST(o.org_id AS text) "
                "WHERE a.account_id = :a"
            ),
            {"a": account_id},
        )
    ).first()
    return (row[0], row[1]) if row else None


# --- company alias -------------------------------------------------------------------------
# Every business names its in-game company (the Exchange's business_account_name). DC deposits
# "Business payment: ALIAS -> <our firm>" are credited to it, and its DC withdrawals pay that
# firm. Same rules as the Exchange: 2-64 of these characters, no "->" (it would break the memo
# parsing), unique ignoring case.
BUSINESS_NAME_RE = re.compile(r"^[A-Za-z0-9 ._&'-]+$")
ALIAS_TAKEN = "That business name is already taken."


def clean_business_name(v: str | None) -> str:
    v = " ".join((v or "").split())
    if not 2 <= len(v) <= 64:
        raise ValueError("Business name must be 2-64 characters.")
    if not BUSINESS_NAME_RE.match(v) or "->" in v:
        raise ValueError("Use letters, numbers, spaces and . _ & ' - only.")
    return v


async def check_alias(conn, name: str, org_id: UUID | None, creator: UUID | None = None) -> None:
    """Refuse a name that would route someone else's money: our own and watched firms, and a
    player's Minecraft name (their own business payments would land here) unless that player is
    a member of this business."""
    from app.config import settings
    from app.services import dc_treasury

    reserved = {settings.dc_firm_name.lower()} | {f[0].lower() for f in dc_treasury.watch_firms()}
    if name.lower() in reserved - {""}:
        raise HTTPException(409, ALIAS_TAKEN)
    player = (
        await conn.execute(
            text(
                "SELECT 1 FROM minecraft_links l WHERE LOWER(l.mc_username)=LOWER(:n) "
                "AND l.customer_id IS DISTINCT FROM CAST(:c AS uuid) "
                "AND NOT EXISTS (SELECT 1 FROM org_members m WHERE m.customer_id = l.customer_id "
                "  AND m.org_id = CAST(:o AS uuid))"
            ),
            {
                "n": name,
                "o": str(org_id) if org_id else None,
                "c": str(creator) if creator else None,
            },
        )
    ).first()
    if player:
        raise HTTPException(409, "That name belongs to a player. Use your company's in-game name.")


async def set_business_name(conn, org_id: UUID, name: str, *, actor: UUID) -> None:
    await check_alias(conn, name, org_id)
    try:
        async with conn.begin_nested():
            r = await conn.execute(
                text("UPDATE orgs SET business_name=:n WHERE org_id=:o"),
                {"n": name, "o": org_id},
            )
    except IntegrityError as e:
        raise HTTPException(409, ALIAS_TAKEN) from e
    if r.rowcount != 1:
        raise HTTPException(404, "business not found")
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(actor),
        action="org.business_name",
        target=str(org_id),
        detail={"business_name": name},
    )


async def alias_of(conn, org_id: UUID) -> str | None:
    return (
        await conn.execute(text("SELECT business_name FROM orgs WHERE org_id=:o"), {"o": org_id})
    ).scalar()


async def require_alias(conn, org_id: UUID) -> str:
    """Money leaves a business only once it has named its company."""
    name = await alias_of(conn, org_id)
    if not name:
        raise HTTPException(409, "business_name_required")
    return name


async def payout_firm(conn, account_id: UUID) -> str | None:
    """The DC payout destination of a business account ("firm:<alias>"), None for anyone else's.
    Business money goes back to the company's in-game firm, never to a member."""
    from app.services.rails import FIRM_PREFIX

    org = await org_of_account(conn, account_id)
    return FIRM_PREFIX + await require_alias(conn, org[0]) if org else None


async def create_org(conn, customer_id: UUID, name: str, handle: str, business_name: str) -> UUID:
    taken = (await conn.execute(text("SELECT 1 FROM orgs WHERE handle=:h"), {"h": handle})).first()
    if taken:
        raise HTTPException(409, "handle taken")
    await check_alias(conn, business_name, None, creator=customer_id)
    try:
        async with conn.begin_nested():
            org_id = (
                await conn.execute(
                    text(
                        "INSERT INTO orgs (name, handle, created_by, business_name) "
                        "VALUES (:n,:h,:c,:b) RETURNING org_id"
                    ),
                    {"n": name, "h": handle, "c": customer_id, "b": business_name},
                )
            ).scalar_one()
    except IntegrityError as e:
        raise HTTPException(409, ALIAS_TAKEN) from e
    await conn.execute(
        text("INSERT INTO org_members (org_id, customer_id, role) VALUES (:o,:c,'owner')"),
        {"o": org_id, "c": customer_id},
    )
    await accts.open_account(
        conn, owner_kind="org", owner_id=str(org_id), kind="checking", nickname="Operating"
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer_id),
        action="org.created",
        target=str(org_id),
    )
    return org_id


async def customer_by_id(conn, customer_id: UUID):
    from app.auth import Customer

    row = (
        await conn.execute(
            text(
                "SELECT customer_id, handle, display_name, role, discord_id, visible "
                "FROM customers WHERE customer_id=:c"
            ),
            {"c": customer_id},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "customer not found")
    return Customer(*row)


async def member_role(conn, org_id: UUID, customer_id: UUID) -> str | None:
    return (
        await conn.execute(
            text("SELECT role FROM org_members WHERE org_id=:o AND customer_id=:c"),
            {"o": org_id, "c": customer_id},
        )
    ).scalar()


async def require_org_perm(conn, org_id: UUID, customer_id: UUID, perm: str) -> str:
    role = await member_role(conn, org_id, customer_id)
    if role is None or perm not in accts.ORG_PERMS.get(role, set()):
        raise HTTPException(404, "organization not found")
    return role


async def operating_account(conn, org_id: UUID) -> UUID:
    return (
        await conn.execute(
            text(
                "SELECT account_id FROM accounts WHERE owner_kind='org' AND owner_id=:o "
                "AND kind='checking' ORDER BY created_ts LIMIT 1"
            ),
            {"o": str(org_id)},
        )
    ).scalar_one()


# --- maker-checker -------------------------------------------------------------------------


APPROVAL_KINDS = ("transfer", "payroll", "withdrawal", "checkout", "invoice", "schedule")


async def maybe_queue_for_approval(
    conn, *, customer, from_account: UUID, amount: Decimal, kind: str, payload: dict
) -> UUID | None:
    """Every way money can leave an org account goes through here: if the org has an approval
    threshold and the amount reaches it, the action is parked for a second member (decide())
    and its id returned; otherwise None and the caller proceeds. payload["idem"] dedupes."""
    assert kind in APPROVAL_KINDS and payload.get("idem")
    org = await org_of_account(conn, from_account)
    if org:
        await require_alias(conn, org[0])
    if not org or org[1] is None or Decimal(amount) < org[1]:
        return None
    existing = (
        await conn.execute(
            text("SELECT action_id FROM pending_actions WHERE payload->>'idem' = :i"),
            {"i": payload["idem"]},
        )
    ).scalar()
    if existing:
        return existing
    aid = (
        await conn.execute(
            text(
                "INSERT INTO pending_actions (org_id, kind, payload, requested_by) "
                "VALUES (:o, :k, CAST(:p AS jsonb), :r) RETURNING action_id"
            ),
            {"o": org[0], "k": kind, "p": json.dumps(payload), "r": customer.customer_id},
        )
    ).scalar_one()
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="approval.requested",
        target=str(aid),
        detail=payload,
    )
    return aid


async def decide(conn, customer, action_id: UUID, approve: bool) -> dict:
    row = (
        await conn.execute(
            text(
                "SELECT org_id, kind, payload, requested_by, status FROM pending_actions "
                "WHERE action_id = :a FOR UPDATE"
            ),
            {"a": action_id},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "not found")
    await require_org_perm(conn, row[0], customer.customer_id, "approve")
    if row[4] != "pending":
        raise HTTPException(409, f"already {row[4]}")
    if row[3] == customer.customer_id:
        raise HTTPException(403, "a different member must approve")
    result: dict = {}
    if approve:
        await require_alias(conn, row[0])
        p = row[2]
        # The requester must still be allowed to spend from the account: approval confirms
        # their request, it does not lend them the approver's rights.
        if "from" in p and "pay" not in await accts.access(conn, row[3], UUID(p["from"])):
            raise HTTPException(409, "the requester no longer has access to the source account")
        if row[1] == "transfer":
            r = await accts.transfer(
                conn,
                actor=row[3],
                from_account=UUID(p["from"]),
                to_account=UUID(p["to"]),
                amount=Decimal(p["amount"]),
                memo=p["memo"],
                idempotency_key=p["idem"],
                check_access=False,
            )
            result = {"journal_id": str(r.journal_id)}
        elif row[1] == "payroll":
            result = await execute_payroll(conn, UUID(p["batch_id"]), actor=row[3])
        elif row[1] == "withdrawal":
            from app.services import rails

            result = await rails.execute_withdrawal(conn, row[3], p)
        elif row[1] == "checkout":
            from app.services import cards

            requester = await customer_by_id(conn, row[3])
            result = await cards.pay_checkout_with_account(
                conn, requester, p["token"], UUID(p["from"])
            )
        elif row[1] == "invoice":
            requester = await customer_by_id(conn, row[3])
            result = await pay_invoice(conn, requester, p["token"], UUID(p["from"]), "")
        elif row[1] == "schedule":
            result = await accts.insert_schedule(conn, row[3], p)
    await conn.execute(
        text(
            "UPDATE pending_actions SET status=:s, decided_by=:d, decided_ts=now(), "
            "result=CAST(:r AS jsonb) WHERE action_id=:a"
        ),
        {
            "s": "approved" if approve else "rejected",
            "d": customer.customer_id,
            "r": json.dumps(result),
            "a": action_id,
        },
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action=f"approval.{'approved' if approve else 'rejected'}",
        target=str(action_id),
    )
    return {"status": "approved" if approve else "rejected", "result": result}


# --- payroll -------------------------------------------------------------------------------


async def execute_payroll(conn, batch_id: UUID, *, actor: UUID) -> dict:
    b = (
        await conn.execute(
            text(
                "SELECT from_account, status, label FROM payroll_batches WHERE batch_id=:b FOR UPDATE"
            ),
            {"b": batch_id},
        )
    ).first()
    if b is None:
        raise HTTPException(404, "batch not found")
    if b[1] == "executed":
        return {"status": "executed", "replayed": True}
    items = (
        await conn.execute(
            text("SELECT item_id, to_account, amount, memo FROM payroll_items WHERE batch_id=:b"),
            {"b": batch_id},
        )
    ).all()
    for it in items:
        await accts.transfer(
            conn,
            actor=actor,
            from_account=b[0],
            to_account=it[1],
            amount=it[2],
            memo=it[3] or b[2],
            idempotency_key=f"payroll:{batch_id}:{it[0]}",
            kind="payroll",
            check_access=False,
        )
    await conn.execute(
        text("UPDATE payroll_batches SET status='executed', executed_ts=now() WHERE batch_id=:b"),
        {"b": batch_id},
    )
    return {"status": "executed", "paid": len(items)}


async def submit_payroll(conn, customer, batch_id: UUID) -> dict:
    b = (
        await conn.execute(
            text(
                "SELECT org_id, from_account, total, status FROM payroll_batches WHERE batch_id=:b"
            ),
            {"b": batch_id},
        )
    ).first()
    if b is None:
        raise HTTPException(404, "batch not found")
    await require_org_perm(conn, b[0], customer.customer_id, "pay")
    if b[3] != "draft":
        raise HTTPException(409, f"batch is {b[3]}")
    await require_alias(conn, b[0])
    org = await org_of_account(conn, b[1])
    if org and org[1] is not None and b[2] >= org[1]:
        aid = (
            await conn.execute(
                text(
                    "INSERT INTO pending_actions (org_id, kind, payload, requested_by) "
                    "VALUES (:o,'payroll',CAST(:p AS jsonb),:r) RETURNING action_id"
                ),
                {
                    "o": b[0],
                    "p": json.dumps({"batch_id": str(batch_id), "idem": f"payroll:{batch_id}"}),
                    "r": customer.customer_id,
                },
            )
        ).scalar_one()
        await conn.execute(
            text("UPDATE payroll_batches SET status='pending_approval' WHERE batch_id=:b"),
            {"b": batch_id},
        )
        return {"status": "pending_approval", "action_id": str(aid)}
    return await execute_payroll(conn, batch_id, actor=customer.customer_id)


# --- invoices ------------------------------------------------------------------------------


async def create_invoice(
    conn, customer, org_id: UUID, *, amount, description, bill_to, due
) -> dict:
    await require_org_perm(conn, org_id, customer.customer_id, "pay")
    await require_alias(conn, org_id)
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:o))"), {"o": f"inv:{org_id}"})
    n = (
        await conn.execute(text("SELECT count(*) FROM invoices WHERE org_id=:o"), {"o": org_id})
    ).scalar_one()
    number = f"INV-{n + 1:04d}"
    bill_acct = None
    if bill_to:
        bill_acct = await accts.resolve_destination(conn, bill_to)
    token = secrets.token_urlsafe(24)
    iid = (
        await conn.execute(
            text(
                "INSERT INTO invoices (org_id, number, bill_to_account, bill_to_label, description, "
                "amount, due_date, token, created_by) VALUES (:o,:n,:b,:l,:d,:a,:due,:t,:c) "
                "RETURNING invoice_id"
            ),
            {
                "o": org_id,
                "n": number,
                "b": bill_acct,
                "l": bill_to,
                "d": description,
                "a": amount,
                "due": due,
                "t": token,
                "c": customer.customer_id,
            },
        )
    ).scalar_one()
    return {"invoice_id": str(iid), "number": number, "link": f"/invoice/{token}"}


async def pay_invoice(conn, customer, token: str, from_account: UUID, idem: str) -> dict:
    inv = (
        await conn.execute(
            text(
                "SELECT invoice_id, org_id, number, amount, status, bill_to_account FROM invoices "
                "WHERE token=:t FOR UPDATE"
            ),
            {"t": token},
        )
    ).first()
    if inv is None:
        raise HTTPException(404, "invoice not found")
    if inv[4] == "paid":
        raise HTTPException(409, "already paid")
    if inv[4] != "open":
        raise HTTPException(409, f"invoice is {inv[4]}")
    if inv[5] is not None and inv[5] != from_account:
        raise HTTPException(403, "invoice is addressed to a different account")
    dest = await operating_account(conn, inv[1])
    r = await accts.transfer(
        conn,
        actor=customer.customer_id,
        from_account=from_account,
        to_account=dest,
        amount=inv[3],
        memo=f"Invoice {inv[2]}",
        idempotency_key=f"invoice:{inv[0]}",
        kind="payment",
    )
    await conn.execute(
        text(
            "UPDATE invoices SET status='paid', paid_ts=now(), paid_journal=:j WHERE invoice_id=:i"
        ),
        {"j": r.journal_id, "i": inv[0]},
    )
    return {"status": "paid", "journal_id": str(r.journal_id)}


# --- api keys ------------------------------------------------------------------------------

ALL_SCOPES = {"account:read", "payments:write", "merchant:checkout", "invoices:write"}


async def create_api_key(
    conn, customer, owner_kind: str, owner_id: str, scopes: list[str], label: str
) -> dict:
    bad = set(scopes) - ALL_SCOPES
    if bad or not scopes:
        raise HTTPException(400, f"unknown or empty scopes: {sorted(bad)}")
    prefix = "bk_" + secrets.token_hex(4)
    raw = f"{prefix}.{secrets.token_urlsafe(32)}"
    from app.security import sha256_hex

    kid = (
        await conn.execute(
            text(
                "INSERT INTO api_keys (prefix, key_hash, owner_kind, owner_id, label, scopes, created_by) "
                "VALUES (:p,:h,:ok,:oi,:l,:s,:c) RETURNING key_id"
            ),
            {
                "p": prefix,
                "h": sha256_hex(raw),
                "ok": owner_kind,
                "oi": owner_id,
                "l": label,
                "s": scopes,
                "c": customer.customer_id,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="apikey.created",
        target=str(kid),
        detail={"scopes": scopes},
    )
    return {"key_id": str(kid), "api_key": raw, "note": "shown once"}


def new_id() -> UUID:
    return uuid4()
