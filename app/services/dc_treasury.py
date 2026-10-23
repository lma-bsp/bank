"""DemocracyCraft Treasury rail: deposits in, payouts out, Minecraft identity links.

Same upstream API and conventions as the Exchange's DC Treasury integration, but this is the
bank's own client reading BANK_DC_*. The firm it uses (TSEGovtBank) is shared with the Exchange,
never the Exchange's deposit firm; see README "Sharing the Exchange's firm". BANK_DC_WATCH_FIRMS
tokens are read-only balance lookups for the admin treasury view, never used to move money.

  * Money is always a decimal string on the wire, never a float.
  * Deposits come from the page-numbered, newest-first account feed (getTransactions). The feed
    has no counterparty field, so routing uses the payment memo, then the payer's verified
    Minecraft UUID (initiatorUuid). Nothing that settled before the rail was enabled is credited.
  * Payouts go to a player's DC account via transferToPlayer with an idempotency key. A 4xx means
    the money did not move (safe to reverse); a network error, 5xx or 409 is ambiguous and is
    held for a person, never auto-refunded.
"""

import copy
import logging
import random
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app import ratelimit
from app.config import settings
from app.services import rails
from app.services.audit import audit
from app.services.rails import RailTx, WithdrawResult

log = logging.getLogger("bank.dc")
PAGE_LIMIT = 100
MAX_PAGES = 50  # one poll never walks more than this; the next poll resumes from the watermark
OVERLAP = timedelta(hours=1)  # re-scan a little behind the watermark; deposits dedupe on txnId
CHALLENGE_TTL = timedelta(minutes=30)
ACCOUNT_NUMBER = re.compile(r"\b(4\d{9})\b")
# An in-game business paying our firm: "Business payment: PAYER -> FIRM". PAYER is the paying
# company's name, which a business registers here as its alias (orgs.business_name).
BUSINESS_PAYMENT = re.compile(r"^\s*Business payment:\s*(.+?)\s*->\s*(.+?)\s*$", re.I)

# Documented per-minute budgets, kept under the personal-key numbers.
RATE = {
    "getTransactions": 50,
    "getBalance": 100,
    "getAccountByPlayer": 50,
    "transferToPlayer": 25,
    "transferToFirm": 25,
}
PATHS = {
    "getTransactions": ("GET", "/api/v1/accounts/{accountId}/transactions"),
    "getBalance": ("GET", "/api/v1/accounts/{accountId}/balance"),
    "getAccountByPlayer": ("GET", "/api/v1/accounts/by-player"),
    "transferToPlayer": ("POST", "/api/v1/transfers/to-player"),
    "transferToFirm": ("POST", "/api/v1/transfers/to-firm"),
}


class DcError(Exception):
    """code is LOCAL_* for client-side failures, otherwise the upstream's error code."""

    def __init__(self, code: str, message: str, status_code: int | None = None):
        super().__init__(message)
        self.code, self.message, self.status_code = code, message, status_code


def configured() -> bool:
    return bool(settings.dc_token and settings.dc_account_id)


def _payout_creds() -> tuple[str, str]:
    """Payouts may be funded from a different firm than deposits land in (the Exchange does
    this). The account and its token must travel together: the wrong key fails as
    INSUFFICIENT_FUNDS, not as an auth error."""
    return (
        settings.dc_payout_token or settings.dc_token,
        settings.dc_payout_account_id or settings.dc_account_id,
    )


async def call(
    op: str,
    *,
    path_params=None,
    params=None,
    body=None,
    token: str | None = None,
    idempotency_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
):
    token = token or settings.dc_token
    if not token:
        raise DcError("LOCAL_NO_TOKEN", "BANK_DC_TOKEN is not set")
    method, path = PATHS[op]
    try:
        ratelimit.hit(f"dc:{op}", limit=RATE[op])
    except HTTPException as e:
        raise DcError("LOCAL_RATE_LIMITED", f"client-side rate limit for {op}") from e
    headers = {"Authorization": f"Bearer {token}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        async with httpx.AsyncClient(
            base_url=settings.dc_base_url, timeout=10, transport=transport
        ) as http:
            r = await http.request(
                method,
                path.format(**(path_params or {})),
                headers=headers,
                params=params,
                json=body,
            )
    except httpx.HTTPError as e:
        raise DcError("LOCAL_NETWORK_ERROR", f"{type(e).__name__}: {e}") from e
    if r.status_code >= 400:
        code, message = "UPSTREAM_ERROR", f"HTTP {r.status_code}"
        try:
            j = r.json()
            code, message = j.get("error") or code, j.get("message") or message
        except ValueError:
            pass
        raise DcError(code, message, r.status_code)
    try:
        return r.json()
    except ValueError:
        return None


def safe_to_reverse(e: DcError) -> bool:
    """True only when DC definitively refused and no money moved."""
    if e.code.startswith("LOCAL_"):
        return e.code != "LOCAL_NETWORK_ERROR"
    if e.status_code is None or e.status_code == 409:  # 409: maybe an idempotency replay
        return False
    return 400 <= e.status_code < 500


def _foreign(memo: str, payer: str | None) -> bool:
    """Traffic that belongs to another service sharing this firm (the Exchange's own sweeps and
    reserve movements). Skipped entirely: never credited, never used to link an account."""
    prefixes = [p.strip().lower() for p in settings.dc_ignore_memo_prefixes.split(",") if p.strip()]
    if any(memo.lower().startswith(p) for p in prefixes):
        return True
    ignored = {undash(p) for p in settings.dc_ignore_payers.split(",") if p.strip()}
    return bool(payer and payer in ignored)


def _prefixed(memo: str, setting: str) -> bool:
    return any(memo.startswith(p.strip()) for p in setting.split(",") if p.strip())


def exchange_move(it: dict) -> RailTx | None:
    """A feed item that is the Exchange's own money moving through the shared firm: a sweep in
    from TSEInvestmentBank (positive) or one of its outbound treasury actions (negative)."""
    memo = str(it.get("memo") or it.get("message") or "")
    try:
        amount = Decimal(str(it.get("amount")))
    except Exception:
        return None
    if it.get("txnId") is None or not amount.is_finite() or amount == 0:
        return None
    if amount > 0 and not _prefixed(memo, settings.dc_exchange_in_prefixes):
        return None
    if amount < 0 and not _prefixed(memo, settings.dc_exchange_out_prefixes):
        return None
    payer = undash(str(it["initiatorUuid"])) if it.get("initiatorUuid") else None
    return RailTx(
        external_id=str(it["txnId"]),
        amount=amount,
        reference=memo or None,
        payer=payer,
        memo=memo,
        raw=it,
        kind="exchange",
    )


def dash_uuid(raw: str) -> str:
    h = raw.replace("-", "").lower()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}" if len(h) == 32 else raw


def undash(raw: str) -> str:
    return raw.replace("-", "").lower()


def parse_ts(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


class DcTreasuryRail:
    key = "dc_treasury"
    uses_linked_minecraft = True
    requires_backing = True  # withdrawals are limited to what came in through this rail

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport
        # counts from the last list_transactions walk; rails.poll_rails reads this via getattr
        self.last_poll_stats: dict | None = None

    async def health(self) -> bool:
        try:
            await call(
                "getBalance",
                path_params={"accountId": settings.dc_account_id},
                transport=self._transport,
            )
            return True
        except DcError:
            return False

    async def get_balance(self) -> Decimal:
        r = await call(
            "getBalance",
            path_params={"accountId": settings.dc_account_id},
            transport=self._transport,
        )
        return Decimal(str((r or {})["balance"]))

    async def _walk(self, account_id: str, token: str | None, floor: datetime | None):
        """Feed items settled at or after `floor` (all of them if None), newest first. The second
        value is False when the walk hit MAX_PAGES with older history still unread."""
        items_out: list[dict] = []
        page = 1
        while page <= MAX_PAGES:
            res = await call(
                "getTransactions",
                path_params={"accountId": account_id},
                params={"limit": PAGE_LIMIT, "page": page},
                token=token,
                transport=self._transport,
            )
            items = (res or {}).get("items") or []
            oldest = None
            for it in items:
                settled = parse_ts(it.get("settledAt"))
                if settled and (oldest is None or settled < oldest):
                    oldest = settled
                if floor is None or not settled or settled >= floor:
                    items_out.append(it)
            total_pages = int((res or {}).get("totalPages") or 1)
            if (
                not items
                or page >= total_pages
                or (floor and oldest is not None and oldest < floor)
            ):
                return items_out, True
            page += 1
        return items_out, False

    async def list_transactions(self, cursor: str | None):
        """cursor is the ISO time of the last completed walk (the watermark).

        First ever poll: nothing is credited and the watermark is set to now, so enabling the
        rail can never credit old traffic. BANK_DC_INBOUND_SINCE overrides that on purpose."""
        started = datetime.now(UTC)
        since = parse_ts(cursor) or parse_ts(settings.dc_inbound_since)
        if since is None:
            self.last_poll_stats = {"seen": 0, "foreign": 0, "malformed": 0, "complete": True}
            return [], started.isoformat()
        items, complete = await self._walk(settings.dc_account_id, None, since - OVERLAP)
        out: list[RailTx] = []
        n_foreign = n_bad = 0
        for it in items:
            move = exchange_move(it)
            if move is not None:
                out.append(move)  # the Exchange's own money: recorded, never credited to anyone
                continue
            try:
                amount = Decimal(str(it.get("amount")))
            except Exception:
                n_bad += 1
                continue
            if it.get("txnId") is None or not amount.is_finite():
                n_bad += 1
                continue
            if amount <= 0:
                continue  # outbound
            memo = str(it.get("memo") or it.get("message") or "")
            payer = undash(str(it["initiatorUuid"])) if it.get("initiatorUuid") else None
            if _foreign(memo, payer):
                n_foreign += 1
                continue  # another service's traffic on this firm: not ours to credit
            out.append(
                RailTx(
                    external_id=str(it["txnId"]),
                    amount=amount,
                    reference=memo or None,
                    payer=payer,
                    memo=memo,
                    raw=it,
                )
            )
        self.last_poll_stats = {
            "seen": len(items),
            "foreign": n_foreign,
            "malformed": n_bad,
            "complete": complete,
        }
        if not complete:
            # Hit the page cap with older history still unread: keep the watermark where it is so
            # the next poll covers it, and make noise (dedupe makes the re-read harmless).
            log.error(
                "dc feed walk hit MAX_PAGES=%s before the watermark; watermark held", MAX_PAGES
            )
            return list(reversed(out)), cursor or since.isoformat()
        return list(reversed(out)), started.isoformat()  # oldest first

    async def full_history(self) -> tuple[list[dict], bool]:
        """Every item in the deposit firm's history (for rails.exchange_opening)."""
        return await self._walk(settings.dc_account_id, None, None)

    async def payout_history(self, since: datetime | None) -> tuple[list[dict], bool]:
        """Outgoing items (our payouts, amount < 0) of the payout account, oldest first. These
        carry the balance notes; see app/services/notes.py."""
        token, account = _payout_creds()
        items, complete = await self._walk(account, token, since - OVERLAP if since else None)
        out = []
        for it in items:
            try:
                if Decimal(str(it.get("amount"))) < 0 and it.get("txnId") is not None:
                    out.append(it)
            except Exception:
                continue
        return list(reversed(out)), complete

    async def route(self, conn: AsyncConnection, tx: RailTx) -> str | None:
        """Where to credit an inbound payment (an account id), or None to park it.

        1. A payment that exactly matches a pending link challenge links its sender.
        2. An account number in the memo (people and businesses can be paid in-game).
        3. "Business payment: ALIAS -> FIRM" from a company a business registered as its alias,
           to that business's Operating account. The Exchange matches the FIRM side instead;
           in this feed the FIRM is always the bank's own firm, so the payer names the business.
        4. The sender's verified Minecraft account, to their checking account."""
        if tx.payer:
            await complete_link(
                conn, amount=tx.amount, payer=tx.payer, txn_id=tx.external_id, memo=tx.memo or ""
            )
        for m in ACCOUNT_NUMBER.finditer(tx.memo or ""):
            row = (
                await conn.execute(
                    text(
                        "SELECT account_id FROM accounts WHERE number=:n AND status='active' "
                        "AND owner_kind IN ('customer','org')"
                    ),
                    {"n": m.group(1)},
                )
            ).first()
            if row:
                return str(row[0])
        if m := BUSINESS_PAYMENT.match(tx.memo or ""):
            row = (
                await conn.execute(
                    text(
                        "SELECT a.account_id FROM orgs o JOIN accounts a ON a.owner_kind='org' "
                        "AND a.owner_id = CAST(o.org_id AS text) "
                        "WHERE LOWER(o.business_name) = LOWER(:p) AND a.kind='checking' "
                        "AND a.status='active' ORDER BY a.created_ts LIMIT 1"
                    ),
                    {"p": " ".join(m.group(1).split())},
                )
            ).first()
            if row:
                return str(row[0])
        if tx.payer:
            row = (
                await conn.execute(
                    text(
                        "SELECT a.account_id FROM minecraft_links l JOIN accounts a "
                        "ON a.owner_kind='customer' AND a.owner_id = CAST(l.customer_id AS text) "
                        "WHERE l.mc_uuid=:u AND a.kind='checking' AND a.status='active' "
                        "ORDER BY a.created_ts LIMIT 1"
                    ),
                    {"u": tx.payer},
                )
            ).first()
            if row:
                return str(row[0])
        return None

    async def withdraw(self, destination: str, amount: Decimal, idempotency_key: str, note: str):
        """destination is the customer's verified Minecraft UUID, or "firm:<alias>" for a
        business account, which pays that in-game firm."""
        token, from_account = _payout_creds()
        try:
            if destination.startswith(rails.FIRM_PREFIX):
                res = await call(
                    "transferToFirm",
                    body={
                        "fromAccountId": from_account,
                        "toFirm": destination[len(rails.FIRM_PREFIX) :],
                        "amount": str(amount),
                        "memo": note,
                    },
                    token=token,
                    idempotency_key=idempotency_key,
                    transport=self._transport,
                )
                return WithdrawResult(ok=True, rail_ref=str((res or {}).get("txnId") or ""))
            player = await call(
                "getAccountByPlayer",
                params={"uuid": dash_uuid(destination)},
                token=token,
                transport=self._transport,
            )
            to_uuid = (player or {}).get("playerUuid") or dash_uuid(destination)
            res = await call(
                "transferToPlayer",
                body={
                    "fromAccountId": from_account,
                    "toPlayerUuid": to_uuid,
                    "amount": str(amount),
                    "memo": note,
                },
                token=token,
                idempotency_key=idempotency_key,
                transport=self._transport,
            )
        except DcError as e:
            if e.code == "LOCAL_RATE_LIMITED":  # refused before any request: nothing moved
                return WithdrawResult(ok=False, retry_later=True, error=e.message)
            return WithdrawResult(
                ok=False, safe_to_reverse=safe_to_reverse(e), error=f"{e.code}: {e.message}"
            )
        return WithdrawResult(ok=True, rail_ref=str((res or {}).get("txnId") or ""))


# --- treasury view (read-only balances) ----------------------------------------------------

SNAPSHOT_TTL = 60  # seconds; watched-firm reads share the 100/min getBalance budget
_snapshot: tuple[float, dict] | None = None


def watch_firms() -> list[tuple[str, str, str]]:
    """BANK_DC_WATCH_FIRMS="Name:accountId:token,..." as (name, account_id, token). Malformed
    entries are skipped (and logged without the entry, which may hold a token). These tokens
    are only ever used to read a balance, never for payouts, and never leave this module."""
    out = []
    for i, entry in enumerate(settings.dc_watch_firms.split(",")):
        entry = entry.strip()
        if not entry:
            continue
        parts = [p.strip() for p in entry.split(":", 2)]
        if len(parts) != 3 or not all(parts):
            log.warning("BANK_DC_WATCH_FIRMS entry %d is malformed; skipped", i + 1)
            continue
        out.append((parts[0], parts[1], parts[2]))
    return out


async def firm_balance(
    account_id: str, token: str, transport: httpx.AsyncBaseTransport | None = None
) -> Decimal:
    r = await call(
        "getBalance", path_params={"accountId": account_id}, token=token, transport=transport
    )
    return Decimal(str((r or {})["balance"]))


async def _balance_or_error(account_id: str, token: str, transport) -> dict:
    try:
        return {"balance": str(await firm_balance(account_id, token, transport))}
    except DcError as e:
        return {"error": e.code}
    except Exception as e:  # malformed reply: report the kind, never the token
        return {"error": type(e).__name__}


async def treasury_snapshot(transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """DC-side balances for the admin treasury view, cached for SNAPSHOT_TTL seconds:
    {"deposit": {balance|error} | None, "payout": {balance|error} | None (only for a separate
    payout firm), "watched": [{name, account_id, balance|error}] | {"configured": False}}.
    Never raises; a failed read is an error string."""
    global _snapshot
    now = time.monotonic()
    if _snapshot and now - _snapshot[0] < SNAPSHOT_TTL:
        return copy.deepcopy(_snapshot[1])
    if transport is None and rails._REGISTRY.get("dc_treasury") is not None:
        transport = getattr(rails._REGISTRY["dc_treasury"], "_transport", None)
    out: dict = {"deposit": None, "payout": None}
    if "dc_treasury" in rails.enabled_rails():  # not while the dev-login guard keeps it off
        out["deposit"] = await _balance_or_error(
            settings.dc_account_id, settings.dc_token, transport
        )
        token, account = _payout_creds()
        if account != settings.dc_account_id:
            out["payout"] = await _balance_or_error(account, token, transport)
    firms = watch_firms()
    if not settings.dc_watch_firms.strip():
        out["watched"] = {"configured": False}
    else:
        out["watched"] = [
            {"name": name, "account_id": acct, **await _balance_or_error(acct, tok, transport)}
            for name, acct, tok in firms
        ]
    _snapshot = (now, out)
    return copy.deepcopy(out)


def clear_snapshot() -> None:
    global _snapshot
    _snapshot = None


def register_if_configured() -> bool:
    if not configured():
        return False
    if settings.dev_login and not settings.dc_allow_with_dev_login:
        # Prototype login lets anyone who reaches the site sign in as anyone, admin included.
        # Real money must not sit behind that.
        log.error("BANK_DC_* is set but BANK_DEV_LOGIN is on: DC Treasury stays DISABLED")
        return False
    rails.register(DcTreasuryRail())
    return True


# --- Minecraft identity link ---------------------------------------------------------------


async def unlink(conn: AsyncConnection, customer) -> None:
    """Runs only after a step-up code (purpose minecraft_unlink) was confirmed."""
    await conn.execute(
        text("DELETE FROM minecraft_links WHERE customer_id=:c"), {"c": customer.customer_id}
    )
    await audit(
        conn, actor_kind="customer", actor_id=str(customer.customer_id), action="minecraft.unlinked"
    )


MC_NAME = re.compile(r"^[A-Za-z0-9_]{3,16}$")


async def username_of(mc_uuid: str) -> str | None:
    """The Minecraft account's current name from Mojang, or None if it cannot be learned."""
    try:
        async with httpx.AsyncClient(timeout=8) as http:
            r = await http.get(
                f"{settings.mojang_api_base}/session/minecraft/profile/{undash(mc_uuid)}"
            )
    except httpx.HTTPError as e:
        log.warning("mojang lookup failed for %s: %s", mc_uuid, e)
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json().get("name")
    except ValueError:
        return None


async def start_link(conn: AsyncConnection, customer, mc_username: str) -> dict:
    """Issue a payment challenge: pay this exact amount in-game, from `mc_username`, to prove the
    Minecraft account. Naming the account up front means a payment of the right amount from
    anyone else cannot complete it."""
    from app.services.accounts import require_discord

    require_discord(customer, "link a Minecraft account")
    mc_username = mc_username.strip()
    if not MC_NAME.fullmatch(mc_username):
        raise HTTPException(400, "enter your Minecraft username (3-16 letters, digits or _)")
    if (
        await conn.execute(
            text("SELECT 1 FROM minecraft_links WHERE customer_id=:c"), {"c": customer.customer_id}
        )
    ).first():
        raise HTTPException(409, "already linked; unlink first")
    await conn.execute(
        text(
            "UPDATE minecraft_link_challenges SET status='expired' "
            "WHERE status='pending' AND expires_ts < now()"
        )
    )
    pending = (
        await conn.execute(
            text(
                "SELECT amount, expires_ts, mc_username FROM minecraft_link_challenges "
                "WHERE customer_id=:c AND status='pending'"
            ),
            {"c": customer.customer_id},
        )
    ).first()
    if pending and (pending[2] or "").lower() == mc_username.lower():
        return _challenge(pending[0], pending[1], pending[2])
    if pending:  # a different name: retire the old challenge, a payment must match the new one
        await conn.execute(
            text(
                "UPDATE minecraft_link_challenges SET status='replaced' "
                "WHERE customer_id=:c AND status='pending'"
            ),
            {"c": customer.customer_id},
        )
    expires = datetime.now(UTC) + CHALLENGE_TTL
    for _ in range(25):
        amount = (Decimal(random.randint(100, 9999)) / 100).quantize(Decimal("0.01"))
        row = (
            await conn.execute(
                text(
                    "INSERT INTO minecraft_link_challenges (customer_id, amount, expires_ts, "
                    "mc_username) VALUES (:c,:a,:e,:n) ON CONFLICT DO NOTHING RETURNING amount"
                ),
                {"c": customer.customer_id, "a": amount, "e": expires, "n": mc_username},
            )
        ).first()
        if row:
            return _challenge(amount, expires, mc_username)
    raise HTTPException(503, "no free challenge amount, try again shortly")


def deposit_info() -> dict:
    """What a customer needs to pay in from the game: `/db pay into <pay_to> <amount>`."""
    return {"pay_to": settings.dc_firm_name or None}


def _challenge(amount: Decimal, expires: datetime, mc_username: str | None = None) -> dict:
    return {
        "amount": f"{amount:.2f}",
        "expires": expires.isoformat(),
        "username": mc_username,
        "pay_to": settings.dc_firm_name or "the bank's DC Treasury firm",
        "instructions": f"Pay exactly this amount from the Minecraft account {mc_username}. "
        "The payment is credited to your checking account once it is recognised.",
    }


def memo_payer_name(memo: str) -> str | None:
    if "->" in memo:  # "Business payment: NAME -> FIRM"
        return memo.split("->", 1)[0].split(":")[-1].strip()[:32] or None
    return None


async def complete_link(
    conn: AsyncConnection, *, amount: Decimal, payer: str, txn_id: str, memo: str
) -> bool:
    row = (
        await conn.execute(
            text(
                "SELECT challenge_id, customer_id, mc_username FROM minecraft_link_challenges "
                "WHERE status='pending' AND amount=:a AND expires_ts > now() FOR UPDATE"
            ),
            {"a": amount.quantize(Decimal("0.01"))},
        )
    ).first()
    if row is None:
        return False
    # The payer must be the account the customer named. Mojang says who owns the paying uuid;
    # the memo's "NAME -> FIRM" is a fallback only when Mojang cannot be reached.
    expected = (row[2] or "").lower()
    name = await username_of(payer)
    if name is None:
        name = memo_payer_name(memo)
    if not expected or not name or name.lower() != expected:
        log.warning(
            "link payment %s from %s (%s) does not match the challenge's account %r",
            txn_id,
            payer,
            name,
            row[2],
        )
        return False  # challenge stays pending for the right payer; this payment is parked
    taken = (
        await conn.execute(text("SELECT 1 FROM minecraft_links WHERE mc_uuid=:u"), {"u": payer})
    ).first()
    if taken:  # that Minecraft account already belongs to someone: refuse, do not move it
        await conn.execute(
            text(
                "UPDATE minecraft_link_challenges SET status='conflict', "
                "matched_txn=:t WHERE challenge_id=:c"
            ),
            {"t": txn_id, "c": row[0]},
        )
        return False
    await conn.execute(
        text(
            "INSERT INTO minecraft_links (customer_id, mc_uuid, mc_username, matched_txn) "
            "VALUES (:c,:u,:n,:t)"
        ),
        {"c": row[1], "u": payer, "n": name, "t": txn_id},
    )
    await conn.execute(
        text(
            "UPDATE minecraft_link_challenges SET status='done', matched_txn=:t "
            "WHERE challenge_id=:c"
        ),
        {"t": txn_id, "c": row[0]},
    )
    await audit(
        conn,
        actor_kind="system",
        actor_id=None,
        action="minecraft.linked",
        target=str(row[1]),
        detail={"uuid": payer, "txn": txn_id},
    )
    return True


async def linked_uuid(conn: AsyncConnection, customer_id: UUID) -> tuple[str, datetime] | None:
    row = (
        await conn.execute(
            text("SELECT mc_uuid, verified_ts FROM minecraft_links WHERE customer_id=:c"),
            {"c": customer_id},
        )
    ).first()
    return (row[0], row[1]) if row else None
