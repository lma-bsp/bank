"""The BANK. <-> Exchange (TSE) link: moving money both ways, and the collateral consents behind
TSE-secured loans (the loans themselves are in lending.py).

Link: either side starts it with the signed-in session's Discord id. Started here, the Exchange
resolves the Discord id to its account, the customer picks a personal BANK. account and confirms
with a code (purpose exchange_link), then the Exchange is told (POST /links) and checks the
Discord id itself. Started on the Exchange, it asks /rail/v1/exchange-links/resolve for the
customer's accounts, confirms with its own code and posts the link to /rail/v1/exchange-links
(accept_partner_link), where the Discord id and the account are checked here. Every later use
re-checks the Discord id; a mismatch suspends the link.

Send: a plain transfer from the linked account to the Exchange's settlement account with memo
TSE:{link_ref}. The Exchange credits by the link_ref /rail/v1/transactions derives from the
sending account, never by the memo. Pull: the Exchange is asked to make a normal withdrawal to
the linked account (POST /withdrawals, idempotent on pull_id). It waits for the Exchange's admin
approval and arrives as an ordinary /rail/v1/payouts call, which settles the move.

Calls to the Exchange whose outcome is unknown (network error, 5xx) go to exchange_outbox and are
retried with the same body by deliver_outbox (worker)."""

import hashlib
import json
import logging
import secrets
from datetime import timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import db
from app.config import settings
from app.services import accounts as accts
from app.services import exchange_client as xc
from app.services import settings_admin
from app.services.audit import audit

log = logging.getLogger("bank.exchange")

CONSENT_DAYS = 30
OUTBOX_MAX_BACKOFF = 3600
PULL_REFRESH_SECONDS = 300
LIVE = ("pending", "active", "suspended")
# Exchange consent status -> ours.
CONSENT_STATUS = {
    "pending_exchange": "bank_assented",
    "affirmed": "exchange_affirmed",
    "bound": "bound",
    "released": "released",
    "revoked": "revoked",
}

CONSENT_VERSION = "tse-collateral-v1"
CONSENT_TEXT = """\
Consent to disclose and to rely on my TSE holdings for a BANK. loan

1. Data access. I allow The Stock Exchange (TSE) to show BANK. my holdings of stocks, ETFs and \
bonds, their prices and haircuts, my margin state and any margin call, for as long as this \
consent lasts. BANK. uses this to decide on and to monitor a loan secured by those holdings.

2. Liquidation. While a BANK. loan under this consent is open, the Exchange counts what I owe \
BANK. as a debt of my Exchange account, up to the cap I set here. If my account breaches the \
Exchange's maintenance margin and I do not cure the margin call in time, the Exchange's margin \
engine may sell my holdings, as it does for its own margin loans. The proceeds pay the \
Exchange's margin loans first, then ALL remaining cash in my Exchange account, including cash I \
was not using, is sent to BANK. to repay this loan. Anything paid beyond what I owe is refunded \
to my BANK. repayment account.

3. No lien. Nothing is frozen. I can still trade, sell and withdraw on the Exchange, which can \
bring a margin call sooner. A late payment at BANK. alone does not trigger a sale: only the \
margin ratio does. A sale is skipped while a price is stale.

4. Duration. This consent lasts until the loan it secures is repaid or written off. I can revoke \
it at any time before the loan is paid out to me, but not after. If it is not used for a loan \
within 30 days it expires.

5. Two steps. This consent only takes effect once I also affirm it on the Exchange, on its own \
page, with a code from the Exchange.
"""
CONSENT_SHA256 = hashlib.sha256(CONSENT_TEXT.encode()).hexdigest()


def _label(number: str | None) -> str:
    return f"…{(number or '')[-4:]}"


def _cents(v) -> str:
    """An amount for the Exchange (whole cents, xc.amount), or a 400 for the customer."""
    try:
        return xc.amount(v)
    except (ValueError, ArithmeticError) as e:
        raise HTTPException(400, "amounts to or from the Exchange are in whole cents") from e


def _http(e: xc.ExchangeError) -> HTTPException:
    """Turn an Exchange failure into the customer's answer. 4xx keep their status and the
    Exchange's detail (e.g. stale_mark:SYM)."""
    if e.status_code is None and not xc.configured():
        return HTTPException(503, "the Exchange link is not configured")
    if e.definitive:
        code = e.status_code if e.status_code in (400, 403, 404, 409, 422) else 400
        return HTTPException(code, f"Exchange: {e.detail}")
    return HTTPException(502, "the Exchange did not answer; try again in a minute")


async def flags(conn: AsyncConnection, *need: str) -> dict:
    """Raise 403 unless the Exchange link (and each flag in `need`) is switched on."""
    cfg = await settings_admin.exchange_settings(conn)
    for k in ("enabled", *need):
        if not cfg[k]:
            raise HTTPException(403, "this Exchange feature is currently switched off")
    return cfg


# --- links ---------------------------------------------------------------------------------


async def live_link(conn: AsyncConnection, customer_id) -> dict | None:
    row = (
        (
            await conn.execute(
                text(
                    "SELECT l.link_id, l.link_ref, l.account_id, l.discord_id, l.status, "
                    "l.exchange_account_id, l.initiated_by, l.created_ts, l.activated_ts, "
                    "l.status_reason, a.number FROM exchange_links l JOIN accounts a USING "
                    "(account_id) WHERE l.customer_id=:c AND l.status IN ('pending','active',"
                    "'suspended')"
                ),
                {"c": customer_id},
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


async def _suspend(link_id, reason: str) -> None:
    # Own connection: the caller's request is about to fail and roll back.
    async with db.engine.begin() as c2:
        await c2.execute(
            text(
                "UPDATE exchange_links SET status='suspended', status_reason=:r "
                "WHERE link_id=:l AND status='active'"
            ),
            {"l": link_id, "r": reason},
        )
        await audit(
            c2,
            actor_kind="system",
            actor_id=None,
            action="exchange.link_suspended",
            target=str(link_id),
            detail={"reason": reason},
        )


async def require_link(conn: AsyncConnection, customer) -> dict:
    """The customer's active link, after re-checking the Discord id it was made with."""
    accts.require_discord(customer, "use the Exchange link")
    link = await live_link(conn, customer.customer_id)
    if link is None or link["status"] == "pending":
        raise HTTPException(409, "link your Exchange account first")
    if link["status"] == "suspended":
        raise HTTPException(409, "your Exchange link is suspended; unlink and link again")
    if link["discord_id"] != customer.discord_id:
        await _suspend(link["link_id"], "discord_mismatch")
        raise HTTPException(409, "your Exchange link is suspended; unlink and link again")
    return link


async def _personal_account(conn: AsyncConnection, customer_id, account_id) -> dict:
    row = (
        (
            await conn.execute(
                text(
                    "SELECT account_id, number, kind, status FROM accounts WHERE account_id=:a "
                    "AND owner_kind='customer' AND owner_id=:o"
                ),
                {"a": account_id, "o": str(customer_id)},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(404, "account not found")
    if row["kind"] not in ("checking", "savings") or row["status"] != "active":
        raise HTTPException(409, "link a personal checking or savings account")
    return dict(row)


def _exchange_account_id(resp: dict) -> str | None:
    v = resp.get("exchange_account_id") or resp.get("account_id")
    return str(v) if v else None


async def start_link(conn: AsyncConnection, customer, account_id) -> dict:
    """Resolve the session's Discord id on the Exchange, then DM a code (exchange_link)."""
    await flags(conn)
    accts.require_discord(customer, "link the Exchange")
    if await live_link(conn, customer.customer_id):
        raise HTTPException(409, "you already have an Exchange link; unlink it first")
    acct = await _personal_account(conn, customer.customer_id, account_id)
    try:
        found = await xc.request("POST", "/links/resolve", body={"discord_id": customer.discord_id})
    except xc.ExchangeError as e:
        if e.status_code == 404:
            raise HTTPException(404, "no Exchange account uses your Discord account") from e
        raise _http(e) from e
    payload = {
        "action": "link",
        "link_id": str(uuid4()),
        "link_ref": secrets.token_hex(6),
        "account_id": str(acct["account_id"]),
        "exchange_account_id": _exchange_account_id(found),
    }
    cid = await accts.start_step_up(
        conn,
        customer,
        "exchange_link",
        payload,
        f"linking your BANK. account {_label(acct['number'])} to your Exchange account"
        + (f" {found['username']}" if found.get("username") else ""),
    )
    return {"status": "step_up_required", "challenge_id": cid}


async def complete_link(conn: AsyncConnection, customer, p: dict) -> dict:
    """Runs at /api/step-up/confirm. The Exchange checks the Discord id and the account on its
    side; an unknown outcome leaves the link pending and the outbox finishes it."""
    await flags(conn)
    accts.require_discord(customer, "link the Exchange")
    if await live_link(conn, customer.customer_id):
        raise HTTPException(409, "you already have an Exchange link; unlink it first")
    acct = await _personal_account(conn, customer.customer_id, UUID(p["account_id"]))
    await conn.execute(
        text(
            "INSERT INTO exchange_links (link_id, link_ref, customer_id, account_id, discord_id, "
            "exchange_account_id, initiated_by, status) VALUES (:l, :r, :c, :a, :d, :x, 'bank', "
            "'pending')"
        ),
        {
            "l": UUID(p["link_id"]),
            "r": p["link_ref"],
            "c": customer.customer_id,
            "a": acct["account_id"],
            "d": customer.discord_id,
            "x": p.get("exchange_account_id"),
        },
    )
    body = {
        "link_id": p["link_id"],
        "link_ref": p["link_ref"],
        "discord_id": customer.discord_id,
        "exchange_account_id": p.get("exchange_account_id"),
        "account_number": acct["number"],
    }
    status = "active"
    try:
        await xc.request("POST", "/links", body=body)
    except xc.ExchangeError as e:
        if e.definitive or not xc.configured():
            raise _http(e) from e
        await enqueue(
            conn, "link", f"link:{p['link_id']}", "POST", "/links", body, ref=p["link_id"]
        )
        status = "pending"
    if status == "active":
        await _activate(conn, UUID(p["link_id"]))
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="exchange.linked",
        target=p["link_id"],
        detail={"account": str(acct["account_id"]), "status": status, "by": "bank"},
    )
    return {"status": status, "link_id": p["link_id"], "link_ref": p["link_ref"]}


async def _activate(conn, link_id) -> None:
    await conn.execute(
        text(
            "UPDATE exchange_links SET status='active', activated_ts=now() "
            "WHERE link_id=:l AND status='pending'"
        ),
        {"l": link_id},
    )


BOUND_MSG = (
    "a collateral consent on this link secures a TSE-secured loan; repay the loan first, then "
    "unlink"
)


async def _bound_consent(conn, link_id) -> bool:
    """A consent bound to a loan pins the link (on the Exchange too, which also refuses while
    one is affirmed: unlink revokes those first)."""
    return bool(
        (
            await conn.execute(
                text(
                    "SELECT 1 FROM exchange_collateral_consents WHERE link_id=:l AND status='bound'"
                ),
                {"l": link_id},
            )
        ).first()
    )


async def _open_consents(conn, link_id) -> list:
    """Consents on the link that are not bound yet: unlinking revokes them first."""
    return (
        (
            await conn.execute(
                text(
                    "SELECT consent_id FROM exchange_collateral_consents WHERE link_id=:l "
                    "AND status IN ('bank_assented','exchange_affirmed') ORDER BY assented_ts "
                    "FOR UPDATE"
                ),
                {"l": link_id},
            )
        )
        .scalars()
        .all()
    )


async def _consent_revokes_pending(conn, link_id) -> bool:
    """A consent revoke for this link still waiting in the outbox: the Exchange would refuse to
    revoke the link until it is delivered."""
    return bool(
        (
            await conn.execute(
                text(
                    "SELECT 1 FROM exchange_outbox o JOIN exchange_collateral_consents c "
                    "ON CAST(c.consent_id AS text) = o.payload->>'ref' WHERE c.link_id=:l "
                    "AND o.kind IN ('consent','consent_revoke') AND o.status='pending' LIMIT 1"
                ),
                {"l": link_id},
            )
        ).first()
    )


async def _revoke_consent_on_exchange(conn, consent_id, reason: str) -> None:
    """Tell the Exchange a consent is revoked: now, or through the outbox when the outcome is
    unknown or the consent itself is still queued there. A 409 (bound there) raises; a 404 (the
    Exchange never had it) is as good as revoked."""
    path = f"/consents/{consent_id}/revoke"
    args = ("consent_revoke", f"consent_revoke:{consent_id}", "POST", path, {"reason": reason})
    queued = (
        await conn.execute(
            text("SELECT 1 FROM exchange_outbox WHERE idem_key IN (:a, :b) AND status='pending'"),
            {"a": f"consent:{consent_id}", "b": f"consent_revoke:{consent_id}"},
        )
    ).first()
    if queued or not xc.configured():
        await enqueue(conn, *args, ref=str(consent_id))
        return
    try:
        await xc.request("POST", path, body={"reason": reason})
    except xc.ExchangeError as e:
        if e.status_code == 409:
            raise _http(e) from e
        if not e.definitive:
            await enqueue(conn, *args, ref=str(consent_id))


async def _mark_consent_revoked(conn, consent_id) -> None:
    await conn.execute(
        text(
            "UPDATE exchange_collateral_consents SET status='revoked', revoked_ts=now() "
            "WHERE consent_id=:i"
        ),
        {"i": consent_id},
    )
    # A pending application that relied on it can no longer be paid out.
    await conn.execute(
        text(
            "UPDATE loans SET status='rejected', decision_note='collateral consent revoked' "
            "WHERE consent_id=:i AND status='pending'"
        ),
        {"i": consent_id},
    )


async def _close_link(conn, link_id, reason: str) -> None:
    """Revoke the link here, with every consent on it that is not bound yet."""
    await conn.execute(
        text(
            "UPDATE exchange_links SET status='revoked', revoked_ts=now(), status_reason=:r "
            "WHERE link_id=:l AND status <> 'revoked'"
        ),
        {"l": link_id, "r": reason},
    )
    await conn.execute(
        text(
            "UPDATE exchange_collateral_consents SET status='revoked', revoked_ts=now() "
            "WHERE link_id=:l AND status IN ('bank_assented','exchange_affirmed')"
        ),
        {"l": link_id},
    )


async def start_unlink(conn: AsyncConnection, customer) -> dict:
    accts.require_discord(customer, "unlink the Exchange")
    link = await live_link(conn, customer.customer_id)
    if link is None:
        raise HTTPException(409, "no Exchange account linked")
    if await _bound_consent(conn, link["link_id"]):
        raise HTTPException(409, BOUND_MSG)
    n = len(await _open_consents(conn, link["link_id"]))
    cid = await accts.start_step_up(
        conn,
        customer,
        "exchange_link",
        {"action": "unlink", "link_id": str(link["link_id"])},
        f"unlinking your BANK. account {_label(link['number'])} from the Exchange"
        + (f" and revoking {n} unused collateral consent{'s' if n > 1 else ''}" if n else ""),
    )
    return {"status": "step_up_required", "challenge_id": cid}


async def unlink(conn: AsyncConnection, customer, p: dict) -> dict:
    """The Exchange refuses to revoke a link while a consent on it is affirmed or bound. Bound:
    refused here too. Assented or affirmed: revoked first, here and on the Exchange."""
    link = await live_link(conn, customer.customer_id)
    if link is None or str(link["link_id"]) != p["link_id"]:
        raise HTTPException(409, "no Exchange account linked")
    if await _bound_consent(conn, link["link_id"]):
        raise HTTPException(409, BOUND_MSG)
    for consent_id in await _open_consents(conn, link["link_id"]):
        await _revoke_consent_on_exchange(conn, consent_id, "unlink")
        await _mark_consent_revoked(conn, consent_id)
        await audit(
            conn,
            actor_kind="customer",
            actor_id=str(customer.customer_id),
            action="exchange.consent_revoked",
            target=str(consent_id),
            detail={"by": "unlink"},
        )
    # Expired here, but the Exchange has no expiry: make sure it has them revoked too.
    expired = (
        (
            await conn.execute(
                text(
                    "SELECT consent_id FROM exchange_collateral_consents WHERE link_id=:l "
                    "AND status='expired'"
                ),
                {"l": link["link_id"]},
            )
        )
        .scalars()
        .all()
    )
    for consent_id in expired:
        await _revoke_consent_on_exchange(conn, consent_id, "expired")
    path = f"/links/{link['link_id']}/revoke"
    args = ("link_revoke", f"revoke:{link['link_id']}", "POST", path, {"reason": "customer"})
    if await _consent_revokes_pending(conn, link["link_id"]):
        # Delivered after those consent revokes (deliver_outbox holds it back until then).
        await enqueue(conn, *args, ref=str(link["link_id"]))
    else:
        try:
            await xc.request("POST", path, body={"reason": "customer"})
        except xc.ExchangeError as e:
            if e.status_code == 409:
                raise _http(e) from e
            if not e.definitive:  # unknown outcome, or not configured: tell it later
                await enqueue(conn, *args, ref=str(link["link_id"]))
    await _close_link(conn, link["link_id"], "customer")
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="exchange.unlinked",
        target=str(link["link_id"]),
    )
    return {"status": "revoked"}


async def resolve_partner(conn: AsyncConnection, discord_id: str) -> dict:
    """/rail/v1/exchange-links/resolve: the customer's personal accounts, for the Exchange's
    link form."""
    await _partner_enabled(conn)
    cust = (
        await conn.execute(
            text("SELECT customer_id, status FROM customers WHERE discord_id=:d"), {"d": discord_id}
        )
    ).first()
    if cust is None or cust[1] != "active":
        raise HTTPException(404, "no BANK. customer uses this Discord account")
    rows = (
        await conn.execute(
            text(
                "SELECT number, kind, nickname FROM accounts WHERE owner_kind='customer' "
                "AND owner_id=:o AND kind IN ('checking','savings') AND status='active' "
                "ORDER BY created_ts"
            ),
            {"o": str(cust[0])},
        )
    ).all()
    link = await live_link(conn, cust[0])
    return {
        "discord_id": discord_id,
        "accounts": [{"account_number": r[0], "kind": r[1], "nickname": r[2]} for r in rows],
        "linked": bool(link),
    }


async def _partner_enabled(conn) -> None:
    if not (await settings_admin.exchange_settings(conn))["enabled"]:
        raise HTTPException(409, "the Exchange link is switched off at BANK.")


async def accept_partner_link(conn: AsyncConnection, body: dict) -> dict:
    """/rail/v1/exchange-links: a link the customer started and confirmed on the Exchange."""
    await _partner_enabled(conn)
    link_id = UUID(str(body["link_id"]))
    prior = (
        (
            await conn.execute(
                text(
                    "SELECT l.link_ref, l.status, a.number, c.discord_id FROM exchange_links l "
                    "JOIN accounts a USING (account_id) JOIN customers c USING (customer_id) "
                    "WHERE l.link_id=:l"
                ),
                {"l": link_id},
            )
        )
        .mappings()
        .first()
    )
    if prior:
        same = (prior["link_ref"], prior["number"], prior["discord_id"]) == (
            body["link_ref"],
            body["account_number"],
            body["discord_id"],
        )
        if not same:
            raise HTTPException(409, "link_id was already used for a different link")
        return {"link_id": str(link_id), "link_ref": prior["link_ref"], "status": prior["status"]}
    row = (
        (
            await conn.execute(
                text(
                    "SELECT a.account_id, a.kind, a.status, a.owner_kind, c.customer_id, "
                    "c.discord_id, c.status AS cstatus FROM accounts a LEFT JOIN customers c "
                    "ON a.owner_kind='customer' AND a.owner_id = CAST(c.customer_id AS text) "
                    "WHERE a.number=:n"
                ),
                {"n": body["account_number"]},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(404, "account not found")
    if row["customer_id"] is None or row["kind"] not in ("checking", "savings"):
        raise HTTPException(409, "not a personal checking or savings account")
    if row["status"] != "active" or row["cstatus"] != "active":
        raise HTTPException(409, "account is not active")
    if not row["discord_id"] or row["discord_id"] != body["discord_id"]:
        raise HTTPException(409, "discord_mismatch")
    if await live_link(conn, row["customer_id"]):
        raise HTTPException(409, "this customer already has an Exchange link")
    if (
        await conn.execute(
            text("SELECT 1 FROM exchange_links WHERE link_ref=:r"), {"r": body["link_ref"]}
        )
    ).first():
        raise HTTPException(409, "link_ref was already used")
    await conn.execute(
        text(
            "INSERT INTO exchange_links (link_id, link_ref, customer_id, account_id, discord_id, "
            "exchange_account_id, initiated_by, status, activated_ts) VALUES (:l, :r, :c, :a, :d, "
            ":x, 'exchange', 'active', now())"
        ),
        {
            "l": link_id,
            "r": body["link_ref"],
            "c": row["customer_id"],
            "a": row["account_id"],
            "d": row["discord_id"],
            "x": body.get("exchange_account_id"),
        },
    )
    await audit(
        conn,
        actor_kind="rail_client",
        actor_id="exchange",
        action="exchange.linked",
        target=str(link_id),
        detail={"account": str(row["account_id"]), "by": "exchange"},
    )
    await _notify(
        row["discord_id"],
        f"Your BANK. account {_label(body['account_number'])} is now linked to your Exchange "
        "account. If this was not you, unlink it on the BANK. Exchange tab and contact staff.",
    )
    return {"link_id": str(link_id), "link_ref": body["link_ref"], "status": "active"}


async def partner_revoke(conn: AsyncConnection, link_id: UUID) -> dict:
    """/rail/v1/exchange-links/{id}/revoke. Refused while a consent on the link is bound."""
    row = (
        await conn.execute(
            text("SELECT status FROM exchange_links WHERE link_id=:l FOR UPDATE"), {"l": link_id}
        )
    ).first()
    if row is None:
        raise HTTPException(404, "link not found")
    if await _bound_consent(conn, link_id):
        raise HTTPException(409, "a consent on this link is bound to an open loan")
    if row[0] != "revoked":
        await _close_link(conn, link_id, "exchange")
        await audit(
            conn,
            actor_kind="rail_client",
            actor_id="exchange",
            action="exchange.unlinked",
            target=str(link_id),
        )
    return {"link_id": str(link_id), "status": "revoked"}


async def _notify(discord_id: str | None, content: str) -> None:
    from app.services import discord

    if not discord_id:
        return
    try:
        await discord.send_dm(discord_id, content)
    except Exception:
        log.exception("exchange DM failed")


async def link_ref_for_journal(conn: AsyncConnection, journal_id, settlement_account) -> str | None:
    """The link_ref of an active link whose account sent money in this journal (a transfer to
    the settlement account). Server-derived: the memo plays no part."""
    return (
        await conn.execute(
            text(
                "SELECT l.link_ref FROM journals j JOIN postings p USING (journal_id) "
                "JOIN exchange_links l ON l.account_id = p.account_id AND l.status='active' "
                "WHERE j.journal_id=:j AND j.kind='transfer' AND p.account_id <> :s "
                "AND p.amount < 0 LIMIT 1"
            ),
            {"j": journal_id, "s": settlement_account},
        )
    ).scalar()


# --- status ---------------------------------------------------------------------------------


async def status(conn: AsyncConnection, customer) -> dict:
    cfg = await settings_admin.exchange_settings(conn)
    link = await live_link(conn, customer.customer_id)
    moves = (
        (
            await conn.execute(
                text(
                    "SELECT move_id, direction, amount, fee, status, error, created_ts, "
                    "settled_amount FROM exchange_moves WHERE customer_id=:c "
                    "ORDER BY created_ts DESC LIMIT 25"
                ),
                {"c": customer.customer_id},
            )
        )
        .mappings()
        .all()
    )
    await expire_consents(conn)
    consents = await list_consents(conn, customer.customer_id)
    return {
        "flags": cfg,
        "configured": xc.configured(),
        "discord": bool(customer.discord_id),
        "link": None
        if link is None
        else {
            "link_id": str(link["link_id"]),
            "link_ref": link["link_ref"],
            "status": link["status"],
            "account_id": str(link["account_id"]),
            "account_number": link["number"],
            "initiated_by": link["initiated_by"],
            "since": (link["activated_ts"] or link["created_ts"]).isoformat(),
            "reason": link["status_reason"],
            "deposit_memo": f"TSE:{link['link_ref']}",
        },
        "moves": [
            {
                "move_id": str(m["move_id"]),
                "direction": m["direction"],
                "amount": str(m["amount"]),
                "fee": str(m["fee"]),
                "status": m["status"],
                "error": m["error"],
                "created": m["created_ts"].isoformat(),
                "settled_amount": None if m["settled_amount"] is None else str(m["settled_amount"]),
            }
            for m in moves
        ],
        "consents": consents,
        "exchange_url": xc.public_url(),
    }


# --- send (BANK. -> Exchange) ---------------------------------------------------------------


async def _settlement(conn) -> UUID:
    from app.services.rails import _exchange_account

    acct = await _exchange_account(conn)
    if acct is None:
        raise HTTPException(409, "the Exchange has no account at BANK. yet")
    return acct


async def send_to_exchange(
    conn: AsyncConnection, customer, amount: Decimal, client_key: str | None
):
    """A transfer from the linked account to the Exchange's settlement account. The usual
    transfer fee and step-up threshold apply; above it the transfer runs at /step-up/confirm
    (purpose transfer, whose payload carries exchange_move so the move is recorded there)."""
    await flags(conn, "deposits")
    _cents(amount)  # the Exchange's poller credits whole cents
    link = await require_link(conn, customer)
    settle = await _settlement(conn)
    idem = accts.new_idem(customer.customer_id, client_key) + ":tse"
    p = {
        "from": str(link["account_id"]),
        "to": str(settle),
        "amount": str(accts.money(amount)),
        "memo": f"TSE:{link['link_ref']}",
        "idem": idem,
        "exchange_move": str(uuid5(NAMESPACE_URL, idem)),
        "link_id": str(link["link_id"]),
    }
    if accts.needs_step_up(amount):
        cid = await accts.start_step_up(
            conn,
            customer,
            "transfer",
            p,
            f"sending {p['amount']} {settings.currency} from {_label(link['number'])} to your "
            "Exchange account",
        )
        return {"status": "step_up_required", "challenge_id": cid}
    r = await accts.transfer(
        conn,
        actor=customer.customer_id,
        from_account=link["account_id"],
        to_account=settle,
        amount=Decimal(p["amount"]),
        memo=p["memo"],
        idempotency_key=idem,
    )
    await record_send(conn, customer.customer_id, p, r)
    return {
        "status": "sent",
        "move_id": p["exchange_move"],
        "journal_id": str(r.journal_id),
        "fee": str(r.fee),
    }


async def check_send(conn: AsyncConnection, customer, p: dict) -> None:
    """Before a confirmed send runs: the link must still be the active one it was made for."""
    await flags(conn, "deposits")
    link = await require_link(conn, customer)
    if str(link["link_id"]) != p["link_id"] or str(link["account_id"]) != p["from"]:
        raise HTTPException(409, "your Exchange link changed; start the transfer again")


async def record_send(conn: AsyncConnection, customer_id, p: dict, r) -> None:
    await conn.execute(
        text(
            "INSERT INTO exchange_moves (move_id, link_id, customer_id, account_id, direction, "
            "amount, fee, status, journal_id) VALUES (:m, :l, :c, :a, 'send', :amt, :fee, 'sent', "
            ":j) ON CONFLICT (move_id) DO NOTHING"
        ),
        {
            "m": UUID(p["exchange_move"]),
            "l": UUID(p["link_id"]),
            "c": customer_id,
            "a": UUID(p["from"]),
            "amt": Decimal(p["amount"]),
            "fee": r.fee,
            "j": r.journal_id,
        },
    )


# --- pull (Exchange -> BANK.) ---------------------------------------------------------------


async def start_pull(conn: AsyncConnection, customer, amount: Decimal) -> dict:
    """Every pull is confirmed with a code, whatever the amount."""
    await flags(conn, "pulls")
    link = await require_link(conn, customer)
    amount = _cents(amount)
    cid = await accts.start_step_up(
        conn,
        customer,
        "exchange_pull",
        {"pull_id": str(uuid4()), "link_id": str(link["link_id"]), "amount": amount},
        f"a withdrawal of {amount} {settings.currency} from your Exchange account to BANK. "
        f"account {_label(link['number'])} (pending Exchange approval)",
    )
    return {"status": "step_up_required", "challenge_id": cid}


def _withdrawal_id(resp: dict) -> str | None:
    v = resp.get("withdrawal_id") or resp.get("request_id") or resp.get("id")
    return str(v) if v else None


async def execute_pull(conn: AsyncConnection, customer, p: dict) -> dict:
    """Runs at /api/step-up/confirm. Idempotent on pull_id, here and on the Exchange."""
    await flags(conn, "pulls")
    link = await require_link(conn, customer)
    if str(link["link_id"]) != p["link_id"]:
        raise HTTPException(409, "your Exchange link changed; start the withdrawal again")
    pull_id = UUID(p["pull_id"])
    body = {"link_id": p["link_id"], "amount": _cents(p["amount"]), "pull_id": p["pull_id"]}
    prior = (
        await conn.execute(
            text(
                "SELECT status, exchange_withdrawal_id FROM exchange_moves WHERE move_id=:m "
                "FOR UPDATE"
            ),
            {"m": pull_id},
        )
    ).first()
    if prior:
        out = {
            "status": prior[0],
            "pull_id": str(pull_id),
            "withdrawal_id": prior[1],
            "replayed": True,
        }
        if prior[0] == "requested" and not prior[1]:
            # The first POST's outcome is unknown: ask again (idempotent on pull_id on the
            # Exchange) so the withdrawal id is on record for the payout to match.
            try:
                wid = _withdrawal_id(await xc.request("POST", "/withdrawals", body=body))
            except xc.ExchangeError:
                return out  # still queued in the outbox
            await _pull_accepted(conn, pull_id, wid)
            out.update(status="pending", withdrawal_id=wid)
        return out
    await conn.execute(
        text(
            "INSERT INTO exchange_moves (move_id, link_id, customer_id, account_id, direction, "
            "amount, status) VALUES (:m, :l, :c, :a, 'pull', :amt, 'requested')"
        ),
        {
            "m": pull_id,
            "l": link["link_id"],
            "c": customer.customer_id,
            "a": link["account_id"],
            "amt": Decimal(body["amount"]),
        },
    )
    try:
        resp = await xc.request("POST", "/withdrawals", body=body)
    except xc.ExchangeError as e:
        if e.definitive or not xc.configured():
            raise _http(e) from e
        await enqueue(
            conn, "pull", f"pull:{pull_id}", "POST", "/withdrawals", body, ref=str(pull_id)
        )
        return {"status": "requested", "pull_id": str(pull_id)}
    wid = _withdrawal_id(resp)
    await _pull_accepted(conn, pull_id, wid)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="exchange.pull_requested",
        target=str(pull_id),
        detail={"amount": p["amount"], "withdrawal_id": wid},
    )
    return {"status": "pending", "pull_id": str(pull_id), "withdrawal_id": wid}


async def _pull_accepted(conn, pull_id, withdrawal_id) -> None:
    """The Exchange accepted the pull (first answer or a retry). The withdrawal id is recorded
    even when the move already left 'requested', so settle_pull and refresh_pulls can match it."""
    await conn.execute(
        text(
            "UPDATE exchange_moves SET exchange_withdrawal_id=COALESCE(exchange_withdrawal_id, :w), "
            "status=CASE WHEN status='requested' THEN 'pending' ELSE status END, updated_ts=now() "
            "WHERE move_id=:m AND status IN ('requested','pending','settled')"
        ),
        {"m": pull_id, "w": withdrawal_id},
    )


async def settle_pull(
    conn: AsyncConnection, *, dest, amount: Decimal, idem_key: str, note: str | None
) -> None:
    """A /rail/v1/payouts from the Exchange that pays a pull: matched by the Exchange's
    withdrawal id or our pull_id appearing in its idempotency key or note."""
    hay = f"{idem_key} {note or ''}"
    row = (
        await conn.execute(
            text(
                "SELECT move_id FROM exchange_moves WHERE direction='pull' AND account_id=:a "
                "AND status IN ('requested','pending') AND (strpos(:h, CAST(move_id AS text)) > 0 "
                "OR (exchange_withdrawal_id IS NOT NULL AND exchange_withdrawal_id <> '' "
                "    AND strpos(:h, exchange_withdrawal_id) > 0)) "
                "ORDER BY created_ts LIMIT 1 FOR UPDATE"
            ),
            {"a": dest, "h": hay},
        )
    ).first()
    if row:
        await conn.execute(
            text(
                "UPDATE exchange_moves SET status='settled', settled_amount=:s, updated_ts=now() "
                "WHERE move_id=:m"
            ),
            {"m": row[0], "s": amount},
        )


def _paid(resp: dict) -> Decimal | None:
    for k in ("net_amount", "amount"):
        try:
            return Decimal(str(resp[k]))
        except (KeyError, ArithmeticError, ValueError):
            continue
    return None


async def refresh_pulls(limit: int = 20) -> int:
    """Pending pulls, checked on the Exchange: one it refused after accepting it (an admin
    rejected the withdrawal) is marked failed, one it reports completed is marked settled (its
    payout normally settles it first, but cannot match a pull whose withdrawal id was never
    recorded here)."""
    if not xc.configured():
        return 0
    async with db.engine.begin() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT move_id, exchange_withdrawal_id FROM exchange_moves WHERE "
                    "direction='pull' AND status='pending' AND exchange_withdrawal_id IS NOT NULL "
                    "AND updated_ts < now() - make_interval(secs => :s) ORDER BY updated_ts LIMIT :l"
                ),
                {"s": PULL_REFRESH_SECONDS, "l": limit},
            )
        ).all()
    n = 0
    for move_id, wid in rows:
        try:
            resp = await xc.request("GET", f"/withdrawals/{wid}")
        except xc.ExchangeError as e:
            log.info("pull %s status check failed: %s", move_id, e)
            resp = None
        st = str((resp or {}).get("status", "")).lower()
        async with db.engine.begin() as conn:
            if st == "completed":
                # Paid out by the Exchange. Its payout settles the move when it can match it
                # (settle_pull); this covers one it could not.
                await conn.execute(
                    text(
                        "UPDATE exchange_moves SET status='settled', settled_amount=:s, "
                        "updated_ts=now() WHERE move_id=:m AND status='pending'"
                    ),
                    {"m": move_id, "s": _paid(resp)},
                )
                n += 1
            elif st in ("rejected", "failed", "cancelled", "canceled", "refunded"):
                await conn.execute(
                    text(
                        "UPDATE exchange_moves SET status='failed', error=:e, updated_ts=now() "
                        "WHERE move_id=:m AND status='pending'"
                    ),
                    {"m": move_id, "e": f"Exchange: {st}"},
                )
                n += 1
            else:
                await conn.execute(
                    text("UPDATE exchange_moves SET updated_ts=now() WHERE move_id=:m"),
                    {"m": move_id},
                )
    return n


# --- collateral consents --------------------------------------------------------------------


def _consent_row(r) -> dict:
    return {
        "consent_id": str(r["consent_id"]),
        "status": r["status"],
        "max_obligation": str(r["max_obligation"]),
        "assented": r["assented_ts"].isoformat(),
        "expires": r["expires_ts"].isoformat(),
        "affirmed": r["affirmed_ts"].isoformat() if r["affirmed_ts"] else None,
        "loan_id": str(r["loan_id"]) if r["loan_id"] else None,
        "text_version": r["text_version"],
        "affirm_url": f"{xc.public_url()}/bank-consent/{r['consent_id']}",
    }


async def list_consents(conn: AsyncConnection, customer_id) -> list[dict]:
    rows = (
        (
            await conn.execute(
                text(
                    "SELECT * FROM exchange_collateral_consents WHERE customer_id=:c "
                    "ORDER BY assented_ts DESC LIMIT 20"
                ),
                {"c": customer_id},
            )
        )
        .mappings()
        .all()
    )
    return [_consent_row(r) for r in rows]


async def expire_consents(conn: AsyncConnection) -> int:
    """Consents unused for CONSENT_DAYS expire here. The Exchange has no expiry (and refuses to
    revoke a link while one is affirmed), so each is revoked there through the outbox."""
    ids = (
        (
            await conn.execute(
                text(
                    "UPDATE exchange_collateral_consents SET status='expired' WHERE status IN "
                    "('bank_assented','exchange_affirmed') AND expires_ts < now() "
                    "AND loan_id IS NULL RETURNING consent_id"
                )
            )
        )
        .scalars()
        .all()
    )
    for consent_id in ids:
        path = f"/consents/{consent_id}/revoke"
        await enqueue(
            conn,
            "consent_revoke",
            f"consent_revoke:{consent_id}",
            "POST",
            path,
            {"reason": "expired"},
            ref=str(consent_id),
        )
    return len(ids)


async def start_consent(conn: AsyncConnection, customer, max_obligation: Decimal) -> dict:
    """Both boxes ticked (checked by the API), then a code (exchange_consent)."""
    await flags(conn, "secured_loans")
    link = await require_link(conn, customer)
    cid = await accts.start_step_up(
        conn,
        customer,
        "exchange_consent",
        {
            "consent_id": str(uuid4()),
            "link_id": str(link["link_id"]),
            "max_obligation": _cents(max_obligation),
            "text_version": CONSENT_VERSION,
            "text_sha256": CONSENT_SHA256,
        },
        f"letting the Exchange disclose your TSE holdings to BANK. and liquidate them to repay a "
        f"BANK. loan of up to {_cents(max_obligation)} {settings.currency}",
    )
    return {"status": "step_up_required", "challenge_id": cid}


async def complete_consent(conn: AsyncConnection, customer, p: dict) -> dict:
    await flags(conn, "secured_loans")
    link = await require_link(conn, customer)
    if str(link["link_id"]) != p["link_id"]:
        raise HTTPException(409, "your Exchange link changed; start again")
    if p["text_sha256"] != CONSENT_SHA256:
        raise HTTPException(409, "the consent text changed; read it again")
    row = (
        (
            await conn.execute(
                text(
                    "INSERT INTO exchange_collateral_consents (consent_id, customer_id, link_id, "
                    "max_obligation, text_version, text_sha256, expires_ts) VALUES (:i, :c, :l, :m, "
                    ":v, :h, now() + make_interval(days => :d)) ON CONFLICT (consent_id) DO NOTHING "
                    "RETURNING *"
                ),
                {
                    "i": UUID(p["consent_id"]),
                    "c": customer.customer_id,
                    "l": link["link_id"],
                    "m": Decimal(p["max_obligation"]),
                    "v": p["text_version"],
                    "h": p["text_sha256"],
                    "d": CONSENT_DAYS,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(409, "consent already recorded")
    body = {
        "consent_id": p["consent_id"],
        "link_id": p["link_id"],
        "discord_id": customer.discord_id,
        "max_obligation": _cents(p["max_obligation"]),
        "text_version": p["text_version"],
        "text_sha256": p["text_sha256"],
        "assented_ts": row["assented_ts"].isoformat(),
        "expires_ts": row["expires_ts"].isoformat(),
    }
    try:
        await xc.request("POST", "/consents", body=body)
    except xc.ExchangeError as e:
        if e.definitive or not xc.configured():
            raise _http(e) from e
        await enqueue(
            conn,
            "consent",
            f"consent:{p['consent_id']}",
            "POST",
            "/consents",
            body,
            ref=p["consent_id"],
        )
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="exchange.consent_assented",
        target=p["consent_id"],
        detail={"max_obligation": p["max_obligation"], "text_sha256": p["text_sha256"]},
    )
    return _consent_row(row)


async def _own_consent(conn, customer_id, consent_id: UUID, *, lock: bool = False) -> dict:
    row = (
        (
            await conn.execute(
                text(
                    "SELECT * FROM exchange_collateral_consents WHERE consent_id=:i AND "
                    "customer_id=:c" + (" FOR UPDATE" if lock else "")
                ),
                {"i": consent_id, "c": customer_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(404, "consent not found")
    return dict(row)


async def consent_status(conn: AsyncConnection, customer, consent_id: UUID) -> dict:
    """The consent with its status checked live on the Exchange (affirmed there or not)."""
    await expire_consents(conn)
    c = await _own_consent(conn, customer.customer_id, consent_id, lock=True)
    if c["status"] in ("bank_assented", "exchange_affirmed") and xc.configured():
        try:
            resp = await xc.request("GET", f"/consents/{consent_id}")
        except xc.ExchangeError as e:
            if e.status_code != 404:
                log.info("consent %s status check failed: %s", consent_id, e)
            resp = {}
        theirs = CONSENT_STATUS.get(str(resp.get("status", "")))
        if theirs == "exchange_affirmed" and c["status"] == "bank_assented":
            await conn.execute(
                text(
                    "UPDATE exchange_collateral_consents SET status='exchange_affirmed', "
                    "affirmed_ts=now() WHERE consent_id=:i"
                ),
                {"i": consent_id},
            )
        elif theirs == "revoked":
            await conn.execute(
                text(
                    "UPDATE exchange_collateral_consents SET status='revoked', revoked_ts=now() "
                    "WHERE consent_id=:i AND status IN ('bank_assented','exchange_affirmed')"
                ),
                {"i": consent_id},
            )
        elif theirs == "bank_assented" and c["status"] == "exchange_affirmed":
            # The Exchange no longer has it affirmed: trust the live answer.
            await conn.execute(
                text(
                    "UPDATE exchange_collateral_consents SET status='bank_assented', "
                    "affirmed_ts=NULL WHERE consent_id=:i"
                ),
                {"i": consent_id},
            )
        c = await _own_consent(conn, customer.customer_id, consent_id)
    return _consent_row(c)


async def require_affirmed(conn: AsyncConnection, customer, consent_id: UUID) -> dict:
    """For a loan application: affirmed on the Exchange right now, unused, unexpired."""
    c = await consent_status(conn, customer, consent_id)
    if c["status"] != "exchange_affirmed":
        raise HTTPException(
            409,
            "affirm this consent on the Exchange first"
            if c["status"] == "bank_assented"
            else f"this consent is {c['status']}",
        )
    if c["loan_id"]:
        raise HTTPException(409, "this consent already secures a loan")
    return c


async def valuation(conn: AsyncConnection, consent_id) -> dict:
    """GET /consents/{id}/valuation. A stale mark is a 409 stale_mark:SYM from the Exchange and
    is refused here too. Returns the Exchange's answer with eligible_collateral as Decimal."""
    try:
        v = await xc.request("GET", f"/consents/{consent_id}/valuation")
    except xc.ExchangeError as e:
        if e.status_code == 409 and str(e.detail).startswith("stale_mark"):
            sym = str(e.detail).partition(":")[2] or "a holding"
            raise HTTPException(409, f"the price of {sym} is stale; try again later") from e
        raise _http(e) from e
    try:
        v["eligible_collateral"] = Decimal(str(v["eligible_collateral"]))
    except Exception as e:
        raise HTTPException(502, "the Exchange sent an unreadable valuation") from e
    return v


def existing_debt(v: dict) -> Decimal:
    """What the Exchange account already owes against the same collateral (its margin loans and
    other obligations), if the valuation says."""
    if v.get("existing_debt") is not None:
        return Decimal(str(v["existing_debt"]))
    return sum(
        (Decimal(str(v.get(k) or 0)) for k in ("margin_debt", "obligations_outstanding")),
        Decimal(0),
    )


async def revoke_consent(conn: AsyncConnection, customer, consent_id: UUID) -> dict:
    """Allowed until the consent is bound to a disbursed loan, never after."""
    c = await _own_consent(conn, customer.customer_id, consent_id, lock=True)
    if c["status"] in ("bound", "released"):
        raise HTTPException(
            409, "this consent secures a loan that was paid out; it lasts until the loan is closed"
        )
    if c["status"] == "revoked":
        return {"consent_id": str(consent_id), "status": c["status"]}
    # Expired here is still live on the Exchange (it has no expiry): revoke it there too.
    await _revoke_consent_on_exchange(conn, consent_id, "customer")
    await _mark_consent_revoked(conn, consent_id)
    await audit(
        conn,
        actor_kind="customer",
        actor_id=str(customer.customer_id),
        action="exchange.consent_revoked",
        target=str(consent_id),
    )
    return {"consent_id": str(consent_id), "status": "revoked"}


# --- outbox ---------------------------------------------------------------------------------


async def enqueue(
    conn: AsyncConnection,
    kind: str,
    idem_key: str,
    method: str,
    path: str,
    body: dict | None,
    *,
    ref: str | None = None,
    status: str = "pending",
) -> None:
    """Queue a call for deliver_outbox. The same idem_key is queued once."""
    await conn.execute(
        text(
            "INSERT INTO exchange_outbox (kind, idem_key, payload, status) "
            "VALUES (:k, :i, CAST(:p AS jsonb), :s) ON CONFLICT (idem_key) DO NOTHING"
        ),
        {
            "k": kind,
            "i": idem_key,
            "p": json.dumps(
                {"method": method, "path": path, "body": body, "ref": ref}, default=str
            ),
            "s": status,
        },
    )


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 2 ** max(attempts - 1, 0), OUTBOX_MAX_BACKOFF))


async def deliver_outbox(limit: int = 20) -> int:
    """Send due outbox calls, each in its own transaction. 2xx = done, 4xx = failed (a human
    looks at it, Admin > Treasury > Exchange), anything else is retried with backoff."""
    if not xc.configured():
        return 0
    async with db.engine.begin() as conn:
        ids = (
            (
                await conn.execute(
                    text(
                        "SELECT outbox_id FROM exchange_outbox WHERE status='pending' "
                        "AND next_attempt_ts <= now() ORDER BY outbox_id LIMIT :l"
                    ),
                    {"l": limit},
                )
            )
            .scalars()
            .all()
        )
    done = 0
    for oid in ids:
        async with db.engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "SELECT outbox_id, kind, payload, attempts FROM exchange_outbox "
                            "WHERE outbox_id=:i AND status='pending' FOR UPDATE SKIP LOCKED"
                        ),
                        {"i": oid},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                continue
            p = row["payload"]
            if (
                row["kind"] == "link_revoke"
                and p.get("ref")
                and await _consent_revokes_pending(conn, UUID(p["ref"]))
            ):
                # The Exchange refuses to revoke a link while a consent on it is affirmed:
                # wait for the queued consent revokes first.
                await conn.execute(
                    text(
                        "UPDATE exchange_outbox SET next_attempt_ts=now() + interval '30 seconds' "
                        "WHERE outbox_id=:i"
                    ),
                    {"i": oid},
                )
                continue
            try:
                resp = await xc.request(p["method"], p["path"], body=p.get("body"))
                err = None
            except xc.ExchangeError as e:
                resp, err = None, e
            attempts = row["attempts"] + 1
            # Closing an obligation the Exchange never had is as good as closing it.
            if err is not None and row["kind"] == "close" and err.status_code == 404:
                resp, err = {}, None
            if err is None:
                await conn.execute(
                    text(
                        "UPDATE exchange_outbox SET status='done', attempts=:a, done_ts=now(), "
                        "last_error=NULL WHERE outbox_id=:i"
                    ),
                    {"i": oid, "a": attempts},
                )
                await _outbox_done(conn, row["kind"], p, resp or {})
                done += 1
            elif err.definitive:
                await conn.execute(
                    text(
                        "UPDATE exchange_outbox SET status='failed', attempts=:a, last_error=:e "
                        "WHERE outbox_id=:i"
                    ),
                    {"i": oid, "a": attempts, "e": f"{err.status_code}: {err.detail}"[:500]},
                )
                await _outbox_failed(conn, row["kind"], p, err)
            else:
                await conn.execute(
                    text(
                        "UPDATE exchange_outbox SET attempts=:a, last_error=:e, "
                        "next_attempt_ts=now() + make_interval(secs => :s) WHERE outbox_id=:i"
                    ),
                    {
                        "i": oid,
                        "a": attempts,
                        "e": f"{err.status_code or 'network'}: {err.detail}"[:500],
                        "s": _backoff(attempts).total_seconds(),
                    },
                )
    return done


async def _outbox_done(conn, kind: str, p: dict, resp: dict) -> None:
    if kind == "link":
        await _activate(conn, UUID(p["ref"]))
    elif kind == "pull":
        await _pull_accepted(conn, UUID(p["ref"]), _withdrawal_id(resp))


async def _outbox_failed(conn, kind: str, p: dict, err: xc.ExchangeError) -> None:
    if kind == "link":
        await conn.execute(
            text(
                "UPDATE exchange_links SET status='revoked', revoked_ts=now(), status_reason=:r "
                "WHERE link_id=:l AND status='pending'"
            ),
            {"l": UUID(p["ref"]), "r": f"refused by the Exchange: {err.detail}"[:200]},
        )
    elif kind == "pull":
        await conn.execute(
            text(
                "UPDATE exchange_moves SET status='failed', error=:e, updated_ts=now() "
                "WHERE move_id=:m AND status='requested'"
            ),
            {"m": UUID(p["ref"]), "e": f"Exchange: {err.detail}"[:200]},
        )
    elif kind == "consent":
        await conn.execute(
            text(
                "UPDATE exchange_collateral_consents SET status='revoked', revoked_ts=now() "
                "WHERE consent_id=:i AND status='bank_assented'"
            ),
            {"i": UUID(p["ref"])},
        )


async def sync() -> None:
    """Worker job exchange_sync: obligations to the Exchange, and pulls it turned down."""
    from app.services import lending

    if not xc.configured():
        return
    await lending.sync_obligations()
    await refresh_pulls()
