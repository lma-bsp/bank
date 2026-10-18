from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, current_customer, get_conn
from app.config import settings
from app.services import accounts as svc
from app.services.audit import audit

router = APIRouter(prefix="/api", tags=["accounts"])

Amount = Field(gt=0, max_digits=16, decimal_places=4)


@router.get("/accounts")
async def list_accounts(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    return await svc.list_accounts(conn, customer.customer_id)


class NewAccount(BaseModel):
    kind: str = Field(pattern="^(checking|savings)$")
    nickname: str | None = Field(default=None, max_length=40)


@router.post("/accounts")
async def open_account(
    body: NewAccount,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    n = (
        await conn.execute(
            text("SELECT count(*) FROM accounts WHERE owner_kind='customer' AND owner_id=:o"),
            {"o": str(customer.customer_id)},
        )
    ).scalar_one()
    if n >= 10:
        raise HTTPException(409, "account limit reached")
    aid = await svc.open_account(
        conn,
        owner_kind="customer",
        owner_id=str(customer.customer_id),
        kind=body.kind,
        apy="0.02" if body.kind == "savings" else "0",
        nickname=body.nickname,
    )
    return {"account_id": str(aid)}


class Rename(BaseModel):
    nickname: str = Field(max_length=40)


@router.patch("/accounts/{account_id}")
async def rename(
    account_id: UUID,
    body: Rename,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await svc.require(conn, customer.customer_id, account_id, "manage")
    await conn.execute(
        text("UPDATE accounts SET nickname = :n WHERE account_id = :a"),
        {"n": body.nickname, "a": account_id},
    )
    return {"ok": True}


@router.get("/accounts/{account_id}/history")
async def history(
    account_id: UUID,
    before: int | None = None,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    await svc.require(conn, customer.customer_id, account_id, "view")
    return await svc.history(conn, account_id, before=before)


class TransferIn(BaseModel):
    from_account: UUID
    to: str = Field(min_length=1, max_length=64, description="account id, number, or @handle")
    amount: Decimal = Amount
    memo: str | None = Field(default=None, max_length=80)


@router.post("/transfers", status_code=200)
async def create_transfer(
    body: TransferIn,
    idempotency_key: str | None = Header(default=None, max_length=80),
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    from fastapi.responses import JSONResponse

    from app.services import business

    await svc.require(conn, customer.customer_id, body.from_account, "pay")
    to = await svc.resolve_destination(conn, body.to)
    idem = svc.new_idem(customer.customer_id, idempotency_key)

    # Org money above the org's threshold waits for a second member.
    held = await business.maybe_queue_for_approval(
        conn,
        customer=customer,
        from_account=body.from_account,
        to=to,
        amount=body.amount,
        memo=body.memo,
        idem=idem,
    )
    if held:
        return JSONResponse({"status": "pending_approval", "action_id": str(held)}, status_code=202)

    own = await svc.access(conn, customer.customer_id, to)
    if svc.needs_step_up(body.amount) and not own:
        cid = await svc.start_step_up(
            conn,
            customer,
            "transfer",
            {
                "from": str(body.from_account),
                "to": str(to),
                "amount": str(body.amount),
                "memo": body.memo,
                "idem": idem,
            },
            f"a payment of {body.amount} {settings.currency} to {body.to}",
        )
        return JSONResponse(
            {"status": "step_up_required", "challenge_id": str(cid)}, status_code=202
        )
    r = await svc.transfer(
        conn,
        actor=customer.customer_id,
        from_account=body.from_account,
        to_account=to,
        amount=body.amount,
        memo=body.memo,
        idempotency_key=idem,
    )
    return {"status": "posted", "journal_id": str(r.journal_id), "replayed": not r.created}


class Confirm(BaseModel):
    challenge_id: str = Field(min_length=10, max_length=100)
    code: str = Field(min_length=6, max_length=6)


class ResendIn(BaseModel):
    challenge_id: str = Field(min_length=10, max_length=100)


@router.post("/step-up/resend")
async def resend(
    body: ResendIn,
    request: Request,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    from app.services import twofa

    new_id = await twofa.resend(
        conn,
        body.challenge_id,
        purposes=twofa.STEP_UP,
        request=request,
        customer_id=customer.customer_id,
    )
    return {"status": "step_up_required", "challenge_id": new_id}


@router.post("/step-up/confirm")
async def confirm(
    body: Confirm,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    purpose, p = await svc.consume_step_up(conn, customer, body.challenge_id, body.code)
    if purpose == "transfer":
        r = await svc.transfer(
            conn,
            actor=customer.customer_id,
            from_account=UUID(p["from"]),
            to_account=UUID(p["to"]),
            amount=Decimal(p["amount"]),
            memo=p["memo"],
            idempotency_key=p["idem"],
        )
        return {"status": "posted", "journal_id": str(r.journal_id)}
    if purpose == "withdrawal":
        from app.services import rails

        return await rails.execute_withdrawal(conn, customer.customer_id, p)
    if purpose == "invoice":
        from app.services import business

        return await business.pay_invoice(conn, customer, p["token"], UUID(p["from"]), "")
    if purpose == "minecraft_unlink":
        from app.services import dc_treasury

        await dc_treasury.unlink(conn, customer)
        return {"ok": True}
    raise HTTPException(400, "unknown challenge purpose")


# --- payees ---------------------------------------------------------------------------------


class PayeeIn(BaseModel):
    to: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=40)


@router.get("/payees")
async def payees(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT p.payee_id, p.label, p.account_id, a.number FROM payees p "
                "JOIN accounts a USING (account_id) WHERE p.owner_id = :c ORDER BY p.label"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {"payee_id": str(r[0]), "label": r[1], "account_id": str(r[2]), "number": r[3]}
        for r in rows
    ]


@router.post("/payees")
async def add_payee(
    body: PayeeIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    aid = await svc.resolve_destination(conn, body.to)
    await conn.execute(
        text(
            "INSERT INTO payees (owner_id, account_id, label) VALUES (:c, :a, :l) "
            "ON CONFLICT (owner_id, account_id) DO UPDATE SET label = EXCLUDED.label"
        ),
        {"c": customer.customer_id, "a": aid, "l": body.label},
    )
    return {"ok": True}


@router.delete("/payees/{payee_id}")
async def del_payee(
    payee_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await conn.execute(
        text("DELETE FROM payees WHERE payee_id = :p AND owner_id = :c"),
        {"p": payee_id, "c": customer.customer_id},
    )
    return {"ok": True}


# --- scheduled / recurring ------------------------------------------------------------------


class ScheduleIn(BaseModel):
    from_account: UUID
    to: str = Field(min_length=1, max_length=64)
    amount: Decimal = Amount
    memo: str | None = Field(default=None, max_length=80)
    frequency: str = Field(pattern="^(once|daily|weekly|monthly)$")
    first_run: str = Field(description="ISO timestamp (UTC)")


@router.post("/schedules")
async def create_schedule(
    body: ScheduleIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    from datetime import datetime

    await svc.require(conn, customer.customer_id, body.from_account, "pay")
    to = await svc.resolve_destination(conn, body.to)
    if svc.needs_step_up(body.amount):
        svc.require_discord(customer, f"schedule {settings.step_up_threshold} or more")
    try:
        first = datetime.fromisoformat(body.first_run.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(400, "bad first_run") from e
    if first.tzinfo is None:
        raise HTTPException(400, "first_run needs a timezone, e.g. 2026-11-01T09:00:00Z")
    sid = (
        await conn.execute(
            text(
                "INSERT INTO scheduled_transfers (created_by, from_account, to_account, amount, "
                "memo, frequency, next_run_ts) VALUES (:c, :f, :t, :a, :m, :q, :n) RETURNING schedule_id"
            ),
            {
                "c": customer.customer_id,
                "f": body.from_account,
                "t": to,
                "a": body.amount,
                "m": body.memo,
                "q": body.frequency,
                "n": first,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="schedule.created",
        target=str(sid),
    )
    return {"schedule_id": str(sid)}


@router.get("/schedules")
async def schedules(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT schedule_id, from_account, to_account, amount, memo, frequency, "
                "next_run_ts, status, last_error FROM scheduled_transfers "
                "WHERE created_by = :c ORDER BY next_run_ts"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {
            "schedule_id": str(r[0]),
            "from_account": str(r[1]),
            "to_account": str(r[2]),
            "amount": str(r[3]),
            "memo": r[4],
            "frequency": r[5],
            "next_run": r[6].isoformat(),
            "status": r[7],
            "last_error": r[8],
        }
        for r in rows
    ]


@router.delete("/schedules/{schedule_id}")
async def cancel_schedule(
    schedule_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await conn.execute(
        text(
            "UPDATE scheduled_transfers SET status='cancelled' "
            "WHERE schedule_id = :s AND created_by = :c"
        ),
        {"s": schedule_id, "c": customer.customer_id},
    )
    return {"ok": True}


# --- statements -----------------------------------------------------------------------------


@router.get("/accounts/{account_id}/statements")
async def statements(
    account_id: UUID,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> list[dict]:
    await svc.require(conn, customer.customer_id, account_id, "view")
    rows = (
        await conn.execute(
            text(
                "SELECT period_start, period_end, opening, closing, token FROM statements "
                "WHERE account_id = :a ORDER BY period_start DESC"
            ),
            {"a": account_id},
        )
    ).all()
    return [
        {
            "period_start": str(r[0]),
            "period_end": str(r[1]),
            "opening": str(r[2]),
            "closing": str(r[3]),
            "link": f"/statements/{r[4]}",
        }
        for r in rows
    ]


class StatementReq(BaseModel):
    year: int = Field(ge=2020, le=2100)
    month: int = Field(ge=1, le=12)


@router.post("/accounts/{account_id}/statements")
async def make_statement(
    account_id: UUID,
    body: StatementReq,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    from datetime import date

    from app.services import jobs

    await svc.require(conn, customer.customer_id, account_id, "view")
    start = date(body.year, body.month, 1)
    end = date(body.year + (body.month == 12), body.month % 12 + 1, 1)
    if end > svc.utcnow().date():
        raise HTTPException(400, "that month has not ended yet")
    return {"link": f"/statements/{await jobs.generate_statement(conn, account_id, start, end)}"}


@router.get("/statements/{token}")
async def statement_data(token: str, conn: AsyncConnection = Depends(get_conn)) -> dict:
    row = (
        await conn.execute(
            text(
                "SELECT s.period_start, s.period_end, s.opening, s.closing, s.lines, a.number, "
                "a.kind FROM statements s JOIN accounts a USING (account_id) WHERE s.token=:t"
            ),
            {"t": token},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "statement not found")
    return {
        "period_start": str(row[0]),
        "period_end": str(row[1]),
        "opening": str(row[2]),
        "closing": str(row[3]),
        "lines": row[4],
        "account": f"…{row[5][-4:]}",
        "kind": row[6],
    }
