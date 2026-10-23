"""Customer withdrawals and the signed partner API used by the Exchange adapter."""

import json
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import ratelimit
from app.auth import Customer, current_customer, get_conn, require_page
from app.config import settings
from app.security import verify_signature
from app.services import accounts as accts
from app.services import dc_treasury as dc
from app.services import exchange_link, lending, notes, rails, settings_admin
from app.services.audit import audit, audit_detached
from app.services.partners import EXCHANGE_CLIENT_ID

router = APIRouter(tags=["rails"])


@router.get("/api/rails")
async def list_rails(conn: AsyncConnection = Depends(get_conn)) -> list[dict]:
    """Withdrawal methods customers can use right now."""
    return [m for m in await settings_admin.list_methods(conn) if m.pop("enabled")]


class WithdrawIn(BaseModel):
    account_id: UUID
    rail: str
    destination: str = Field(default="", max_length=120)  # ignored for linked-account rails
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)


@router.post("/api/withdrawals")
async def withdraw(
    body: WithdrawIn,
    customer: Customer = Depends(require_page("withdraw")),
    conn: AsyncConnection = Depends(get_conn),
):
    await accts.require(conn, customer.customer_id, body.account_id, "pay")
    rail = rails.get_rail(body.rail)
    # Refuse before step-up so nobody is DM'd a code for a withdrawal that cannot happen.
    method = await settings_admin.get_method(conn, body.rail)
    settings_admin.check_method(method, body.amount)
    fee = settings_admin.fee(body.amount, method["fee_flat"], method["fee_pct"])
    await rails.require_funds(conn, body.account_id, body.amount + fee)
    from app.services import business

    destination = body.destination
    firm = None
    if getattr(rail, "uses_linked_minecraft", False):
        # Payouts go only to the customer's own verified Minecraft account, or for a business
        # account to the company's in-game firm, never to a destination the client names.
        firm = await business.payout_firm(conn, body.account_id)
        if firm:
            destination = firm
        else:
            link = await dc.linked_uuid(conn, customer.customer_id)
            if link is None:
                raise HTTPException(409, "link your Minecraft account first (Security tab)")
            destination = link[0]
    payload = {
        "account_id": str(body.account_id),
        "rail": body.rail,
        "destination": destination,
        "amount": str(body.amount),
        "withdrawal_id": str(uuid4()),
    }
    # Org money above the org's threshold waits for a second member, as a transfer would.
    payload["idem"] = payload["withdrawal_id"]
    held = await business.maybe_queue_for_approval(
        conn,
        customer=customer,
        from_account=body.account_id,
        amount=body.amount,
        kind="withdrawal",
        payload=payload,
    )
    if held:
        return JSONResponse({"status": "pending_approval", "action_id": str(held)}, status_code=202)
    if accts.needs_step_up(body.amount):
        to = (
            f"the in-game firm {firm[len(rails.FIRM_PREFIX) :]}"
            if firm
            else "your linked Minecraft account"
            if getattr(rail, "uses_linked_minecraft", False)
            else destination
        )
        cid = await accts.start_step_up(
            conn,
            customer,
            "withdrawal",
            payload,
            f"a withdrawal of {body.amount} {settings.currency} via {body.rail} to {to}",
        )
        return JSONResponse(
            {"status": "step_up_required", "challenge_id": str(cid)}, status_code=202
        )
    return await rails.execute_withdrawal(conn, customer.customer_id, payload)


@router.get("/api/withdrawals")
async def my_withdrawals(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                "SELECT withdrawal_id, rail, destination, amount, status, created_ts, fee "
                "FROM withdrawals WHERE customer_id=:c ORDER BY created_ts DESC LIMIT 50"
            ),
            {"c": customer.customer_id},
        )
    ).all()
    return [
        {
            "withdrawal_id": str(r[0]),
            "rail": r[1],
            "destination": r[2],
            "amount": str(r[3]),
            "status": r[4],
            "created": r[5].isoformat(),
            "fee": str(r[6]),
        }
        for r in rows
    ]


# --- partner API ---------------------------------------------------------------------------


async def _auth_failed(request: Request, cid: str, reason: str) -> None:
    from app.auth import client_ip

    # Detached (the 401 rolls the request back) and throttled per address and reason.
    await audit_detached(
        actor_kind="rail_client",
        actor_id=None,
        action="sec.rail_auth_failed",
        target=cid[:64] or None,
        detail={"reason": reason, "path": request.url.path},
        request=request,
        throttle=f"railauth:{client_ip(request)}:{reason}",
    )


async def partner(request: Request, conn: AsyncConnection = Depends(get_conn)):
    """HMAC auth: X-Rail-Client, X-Rail-Timestamp, X-Rail-Signature over `timestamp.body`
    (GET requests sign the raw query string). A signature is accepted once: a captured request
    cannot be replayed inside the timestamp window."""
    from app.auth import client_ip

    # Failed attempts are throttled per source address before any secret is compared.
    ratelimit.hit(f"railauth:{client_ip(request)}", limit=60)
    cid = request.headers.get("x-rail-client", "")
    row = (
        await conn.execute(
            text("SELECT secret, account_id, enabled FROM rail_clients WHERE client_id=:c"),
            {"c": cid},
        )
    ).first()
    body = await request.body() if request.method != "GET" else request.url.query.encode()
    signature = request.headers.get("x-rail-signature", "")
    ok = (
        row is not None
        and row[2]
        and verify_signature(row[0], body, request.headers.get("x-rail-timestamp", ""), signature)
    )
    if not ok:
        await _auth_failed(request, cid, "bad_signature")
        raise HTTPException(401, "bad signature")
    fresh = (
        await conn.execute(
            text(
                "INSERT INTO rail_request_log (client_id, signature) VALUES (:c, :s) "
                "ON CONFLICT DO NOTHING RETURNING 1"
            ),
            {"c": cid, "s": signature},
        )
    ).first()
    if not fresh:
        await _auth_failed(request, cid, "replayed")
        raise HTTPException(401, "replayed request")
    await conn.execute(
        text("DELETE FROM rail_request_log WHERE seen_ts < now() - interval '15 minutes'")
    )
    ratelimit.hit(f"rail:{cid}", limit=300)
    return {"client_id": cid, "account_id": row[1]}


@router.get("/rail/v1/balance")
async def rail_balance(
    p: dict = Depends(partner), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    b = (
        await conn.execute(
            text("SELECT balance FROM account_balances WHERE account_id=:a"), {"a": p["account_id"]}
        )
    ).scalar() or Decimal(0)
    return {"balance": str(b), "currency": "BCR"}


@router.get("/rail/v1/transactions")
async def rail_transactions(
    after: int = 0,
    limit: int = 100,
    p: dict = Depends(partner),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    rows = (
        await conn.execute(
            text(
                "SELECT p.posting_id, p.amount, j.memo, j.kind, j.created_ts, j.journal_id, "
                "(SELECT string_agg(COALESCE(CASE WHEN c.visible THEN c.handle END, "
                "  CASE WHEN c.customer_id IS NULL THEN a2.number ELSE 'private' END, a2.kind), ',') FROM postings p2 "
                " JOIN accounts a2 ON a2.account_id = p2.account_id "
                " LEFT JOIN customers c ON a2.owner_kind='customer' AND a2.owner_id = CAST(c.customer_id AS text) "
                " WHERE p2.journal_id = j.journal_id AND p2.account_id <> p.account_id), "
                # link_ref: money in from the account of an active Exchange link (never read
                # from the memo). Only plain transfers: a reversal or payout never carries one.
                "lk.link_ref "
                "FROM postings p JOIN journals j USING (journal_id) "
                "LEFT JOIN LATERAL (SELECT l.link_ref FROM postings p3 JOIN exchange_links l "
                "  ON l.account_id = p3.account_id AND l.status = 'active' "
                "  WHERE p3.journal_id = j.journal_id AND p3.account_id <> p.account_id "
                "  AND p3.amount < 0 AND p.amount > 0 AND j.kind = 'transfer' LIMIT 1) lk ON TRUE "
                "WHERE p.account_id=:a AND p.posting_id > :after ORDER BY p.posting_id LIMIT :l"
            ),
            {"a": p["account_id"], "after": after, "l": min(limit, 500)},
        )
    ).all()
    items = [
        {
            "id": r[0],
            "amount": str(r[1]),
            "memo": r[2],
            "kind": r[3],
            "ts": r[4].isoformat(),
            "journal_id": str(r[5]),
            "counterparty": r[6],
            "link_ref": r[7],
        }
        for r in rows
    ]
    return {"items": items, "next": items[-1]["id"] if items else after}


class PayoutIn(BaseModel):
    destination: str = Field(min_length=1, max_length=64)
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    idempotency_key: str = Field(min_length=8, max_length=80)
    note: str | None = Field(default=None, max_length=80)


@router.post("/rail/v1/payouts")
async def rail_payout(
    body: PayoutIn,
    request: Request,
    p: dict = Depends(partner),
    conn: AsyncConnection = Depends(get_conn),
):
    from app.security import sha256_hex

    request_hash = sha256_hex(f"{body.destination}|{accts.money(body.amount)}|{body.note or ''}")
    prior = (
        await conn.execute(
            text(
                "SELECT response, request_hash FROM partner_payouts "
                "WHERE client_id=:c AND idem_key=:k"
            ),
            {"c": p["client_id"], "k": body.idempotency_key},
        )
    ).first()
    if prior:
        if prior[1] is not None and prior[1] != request_hash:
            raise HTTPException(422, "idempotency key was already used for a different payout")
        return {**prior[0], "replayed": True}
    dest = await accts.resolve_destination(conn, body.destination)
    r = await accts.transfer(
        conn,
        actor=UUID(int=0),
        from_account=p["account_id"],
        to_account=dest,
        amount=body.amount,
        memo=body.note or f"payout from {p['client_id']}",
        idempotency_key=f"rail:{p['client_id']}:{body.idempotency_key}",
        kind="payment",
        check_access=False,
    )
    resp = {"status": "posted", "journal_id": str(r.journal_id)}
    if p["client_id"] == EXCHANGE_CLIENT_ID:
        # A pull this customer asked for from BANK. (exchange_link.execute_pull) has arrived.
        await exchange_link.settle_pull(
            conn,
            dest=dest,
            amount=accts.money(body.amount),
            idem_key=body.idempotency_key,
            note=body.note,
        )
    await conn.execute(
        text(
            "INSERT INTO partner_payouts (client_id, idem_key, response, request_hash) "
            "VALUES (:c,:k,CAST(:r AS jsonb),:h) ON CONFLICT DO NOTHING"
        ),
        {"c": p["client_id"], "k": body.idempotency_key, "r": json.dumps(resp), "h": request_hash},
    )
    await audit(
        conn,
        actor_kind="rail_client",
        actor_id=p["client_id"],
        action="partner.payout",
        target=str(dest),
        detail={
            "amount": str(accts.money(body.amount)),
            "destination": body.destination,
            "journal_id": str(r.journal_id),
            "idempotency_key": body.idempotency_key,
        },
        request=request,
    )
    return resp


# --- Exchange links and secured-loan remittances (Exchange only) ---------------------------


def _exchange_only(p: dict) -> None:
    if p["client_id"] != EXCHANGE_CLIENT_ID:
        raise HTTPException(403, "for the Exchange only")


class ResolveIn(BaseModel):
    discord_id: str = Field(pattern=r"^\d{5,25}$")


@router.post("/rail/v1/exchange-links/resolve")
async def rail_link_resolve(
    body: ResolveIn, p: dict = Depends(partner), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    """The customer's personal checking and savings numbers, for the Exchange's link form."""
    _exchange_only(p)
    return await exchange_link.resolve_partner(conn, body.discord_id)


class PartnerLinkIn(BaseModel):
    link_id: UUID
    link_ref: str = Field(pattern=r"^[A-Za-z0-9_-]{6,40}$")
    discord_id: str = Field(pattern=r"^\d{5,25}$")
    exchange_account_id: str | None = Field(default=None, max_length=64)
    account_number: str = Field(pattern=r"^\d{6,20}$")


@router.post("/rail/v1/exchange-links")
async def rail_link_create(
    body: PartnerLinkIn, p: dict = Depends(partner), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    """A link the customer started and confirmed (2FA bank_link) on the Exchange. Checked here:
    the account is a personal one whose owner signed in with this Discord id."""
    _exchange_only(p)
    return await exchange_link.accept_partner_link(conn, body.model_dump(mode="json"))


@router.post("/rail/v1/exchange-links/{link_id}/revoke")
async def rail_link_revoke(
    link_id: UUID, p: dict = Depends(partner), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    """409 while a collateral consent on the link is bound to an open loan."""
    _exchange_only(p)
    return await exchange_link.partner_revoke(conn, link_id)


class LoanRepaymentIn(BaseModel):
    loan_id: UUID
    consent_id: UUID
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    payment_seq: int = Field(ge=0)
    liquidation_event_id: str | None = Field(default=None, max_length=80)
    idempotency_key: str = Field(min_length=8, max_length=80)


@router.post("/rail/v1/loan-repayments")
async def rail_loan_repayment(
    body: LoanRepaymentIn,
    request: Request,
    p: dict = Depends(partner),
    conn: AsyncConnection = Depends(get_conn),
):
    """Liquidation proceeds for a TSE-secured loan, from the Exchange's settlement account.
    /rail/v1/payouts cannot do this (loan accounts are not destinations). Idempotent on
    idempotency_key like payouts; the same key with a different body is a 422."""
    from app.security import sha256_hex

    _exchange_only(p)
    request_hash = sha256_hex(
        f"loan|{body.loan_id}|{body.consent_id}|{accts.money(body.amount)}|{body.payment_seq}|"
        f"{body.liquidation_event_id or ''}"
    )
    prior = (
        await conn.execute(
            text(
                "SELECT response, request_hash FROM partner_payouts "
                "WHERE client_id=:c AND idem_key=:k"
            ),
            {"c": p["client_id"], "k": body.idempotency_key},
        )
    ).first()
    if prior:
        if prior[1] is not None and prior[1] != request_hash:
            raise HTTPException(422, "idempotency key was already used for a different payment")
        return {**prior[0], "replayed": True}
    resp = await lending.apply_external_repayment(
        conn,
        client_id=p["client_id"],
        settlement_account=p["account_id"],
        body=body.model_dump(mode="json"),
    )
    await conn.execute(
        text(
            "INSERT INTO partner_payouts (client_id, idem_key, response, request_hash) "
            "VALUES (:c,:k,CAST(:r AS jsonb),:h) ON CONFLICT DO NOTHING"
        ),
        {"c": p["client_id"], "k": body.idempotency_key, "r": json.dumps(resp), "h": request_hash},
    )
    return resp


# --- Minecraft account link (DC Treasury) --------------------------------------------------


@router.get("/api/minecraft/link")
async def link_status(
    customer: Customer = Depends(current_customer), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    link = await dc.linked_uuid(conn, customer.customer_id)
    if link:
        name = (
            await conn.execute(
                text("SELECT mc_username FROM minecraft_links WHERE customer_id=:c"),
                {"c": customer.customer_id},
            )
        ).scalar()
        return {
            "linked": True,
            "username": name,
            "uuid": link[0],
            **dc.deposit_info(),
            "notes": bool(settings.note_key),
        }
    pending = (
        await conn.execute(
            text(
                "SELECT amount, expires_ts, mc_username FROM minecraft_link_challenges "
                "WHERE customer_id=:c AND status='pending' AND expires_ts > now()"
            ),
            {"c": customer.customer_id},
        )
    ).first()
    return {
        "linked": False,
        "enabled": "dc_treasury" in rails.enabled_rails(),
        "pending": dc._challenge(pending[0], pending[1], pending[2]) if pending else None,
        **dc.deposit_info(),
    }


class LinkIn(BaseModel):
    username: str = Field(min_length=3, max_length=16, description="your Minecraft username")


@router.post("/api/minecraft/link")
async def link_start(
    body: LinkIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    if "dc_treasury" not in rails.enabled_rails():
        raise HTTPException(409, "DC Treasury is not connected yet")
    return await dc.start_link(conn, customer, body.username)


class NoteIn(BaseModel):
    memos: list[str] = Field(min_length=1, max_length=15)


@router.post("/api/notes/decode")
async def decode_note(
    body: NoteIn,
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    """A player pastes the memo(s) of a bank payout they got in-game and sees what it recorded."""
    ratelimit.hit(f"notes:{customer.customer_id}", limit=30)
    return await notes.decode_for(conn, customer.customer_id, body.memos)


@router.post("/api/minecraft/unlink")
async def link_remove(
    customer: Customer = Depends(current_customer),
    conn: AsyncConnection = Depends(get_conn),
):
    """Always confirmed with a code DM'd on Discord; the unlink runs at /api/step-up/confirm."""
    if not (
        await conn.execute(
            text("SELECT 1 FROM minecraft_links WHERE customer_id=:c"), {"c": customer.customer_id}
        )
    ).first():
        raise HTTPException(409, "no Minecraft account linked")
    cid = await accts.start_step_up(
        conn, customer, "minecraft_unlink", {}, "unlinking your Minecraft account from the bank"
    )
    return JSONResponse({"status": "step_up_required", "challenge_id": cid}, status_code=202)
