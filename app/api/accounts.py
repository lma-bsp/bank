import json
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, current_customer, get_conn
from app.config import settings
from app.security import sha256_hex
from app.services import accounts as svc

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
            text(
                "SELECT count(*) FROM accounts WHERE owner_kind='customer' AND owner_id=:o "
                "AND status <> 'closed'"
            ),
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


class CloseIn(BaseModel):
    sweep_to: str | None = Field(
        default=None, max_length=64, description="account id, number, or @handle"
    )


@router.post("/accounts/{account_id}/close")
async def close_account(
    account_id: UUID,
    body: CloseIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
):
    """Close an account. A remaining balance goes to `sweep_to` first. Nothing is deleted."""
    from fastapi.responses import JSONResponse

    row = await svc.close_check(conn, customer.customer_id, account_id)
    to = await svc.resolve_destination(conn, body.sweep_to) if body.sweep_to else None
    own = to is not None and await svc.access(conn, customer.customer_id, to)
    if to is not None and row["balance"] > 0 and svc.needs_step_up(row["balance"]) and not own:
        cid = await svc.start_step_up(
            conn,
            customer,
            "account_close",
            {"account": str(account_id), "to": str(to)},
            f"closing an account and sending its {row['balance']:.2f} {settings.currency} "
            f"balance to {body.sweep_to}",
        )
        return JSONResponse(
            {"status": "step_up_required", "challenge_id": str(cid)}, status_code=202
        )
    return await svc.close_account(conn, customer.customer_id, account_id, to)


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
    # A client retry with the same key but a different body is a bug on their side, not a
    # second payment and not a silent replay of the first.
    request_hash = sha256_hex(
        f"{body.from_account}|{to}|{svc.money(body.amount)}|{body.memo or ''}"
    )
    prior = (
        await conn.execute(
            text(
                "SELECT request_hash, response FROM idempotent_requests "
                "WHERE scope='transfer' AND idem_key=:k"
            ),
            {"k": idem},
        )
    ).first()
    if prior:
        if prior[0] != request_hash:
            raise HTTPException(422, "idempotency key was already used for a different request")
        return {**prior[1], "replayed": True}

    # Org money above the org's threshold waits for a second member.
    held = await business.maybe_queue_for_approval(
        conn,
        customer=customer,
        from_account=body.from_account,
        amount=body.amount,
        kind="transfer",
        payload={
            "from": str(body.from_account),
            "to": str(to),
            "amount": str(body.amount),
            "memo": body.memo,
            "idem": idem,
        },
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
    resp = {"status": "posted", "journal_id": str(r.journal_id), "fee": str(r.fee)}
    await conn.execute(
        text(
            "INSERT INTO idempotent_requests (scope, idem_key, request_hash, response) "
            "VALUES ('transfer', :k, :h, CAST(:r AS jsonb)) ON CONFLICT DO NOTHING"
        ),
        {"k": idem, "h": request_hash, "r": json.dumps(resp)},
    )
    return {**resp, "replayed": not r.created}


class OwnTransferIn(BaseModel):
    from_account: UUID
    to_account: UUID
    amount: Decimal = Amount
    memo: str | None = Field(default=None, max_length=80)


@router.post("/transfers/own")
async def own_transfer(
    body: OwnTransferIn,
    idempotency_key: str | None = Header(default=None, max_length=80),
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    """Move money between two of the customer's personal accounts (not org accounts). Off
    unless an admin turns it on; admins can always use it, as with switched-off pages."""
    from app.services import settings_admin

    if customer.role != "admin" and not (await settings_admin.own_transfers(conn))["enabled"]:
        raise HTTPException(403, "this feature is currently disabled")
    owned = (
        await conn.execute(
            text(
                "SELECT count(*) FROM accounts WHERE account_id = ANY(:ids) "
                "AND owner_kind='customer' AND owner_id = :o"
            ),
            {"ids": [body.from_account, body.to_account], "o": str(customer.customer_id)},
        )
    ).scalar_one()
    if owned != len({body.from_account, body.to_account}):
        raise HTTPException(404, "account not found")
    r = await svc.transfer(
        conn,
        actor=customer.customer_id,
        from_account=body.from_account,
        to_account=body.to_account,
        amount=body.amount,
        memo=body.memo,
        idempotency_key=svc.new_idem(customer.customer_id, idempotency_key),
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
    request: Request,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    purpose, p = await svc.consume_step_up(
        conn, customer, body.challenge_id, body.code, request=request
    )
    if purpose == "transfer":
        if p.get("exchange_move"):
            from app.services import exchange_link

            await exchange_link.check_send(conn, customer, p)
        r = await svc.transfer(
            conn,
            actor=customer.customer_id,
            from_account=UUID(p["from"]),
            to_account=UUID(p["to"]),
            amount=Decimal(p["amount"]),
            memo=p["memo"],
            idempotency_key=p["idem"],
        )
        resp = {"status": "posted", "journal_id": str(r.journal_id), "fee": str(r.fee)}
        if p.get("exchange_move"):  # a send to the Exchange (exchange_link.send_to_exchange)
            from app.services import exchange_link

            await exchange_link.record_send(conn, customer.customer_id, p, r)
        await conn.execute(
            text(
                "INSERT INTO idempotent_requests (scope, idem_key, request_hash, response) "
                "VALUES ('transfer', :k, :h, CAST(:r AS jsonb)) ON CONFLICT DO NOTHING"
            ),
            {
                "k": p["idem"],
                "h": sha256_hex(
                    f"{p['from']}|{p['to']}|{svc.money(p['amount'])}|{p['memo'] or ''}"
                ),
                "r": json.dumps(resp),
            },
        )
        return resp
    if purpose == "withdrawal":
        from app.services import rails, settings_admin

        if customer.role != "admin" and "withdraw" in await settings_admin.disabled_pages(conn):
            raise HTTPException(403, "this feature is currently disabled")
        return await rails.execute_withdrawal(conn, customer.customer_id, p)
    if purpose == "account_close":
        return await svc.close_account(
            conn, customer.customer_id, UUID(p["account"]), UUID(p["to"])
        )
    if purpose == "invoice":
        from app.services import business

        return await business.pay_invoice(conn, customer, p["token"], UUID(p["from"]), "")
    if purpose == "minecraft_unlink":
        from app.services import dc_treasury

        await dc_treasury.unlink(conn, customer)
        return {"ok": True}
    if purpose == "schedule":
        await svc.require(conn, customer.customer_id, UUID(p["from"]), "pay")
        return await svc.insert_schedule(conn, customer.customer_id, p)
    if purpose == "checkout":
        from app.services import cards

        return await cards.pay_checkout_with_account(conn, customer, p["token"], UUID(p["from"]))
    if purpose in ("exchange_link", "exchange_pull", "exchange_consent"):
        from app.services import exchange_link, settings_admin

        if customer.role != "admin" and "exchange" in await settings_admin.disabled_pages(conn):
            raise HTTPException(403, "this feature is currently disabled")
        if purpose == "exchange_pull":
            return await exchange_link.execute_pull(conn, customer, p)
        if purpose == "exchange_consent":
            return await exchange_link.complete_consent(conn, customer, p)
        if p.get("action") == "unlink":
            return await exchange_link.unlink(conn, customer, p)
        return await exchange_link.complete_link(conn, customer, p)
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

    from fastapi.responses import JSONResponse

    await svc.require(conn, customer.customer_id, body.from_account, "pay")
    to = await svc.resolve_destination(conn, body.to)
    try:
        first = datetime.fromisoformat(body.first_run.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(400, "bad first_run") from e
    if first.tzinfo is None:
        raise HTTPException(400, "first_run needs a timezone, e.g. 2026-11-01T09:00:00Z")
    payload = {
        "from": str(body.from_account),
        "to": str(to),
        "amount": str(body.amount),
        "memo": body.memo,
        "frequency": body.frequency,
        "first_run": first.isoformat(),
    }
    from app.services import business

    payload["idem"] = f"schedule:{customer.customer_id}:{sha256_hex(json.dumps(payload))}"
    held = await business.maybe_queue_for_approval(
        conn,
        customer=customer,
        from_account=body.from_account,
        amount=body.amount,
        kind="schedule",
        payload=payload,
    )
    if held:
        return JSONResponse({"status": "pending_approval", "action_id": str(held)}, status_code=202)
    # The worker posts a schedule's transfers without anyone present, so the code that a
    # direct payment of this size would need is asked for now, when the schedule is made.
    own = await svc.access(conn, customer.customer_id, to)
    if svc.needs_step_up(body.amount) and not own:
        cid = await svc.start_step_up(
            conn,
            customer,
            "schedule",
            payload,
            f"a {body.frequency} scheduled payment of {body.amount} {settings.currency} to {body.to}",
        )
        return JSONResponse(
            {"status": "step_up_required", "challenge_id": str(cid)}, status_code=202
        )
    return await svc.insert_schedule(conn, customer.customer_id, payload)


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
async def statement_data(
    token: str,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    """A statement opens only for someone signed in who can view its account: the link is a
    bookmark, not a bearer token that never expires."""
    row = (
        await conn.execute(
            text(
                "SELECT s.period_start, s.period_end, s.opening, s.closing, s.lines, a.number, "
                "a.kind, a.account_id FROM statements s JOIN accounts a USING (account_id) "
                "WHERE s.token=:t"
            ),
            {"t": token},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "statement not found")
    if customer.role != "admin":
        await svc.require(conn, customer.customer_id, row[7], "view")
    return {
        "period_start": str(row[0]),
        "period_end": str(row[1]),
        "opening": str(row[2]),
        "closing": str(row[3]),
        "lines": row[4],
        "account": f"…{row[5][-4:]}",
        "kind": row[6],
    }
