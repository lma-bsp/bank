"""Virtual debit cards and merchant-side payment operations."""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import db
from app.config import settings
from app.security import sha256_hex
from app.services import accounts as accts
from app.services import business as biz
from app.services import webhooks
from app.services.ledger import InsufficientFunds, place_hold, release_hold

AUTH_TTL = timedelta(days=7)
MAX_CVV_FAILURES = 5


def luhn_check_digit(partial: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(partial)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def _key() -> bytes:
    """BANK_CARD_KEY. Without it no card can be issued or charged (fail closed)."""
    import base64

    if not settings.card_key:
        raise HTTPException(503, "cards are not configured on this server")
    raw = base64.urlsafe_b64decode(settings.card_key + "=" * (-len(settings.card_key) % 4))
    if len(raw) < 32:
        raise HTTPException(503, "cards are not configured on this server")
    return raw


def pan_hash(pan: str) -> str:
    """Keyed, so a copy of the database cannot be searched for card numbers."""
    return hmac.new(_key(), b"pan:" + pan.encode(), hashlib.sha256).hexdigest()


def _cvv_hash(pan: str, cvv: str) -> str:
    """Keyed: a CVV has only a thousand values, so an unkeyed hash is no protection at all."""
    return "v2:" + hmac.new(_key(), f"cvv:{pan}:{cvv}".encode(), hashlib.sha256).hexdigest()


def _cvv_matches(stored: str, pan: str, cvv: str) -> bool:
    if stored.startswith("v2:"):
        return hmac.compare_digest(stored, _cvv_hash(pan, cvv))
    return hmac.compare_digest(stored, sha256_hex(f"{pan}:{cvv}"))  # cards from before the key


async def backfill_pan_hashes() -> int:
    """Convert cards issued before BANK_CARD_KEY existed: hash the number, clear the plaintext.
    Runs at boot; a no-op once done or while the key is unset."""
    if not settings.card_key:
        return 0
    n = 0
    async with db.engine.begin() as conn:
        rows = (
            await conn.execute(
                text("SELECT card_id, pan FROM cards WHERE pan IS NOT NULL FOR UPDATE SKIP LOCKED")
            )
        ).all()
        for card_id, pan in rows:
            await conn.execute(
                text("UPDATE cards SET pan_hash=:h, pan=NULL WHERE card_id=:c"),
                {"h": pan_hash(pan), "c": card_id},
            )
            n += 1
    return n


async def issue_card(conn, customer, account_id: UUID, label: str, per_txn, daily) -> dict:
    await accts.require(conn, customer.customer_id, account_id, "pay")
    owner_kind = (
        await conn.execute(
            text("SELECT owner_kind FROM accounts WHERE account_id=:a"), {"a": account_id}
        )
    ).scalar_one()
    if owner_kind != "customer":
        raise HTTPException(400, "cards can only be issued on personal accounts")
    n = (
        await conn.execute(
            text("SELECT count(*) FROM cards WHERE customer_id=:c AND status<>'closed'"),
            {"c": customer.customer_id},
        )
    ).scalar_one()
    if n >= 10:
        raise HTTPException(409, "card limit reached")
    for _ in range(10):
        partial = "5" + "".join(secrets.choice("0123456789") for _ in range(14))
        pan = partial + luhn_check_digit(partial)
        cvv = "".join(secrets.choice("0123456789") for _ in range(3))
        now = datetime.now(UTC)
        row = (
            await conn.execute(
                text(
                    "INSERT INTO cards (customer_id, account_id, label, pan_hash, last4, cvv_hash, "
                    "exp_month, exp_year, per_txn_limit, daily_limit) "
                    "VALUES (:c,:a,:l,:p,:l4,:h,:m,:y,:pt,:d) "
                    "ON CONFLICT (pan_hash) WHERE pan_hash IS NOT NULL DO NOTHING "
                    "RETURNING card_id"
                ),
                {
                    "c": customer.customer_id,
                    "a": account_id,
                    "l": label,
                    "p": pan_hash(pan),
                    "l4": pan[-4:],
                    "h": _cvv_hash(pan, cvv),
                    "m": now.month,
                    "y": now.year + 3,
                    "pt": per_txn,
                    "d": daily,
                },
            )
        ).first()
        if row:
            return {
                "card_id": str(row[0]),
                "number": pan,
                "cvv": cvv,
                "exp_month": now.month,
                "exp_year": now.year + 3,
                "note": "number and cvv shown once",
            }
    raise HTTPException(500, "could not issue card")


async def _record_cvv_failure(card_id: UUID) -> None:
    async with db.engine.begin() as c2:  # survives the request rollback
        await c2.execute(
            text(
                "UPDATE cards SET cvv_failures = cvv_failures + 1, "
                "status = CASE WHEN cvv_failures + 1 >= :m AND status='active' THEN 'frozen' "
                "ELSE status END WHERE card_id=:c"
            ),
            {"m": MAX_CVV_FAILURES, "c": card_id},
        )


def decline(code: str = "card_declined") -> HTTPException:
    return HTTPException(402, code)


async def authorize(
    conn: AsyncConnection,
    *,
    org_id: UUID,
    pan: str,
    cvv: str,
    exp_month: int,
    exp_year: int,
    amount: Decimal,
    idem_key: str,
    description: str | None,
    checkout_id: UUID | None = None,
) -> dict:
    amount = accts.money(amount)
    existing = (
        await conn.execute(
            text("SELECT auth_id, status, amount FROM card_auths WHERE org_id=:o AND idem_key=:k"),
            {"o": org_id, "k": idem_key},
        )
    ).first()
    if existing:
        return {
            "auth_id": str(existing[0]),
            "status": existing[1],
            "amount": str(existing[2]),
            "replayed": True,
        }
    card = (
        await conn.execute(
            text(
                "SELECT card_id, account_id, cvv_hash, exp_month, exp_year, status, per_txn_limit, "
                "daily_limit FROM cards WHERE pan_hash=:p"
            ),
            {"p": pan_hash(pan)},
        )
    ).first()
    # identical failure for unknown card / bad cvv / bad expiry so numbers cannot be probed
    if card is None:
        raise decline()
    if card[5] != "active":
        raise decline()
    if not _cvv_matches(card[2], pan, cvv):
        await _record_cvv_failure(card[0])
        raise decline()
    now = datetime.now(UTC)
    if (exp_year, exp_month) != (card[4], card[3]) or (now.year, now.month) > (card[4], card[3]):
        raise decline()
    if card[6] is not None and amount > card[6]:
        raise decline("over_limit")
    try:
        await place_hold(conn, card[1], amount)
    except InsufficientFunds as e:
        raise decline("insufficient_funds") from e
    if card[7] is not None:
        # Under the funding account's row lock (place_hold took it), so a concurrent charge on
        # this card waits and then counts this one: the daily limit holds under a race.
        used = (
            await conn.execute(
                text(
                    "SELECT COALESCE(SUM(amount),0) FROM card_auths WHERE card_id=:c "
                    "AND status IN ('authorized','captured') "
                    "AND created_ts >= date_trunc('day', now() AT TIME ZONE 'utc') AT TIME ZONE 'utc'"
                ),
                {"c": card[0]},
            )
        ).scalar_one()
        if used + amount > card[7]:
            raise decline("over_limit")
    aid = (
        await conn.execute(
            text(
                "INSERT INTO card_auths (card_id, org_id, amount, idem_key, description, checkout_id, "
                "expires_ts) VALUES (:c,:o,:a,:k,:d,:ck,:e) RETURNING auth_id"
            ),
            {
                "c": card[0],
                "o": org_id,
                "a": amount,
                "k": idem_key,
                "d": description,
                "ck": checkout_id,
                "e": now + AUTH_TTL,
            },
        )
    ).scalar_one()
    return {"auth_id": str(aid), "status": "authorized", "amount": str(amount)}


async def _lock_auth(conn, org_id: UUID, auth_id: UUID):
    row = (
        await conn.execute(
            text(
                "SELECT a.status, a.amount, a.captured, a.refunded, c.account_id, a.description, "
                "a.checkout_id FROM card_auths a JOIN cards c USING (card_id) "
                "WHERE a.auth_id=:a AND a.org_id=:o FOR UPDATE OF a"
            ),
            {"a": auth_id, "o": org_id},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "authorization not found")
    return row


async def capture(conn, *, org_id: UUID, auth_id: UUID, amount: Decimal | None) -> dict:
    st, authorized, captured, _refunded, funding, desc, _ck = await _lock_auth(
        conn, org_id, auth_id
    )
    if st == "captured":
        return {
            "auth_id": str(auth_id),
            "status": "captured",
            "captured": str(captured),
            "replayed": True,
        }
    if st != "authorized":
        raise HTTPException(409, f"authorization is {st}")
    amt = accts.money(amount) if amount is not None else authorized
    if amt <= 0 or amt > authorized:
        raise HTTPException(400, "capture amount must be within the authorization")
    merchant = await biz.operating_account(conn, org_id)
    await release_hold(conn, funding, authorized)
    r = await accts.transfer(
        conn,
        actor=UUID(int=0),
        from_account=funding,
        to_account=merchant,
        amount=amt,
        memo=desc or "card payment",
        idempotency_key=f"capture:{auth_id}",
        kind="payment",
        check_access=False,
    )
    await conn.execute(
        text("UPDATE card_auths SET status='captured', captured=:c WHERE auth_id=:a"),
        {"c": amt, "a": auth_id},
    )
    await webhooks.emit(
        conn, "org", str(org_id), "payment.captured", {"auth_id": str(auth_id), "amount": str(amt)}
    )
    return {
        "auth_id": str(auth_id),
        "status": "captured",
        "captured": str(amt),
        "journal_id": str(r.journal_id),
    }


async def void(conn, *, org_id: UUID, auth_id: UUID) -> dict:
    st, authorized, _c, _r, funding, _d, _ck = await _lock_auth(conn, org_id, auth_id)
    if st == "voided":
        return {"auth_id": str(auth_id), "status": "voided", "replayed": True}
    if st != "authorized":
        raise HTTPException(409, f"authorization is {st}")
    await release_hold(conn, funding, authorized)
    await conn.execute(
        text("UPDATE card_auths SET status='voided' WHERE auth_id=:a"), {"a": auth_id}
    )
    return {"auth_id": str(auth_id), "status": "voided"}


async def refund(conn, *, org_id: UUID, auth_id: UUID, amount: Decimal | None, idem: str) -> dict:
    await biz.require_alias(conn, org_id)
    st, _a, captured, refunded, funding, desc, _ck = await _lock_auth(conn, org_id, auth_id)
    if st not in ("captured", "refunded"):
        raise HTTPException(409, f"authorization is {st}")
    amt = accts.money(amount) if amount is not None else captured - refunded
    if amt <= 0 or amt > captured - refunded:
        raise HTTPException(400, "refund exceeds captured amount")
    merchant = await biz.operating_account(conn, org_id)
    r = await accts.transfer(
        conn,
        actor=UUID(int=0),
        from_account=merchant,
        to_account=funding,
        amount=amt,
        memo=f"refund: {desc or 'card payment'}",
        idempotency_key=f"refund:{auth_id}:{idem}",
        kind="refund",
        check_access=False,
    )
    if r.created:
        await conn.execute(
            text(
                "UPDATE card_auths SET refunded = refunded + :r, "
                "status = CASE WHEN refunded + :r >= captured THEN 'refunded' ELSE status END "
                "WHERE auth_id=:a"
            ),
            {"r": amt, "a": auth_id},
        )
        await webhooks.emit(
            conn,
            "org",
            str(org_id),
            "payment.refunded",
            {"auth_id": str(auth_id), "amount": str(amt)},
        )
    return {"auth_id": str(auth_id), "refunded": str(amt), "journal_id": str(r.journal_id)}


async def expire_auths() -> int:
    async with db.engine.begin() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT a.auth_id, a.amount, c.account_id FROM card_auths a JOIN cards c USING (card_id) "
                    "WHERE a.status='authorized' AND a.expires_ts < now() FOR UPDATE OF a SKIP LOCKED"
                )
            )
        ).all()
        for r in rows:
            await release_hold(conn, r[2], r[1])
            await conn.execute(
                text("UPDATE card_auths SET status='expired' WHERE auth_id=:a"), {"a": r[0]}
            )
        return len(rows)


# --- checkouts -----------------------------------------------------------------------------


async def create_checkout(
    conn, org_id: UUID, *, amount, description, reference, success_url
) -> dict:
    if success_url:
        webhooks.validate_url(success_url)
    token = secrets.token_urlsafe(24)
    if reference:
        ex = (
            await conn.execute(
                text("SELECT token, status FROM checkouts WHERE org_id=:o AND reference=:r"),
                {"o": org_id, "r": reference},
            )
        ).first()
        if ex:
            return {"token": ex[0], "status": ex[1], "pay_url": f"/pay/{ex[0]}", "replayed": True}
    await conn.execute(
        text(
            "INSERT INTO checkouts (org_id, amount, description, reference, success_url, token, "
            "expires_ts) VALUES (:o,:a,:d,:r,:s,:t, now() + interval '1 hour')"
        ),
        {"o": org_id, "a": amount, "d": description, "r": reference, "s": success_url, "t": token},
    )
    return {"token": token, "status": "open", "pay_url": f"/pay/{token}"}


async def _lock_open_checkout(conn, token: str):
    row = (
        await conn.execute(
            text(
                "SELECT checkout_id, org_id, amount, description, status, expires_ts, success_url, "
                "reference FROM checkouts WHERE token=:t FOR UPDATE"
            ),
            {"t": token},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "checkout not found")
    if row[4] != "open":
        raise HTTPException(409, f"checkout is {row[4]}")
    if row[5] < datetime.now(UTC):
        raise HTTPException(409, "checkout expired")
    return row


async def _finish_checkout(conn, ck, journal_id, payer: str) -> dict:
    await conn.execute(
        text("UPDATE checkouts SET status='paid', paid_journal=:j WHERE checkout_id=:c"),
        {"j": journal_id, "c": ck[0]},
    )
    await webhooks.emit(
        conn,
        "org",
        str(ck[1]),
        "checkout.paid",
        {"checkout_id": str(ck[0]), "reference": ck[7], "amount": str(ck[2]), "payer": payer},
    )
    return {"status": "paid", "redirect": ck[6]}


async def pay_checkout_with_account(conn, customer, token: str, from_account: UUID) -> dict:
    ck = await _lock_open_checkout(conn, token)
    await accts.require(conn, customer.customer_id, from_account, "pay")
    r = await accts.transfer(
        conn,
        actor=customer.customer_id,
        from_account=from_account,
        to_account=await biz.operating_account(conn, ck[1]),
        amount=ck[2],
        memo=ck[3] or "checkout",
        idempotency_key=f"checkout:{ck[0]}",
        kind="payment",
    )
    return await _finish_checkout(conn, ck, r.journal_id, customer.handle)


async def pay_checkout_with_card(conn, token: str, *, pan, cvv, exp_month, exp_year) -> dict:
    ck = await _lock_open_checkout(conn, token)
    auth = await authorize(
        conn,
        org_id=ck[1],
        pan=pan,
        cvv=cvv,
        exp_month=exp_month,
        exp_year=exp_year,
        amount=ck[2],
        idem_key=f"checkout:{ck[0]}",
        description=ck[3],
        checkout_id=ck[0],
    )
    cap = await capture(conn, org_id=ck[1], auth_id=UUID(auth["auth_id"]), amount=None)
    return await _finish_checkout(conn, ck, UUID(cap["journal_id"]), f"card:{pan[-4:]}")
