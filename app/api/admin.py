from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, get_conn, require_admin
from app.config import settings
from app.security import new_token
from app.services import accounts as accts
from app.services import lending, notes, rails, settings_admin, webhooks
from app.services.accounts import admin_step_up
from app.services.audit import audit
from app.services.ledger import reverse_journal

router = APIRouter(prefix="/admin", tags=["admin"])
# Actions that move money or change who can: each one is confirmed with a code DM'd to the
# admin, bound to that exact request (see accounts.admin_step_up). A stolen admin session alone
# cannot reverse a journal, release a held withdrawal or mint a partner secret.


@router.get("/summary")
async def summary(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    one = lambda r: str(r.scalar() or 0)  # noqa: E731
    return {
        "customer_balances": one(
            await conn.execute(
                text(
                    "SELECT SUM(b.balance) FROM account_balances b JOIN accounts a USING (account_id) "
                    "WHERE a.owner_kind IN ('customer','org','partner')"
                )
            )
        ),
        "loans_outstanding": one(
            await conn.execute(
                text(
                    "SELECT -SUM(b.balance) FROM account_balances b JOIN accounts a USING (account_id) "
                    "WHERE a.owner_kind='loan'"
                )
            )
        ),
        "net_deposited": one(
            await conn.execute(
                text(
                    "SELECT -SUM(b.balance) FROM account_balances b JOIN accounts a USING (account_id) "
                    "WHERE a.owner_kind='system' AND a.kind IN ('clearing_inbound','clearing_outbound')"
                )
            )
        ),
        "held_withdrawals": one(
            await conn.execute(text("SELECT count(*) FROM withdrawals WHERE status='held'"))
        ),
        "unmatched_deposits": one(
            await conn.execute(
                text("SELECT count(*) FROM rail_transactions WHERE status='unmatched'")
            )
        ),
        "pending_loans": one(
            await conn.execute(text("SELECT count(*) FROM loans WHERE status='pending'"))
        ),
        "notes_checked": one(await conn.execute(text("SELECT count(*) FROM note_checks"))),
        "note_mismatches": one(
            await conn.execute(text("SELECT count(*) FROM note_checks WHERE NOT ok"))
        ),
        "drift": one(
            await conn.execute(
                text(
                    "SELECT count(*) FROM (SELECT b.account_id FROM account_balances b LEFT JOIN postings p "
                    "USING (account_id) GROUP BY b.account_id, b.balance "
                    "HAVING b.balance <> COALESCE(SUM(p.amount),0)) d"
                )
            )
        ),
    }


@router.get("/customers")
async def customers(
    q: str = "", _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT customer_id, handle, display_name, role, status, discord_id, created_ts "
                "FROM customers WHERE handle ILIKE :q OR display_name ILIKE :q ORDER BY created_ts DESC LIMIT 100"
            ),
            {"q": f"%{q}%"},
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
        }
        for r in rows
    ]


class Status(BaseModel):
    status: str = Field(pattern="^(active|frozen|closed)$")


@router.post("/customers/{customer_id}/status")
async def customer_status(
    customer_id: UUID,
    body: Status,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if customer_id == admin.customer_id:
        raise HTTPException(400, "cannot change your own status")
    await admin_step_up(conn, request, admin, body.model_dump())
    await conn.execute(
        text("UPDATE customers SET status=:s WHERE customer_id=:c"),
        {"s": body.status, "c": customer_id},
    )
    if body.status != "active":
        await conn.execute(text("DELETE FROM sessions WHERE customer_id=:c"), {"c": customer_id})
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="customer.status",
        target=str(customer_id),
        detail={"status": body.status},
    )
    return {"ok": True}


@router.post("/accounts/{account_id}/status")
async def account_status(
    account_id: UUID,
    body: Status,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    kind = (
        await conn.execute(
            text("SELECT owner_kind FROM accounts WHERE account_id=:a"), {"a": account_id}
        )
    ).scalar()
    if kind is None:
        raise HTTPException(404, "account not found")
    if kind in ("system", "loan"):
        # Freezing clearing or fee accounts stops every deposit and withdrawal in the bank.
        raise HTTPException(400, f"{kind} accounts cannot be changed")
    await admin_step_up(conn, request, admin, body.model_dump())
    await conn.execute(
        text("UPDATE accounts SET status=:s WHERE account_id=:a"),
        {"s": body.status, "a": account_id},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="account.status",
        target=str(account_id),
        detail={"status": body.status},
    )
    return {"ok": True}


class Limits(BaseModel):
    daily_out_limit: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=4)
    overdraft_limit: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=4)
    overdraft_apr: Decimal | None = Field(default=None, ge=0, le=1)
    interest_rate_apy: Decimal | None = Field(default=None, ge=0, le=1)


@router.post("/accounts/{account_id}/limits")
async def limits(
    account_id: UUID,
    body: Limits,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    changes = {k: v for k, v in body.model_dump().items() if k in body.model_fields_set}
    if not changes:
        raise HTTPException(400, "nothing to change")
    await admin_step_up(conn, request, admin, {k: str(v) for k, v in changes.items()})
    sets = ", ".join(f"{k}=:{k}" for k in changes)  # keys come from the model, not the client
    # Own terms from now on: product changes no longer touch this account (see reset-terms).
    await conn.execute(
        text(f"UPDATE accounts SET {sets}, custom_terms=TRUE WHERE account_id=:a"),
        {**changes, "a": account_id},
    )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="account.limits",
        target=str(account_id),
        detail={k: str(v) for k, v in changes.items()},
    )
    return {"ok": True}


@router.post("/accounts/{account_id}/reset-terms")
async def reset_terms(
    account_id: UUID,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if not await settings_admin.reset_terms(conn, account_id):
        raise HTTPException(404, "account has no product")
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="account.terms_reset",
        target=str(account_id),
    )
    return {"ok": True}


# --- pages, account products, withdrawal methods -------------------------------------------


class NoteSchedule(BaseModel):
    enabled: bool
    weekday: int = Field(ge=0, le=6)  # 0 = Monday
    hour: int = Field(ge=0, le=23)  # UTC


async def _note_schedule_view(conn: AsyncConnection) -> dict:
    sched = await settings_admin.note_schedule(conn)
    last = (
        await conn.execute(
            text(
                "SELECT finished_ts, detail FROM job_runs WHERE name=:n "
                "ORDER BY run_date DESC LIMIT 1"
            ),
            {"n": notes.WEEKLY_JOB},
        )
    ).first()
    now = datetime.now(UTC)
    due = notes.due_at(now, sched)
    ran = (
        await conn.execute(
            text("SELECT 1 FROM job_runs WHERE name=:n AND run_date=:d"),
            {"n": notes.WEEKLY_JOB, "d": due.date() - timedelta(days=sched["weekday"])},
        )
    ).first()
    if ran:  # this week's is done; otherwise a passed time means it goes out on the next tick
        due += timedelta(days=7)
    return {
        **sched,
        "notes_on": bool(settings.note_key),
        "next_run": due.isoformat() if sched["enabled"] else None,
        "last_run": last[0].isoformat() if last else None,
        "last_result": last[1] if last else None,
    }


@router.get("/note-schedule")
async def get_note_schedule(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    return await _note_schedule_view(conn)


@router.put("/note-schedule")
async def put_note_schedule(
    body: NoteSchedule,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    out = await settings_admin.save_note_schedule(conn, body.model_dump())
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="settings.note_schedule",
        detail=out,
    )
    return await _note_schedule_view(conn)


class Pages(BaseModel):
    disabled: list[str] = Field(max_length=len(settings_admin.PAGES))


@router.get("/pages")
async def get_pages(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    return {
        "pages": list(settings_admin.PAGES),
        "disabled": sorted(await settings_admin.disabled_pages(conn)),
    }


@router.put("/pages")
async def put_pages(
    body: Pages,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    unknown = set(body.disabled) - set(settings_admin.PAGES)
    if unknown:
        raise HTTPException(400, f"unknown page {sorted(unknown)[0]}")
    out = await settings_admin.set_disabled_pages(conn, set(body.disabled))
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="settings.pages",
        detail={"disabled": out},
    )
    return {"disabled": out}


Money = Field(default=None, ge=0, max_digits=16, decimal_places=4)
Rate = Field(default=None, ge=0, le=1, max_digits=8, decimal_places=6)


class ProductIn(BaseModel):
    """Only fields present in the request change. daily_out_limit and monthly_fee_waive_min
    accept null (no limit, never waived)."""

    interest_rate_apy: Decimal | None = Rate
    daily_out_limit: Decimal | None = Money
    overdraft_limit: Decimal | None = Money
    overdraft_apr: Decimal | None = Rate
    monthly_fee: Decimal | None = Money
    monthly_fee_waive_min: Decimal | None = Money
    transfer_fee_flat: Decimal | None = Money
    transfer_fee_pct: Decimal | None = Rate


NULLABLE_PRODUCT = {"daily_out_limit", "monthly_fee_waive_min"}


@router.get("/products")
async def get_products(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    return await settings_admin.list_products(conn)


@router.put("/products/{kind}")
async def put_product(
    kind: str,
    body: ProductIn,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if kind not in settings_admin.PRODUCT_KINDS:
        raise HTTPException(404, "unknown account type")
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    bad = [k for k, v in changes.items() if v is None and k not in NULLABLE_PRODUCT]
    if bad:
        raise HTTPException(400, f"{bad[0]} cannot be empty")
    if not changes:
        raise HTTPException(400, "nothing to change")
    updated = await settings_admin.save_product(conn, kind, changes)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="settings.product",
        target=kind,
        detail={k: None if v is None else str(v) for k, v in changes.items()},
    )
    return {"ok": True, "accounts_updated": updated}


class MethodIn(BaseModel):
    """Only fields present in the request change. label, note, min and max accept null."""

    enabled: bool | None = None
    label: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=200)
    min_amount: Decimal | None = Money
    max_amount: Decimal | None = Money
    fee_flat: Decimal | None = Money
    fee_pct: Decimal | None = Rate


@router.get("/withdrawal-methods")
async def get_methods(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    return await settings_admin.list_methods(conn)


@router.put("/withdrawal-methods/{rail}")
async def put_method(
    rail: str,
    body: MethodIn,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if rail not in rails.enabled_rails():
        raise HTTPException(404, "unknown withdrawal method")
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    for k in ("label", "note"):
        if k in changes and changes[k] is not None:
            changes[k] = changes[k].strip() or None
    bad = [k for k in ("enabled", "fee_flat", "fee_pct") if k in changes and changes[k] is None]
    if bad:
        raise HTTPException(400, f"{bad[0]} cannot be empty")
    if not changes:
        raise HTTPException(400, "nothing to change")
    merged = {**(await settings_admin.get_method(conn, rail)), **changes}
    if (
        merged["min_amount"] is not None
        and merged["max_amount"] is not None
        and merged["min_amount"] > merged["max_amount"]
    ):
        raise HTTPException(400, "minimum is above maximum")
    await settings_admin.save_method(conn, rail, changes)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="settings.withdrawal_method",
        target=rail,
        detail={k: None if v is None else str(v) for k, v in changes.items()},
    )
    return {"ok": True}


@router.post("/journals/{journal_id}/reverse")
async def reverse(
    journal_id: UUID,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    from app.services.ledger import LedgerError

    await admin_step_up(conn, request, admin, {"journal_id": str(journal_id)})
    try:
        jid, created = await reverse_journal(
            conn,
            journal_id,
            idempotency_key=f"admin-reverse:{journal_id}",
            memo="reversed by admin",
        )
    except LedgerError as e:
        raise HTTPException(409, str(e)) from e
    if created:
        await audit(
            conn,
            actor_kind="customer",
            actor_id=str(admin.customer_id),
            action="journal.reversed",
            target=str(journal_id),
        )
    return {"journal_id": str(jid), "created": created}


@router.get("/audit")
async def audit_log(
    limit: int = 100,
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT ts, actor_kind, actor_id, action, target, detail FROM audit_log "
                "ORDER BY audit_id DESC LIMIT :l"
            ),
            {"l": min(limit, 500)},
        )
    ).all()
    return [
        {
            "ts": r[0].isoformat(),
            "actor_kind": r[1],
            "actor_id": r[2],
            "action": r[3],
            "target": r[4],
            "detail": r[5],
        }
        for r in rows
    ]


# --- lending -------------------------------------------------------------------------------


@router.get("/loans")
async def loans(
    status: str = "pending",
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT l.loan_id, c.handle, p.name, l.principal, l.term_months, l.score, l.status, "
                "l.created_ts FROM loans l JOIN customers c USING (customer_id) JOIN loan_products p "
                "USING (product_id) WHERE l.status=:s ORDER BY l.created_ts"
            ),
            {"s": status},
        )
    ).all()
    return [
        {
            "loan_id": str(r[0]),
            "customer": r[1],
            "product": r[2],
            "principal": str(r[3]),
            "term_months": r[4],
            "score": r[5],
            "status": r[6],
            "created": r[7].isoformat(),
        }
        for r in rows
    ]


class Decision(BaseModel):
    note: str | None = Field(default=None, max_length=200)


@router.post("/loans/{loan_id}/approve")
async def approve(
    loan_id: UUID,
    body: Decision,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, {"loan_id": str(loan_id), **body.model_dump()})
    await lending.disburse(conn, loan_id, decided_by=admin.customer_id, note=body.note)
    return {"status": "active"}


@router.post("/loans/{loan_id}/reject")
async def reject(
    loan_id: UUID,
    body: Decision,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await lending.reject(conn, loan_id, admin.customer_id, body.note)
    return {"status": "rejected"}


@router.post("/loans/{loan_id}/writeoff")
async def writeoff(
    loan_id: UUID,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, {"loan_id": str(loan_id)})
    return await lending.write_off(conn, loan_id, admin.customer_id)


# --- rails ---------------------------------------------------------------------------------


@router.get("/withdrawals")
async def withdrawals(
    status: str = "held",
    _: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT withdrawal_id, rail, destination, amount, status, error, created_ts FROM withdrawals "
                "WHERE status=:s ORDER BY created_ts"
            ),
            {"s": status},
        )
    ).all()
    return [
        {
            "withdrawal_id": str(r[0]),
            "rail": r[1],
            "destination": r[2],
            "amount": str(r[3]),
            "status": r[4],
            "error": r[5],
            "created": r[6].isoformat(),
        }
        for r in rows
    ]


class Resolve(BaseModel):
    outcome: str = Field(pattern="^(refund|completed)$")


@router.post("/withdrawals/{withdrawal_id}/resolve")
async def resolve_withdrawal(
    withdrawal_id: UUID,
    body: Resolve,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(
        conn, request, admin, {"withdrawal_id": str(withdrawal_id), **body.model_dump()}
    )
    return await rails.resolve_held(conn, withdrawal_id, body.outcome, admin.customer_id)


@router.get("/deposits/unmatched")
async def unmatched(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    """Parked inbound payments, with whatever the feed told us about the sender so the person
    assigning them can see who they are for without opening the database."""
    rows = (
        await conn.execute(
            text(
                "SELECT t.rail, t.external_id, t.amount, t.reference, t.created_ts, t.payer, "
                "t.raw->>'memo', l.mc_username, c.handle "
                "FROM rail_transactions t "
                "LEFT JOIN minecraft_links l ON t.rail='dc_treasury' AND l.mc_uuid = t.payer "
                "LEFT JOIN customers c ON c.customer_id = l.customer_id "
                "WHERE t.status='unmatched' ORDER BY t.created_ts"
            )
        )
    ).all()
    out = []
    for r in rows:
        reason = ""
        if r[0] == "dc_treasury":
            if r[8] is None:
                reason = "sender has no linked Minecraft account"
            else:
                reason = "no account number in memo"
        out.append(
            {
                "rail": r[0],
                "external_id": r[1],
                "amount": str(r[2]),
                "reference": r[3],
                "created": r[4].isoformat(),
                "payer": r[5],
                "memo": r[6],
                "payer_name": r[7],
                "payer_handle": r[8],
                "reason": reason,
            }
        )
    return out


class ResolveDeposit(BaseModel):
    rail: str
    external_id: str
    destination: str


@router.post("/deposits/resolve")
async def resolve_deposit(
    body: ResolveDeposit,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, body.model_dump())
    return {
        "status": await rails.resolve_unmatched(
            conn, body.rail, body.external_id, body.destination, admin.customer_id
        )
    }


class RailClientIn(BaseModel):
    client_id: str = Field(pattern="^[a-z][a-z0-9_]{2,30}$")
    label: str = Field(default="", max_length=60)
    webhook_url: str | None = Field(default=None, max_length=300)


@router.post("/rail-clients")
async def create_rail_client(
    body: RailClientIn,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, body.model_dump())
    if (
        await conn.execute(
            text("SELECT 1 FROM rail_clients WHERE client_id=:c"), {"c": body.client_id}
        )
    ).first():
        raise HTTPException(409, "client exists")
    acct = await accts.open_account(
        conn,
        owner_kind="partner",
        owner_id=body.client_id,
        kind="settlement",
        nickname=body.label or body.client_id,
    )
    await conn.execute(
        text("UPDATE accounts SET daily_out_limit=NULL WHERE account_id=:a"), {"a": acct}
    )
    secret = "rcs_" + new_token(32)
    await conn.execute(
        text(
            "INSERT INTO rail_clients (client_id, secret, label, account_id) VALUES (:c,:s,:l,:a)"
        ),
        {"c": body.client_id, "s": secret, "l": body.label, "a": acct},
    )
    out = {
        "client_id": body.client_id,
        "secret": secret,
        "settlement_account_id": str(acct),
        "note": "secret shown once",
    }
    if body.webhook_url:
        try:
            out["webhook"] = await webhooks.register(
                conn, "rail_client", body.client_id, body.webhook_url
            )
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        action="railclient.created",
        target=body.client_id,
    )
    return out


class MockDeposit(BaseModel):
    destination: str
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)


@router.post("/dev/mock-deposit")
async def mock_deposit(
    body: MockDeposit,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if settings.environment not in ("dev", "test") and not settings.dev_login:
        raise HTTPException(404, "not found")
    from uuid import uuid4

    return {
        "status": await rails.credit_deposit(
            conn,
            rail="mock",
            external_id=str(uuid4()),
            amount=body.amount,
            reference=body.destination,
        )
    }


@router.get("/dc/status")
async def dc_status(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    from app.services import dc_treasury as dc

    if "dc_treasury" not in rails.enabled_rails():
        return {
            "enabled": False,
            "note": "set BANK_DC_TOKEN and BANK_DC_ACCOUNT_ID, then restart api and worker",
        }
    rail = rails.get_rail("dc_treasury")
    out: dict = {"enabled": True, "healthy": await rail.health()}
    try:
        out["deposit_account_balance"] = str(await rail.get_balance())
    except dc.DcError as e:
        out["deposit_account_balance"] = f"error: {e.code}"
    out["watermark"] = (
        await conn.execute(text("SELECT cursor FROM rail_cursors WHERE rail='dc_treasury'"))
    ).scalar()
    out["credited_24h"] = str(
        (
            await conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount),0) FROM rail_transactions WHERE rail='dc_treasury' "
                    "AND status='credited' AND created_ts > now() - interval '24 hours'"
                )
            )
        ).scalar()
    )
    out["unmatched"] = (
        await conn.execute(
            text(
                "SELECT count(*) FROM rail_transactions WHERE rail='dc_treasury' AND status='unmatched'"
            )
        )
    ).scalar()
    out["links"] = (await conn.execute(text("SELECT count(*) FROM minecraft_links"))).scalar()
    return out
