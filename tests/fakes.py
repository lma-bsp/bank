"""Test doubles shared by conftest and tests. (Not in conftest itself: pytest imports conftest
under a different module name than `tests.conftest`, which would give two separate outboxes.)"""

import re
import secrets

# Every Discord DM the code under test sends: (discord_id, content). Nothing reaches Discord.
DMS: list[tuple[str, str]] = []


def dm_code(discord_id: str) -> str:
    """The code in the latest DM to this user."""
    content = next(c for d, c in reversed(DMS) if d == discord_id)
    return re.search(r"`(\d{6})`", content).group(1)


class FakeExchange:
    """The Exchange's partner API for BANK. (/api/v1/partner/bank/*) on an httpx.MockTransport.

    Every request's X-Bank-* signature is checked the way the Exchange checks it (a bad one is a
    401), so the tests also pin the signing contract in app/services/exchange_client.py.
    `calls` records (METHOD, route, body); `fail[(METHOD, route_prefix)]` is a list of statuses to
    answer, one per call, before behaving normally (e.g. [503] = one ambiguous failure).
    `lost_reply[(METHOD, route_prefix)]` is the same, but the request IS handled first and only
    the answer is lost (a timed-out call that happened).

    Like the real Exchange (partner_bank.py): amounts with more than 2 decimals are a 422
    (`_money`), bind and PUT obligations nest the margin state under `margin`, and a link is
    not revoked while a consent on it is affirmed or bound (409 consent_bound)."""

    BASE = "/api/v1/partner/bank"

    def __init__(self, secret: str):
        self.secret = secret
        self.calls: list[tuple[str, str, dict]] = []
        self.fail: dict[tuple[str, str], list] = {}
        self.lost_reply: dict[tuple[str, str], list] = {}
        self.users: dict[str, dict] = {}  # discord_id -> {"exchange_account_id": ...}
        self.links: dict[str, dict] = {}
        self.withdrawals: dict[str, dict] = {}  # pull_id -> {"withdrawal_id", "status"}
        self.consents: dict[str, str] = {}  # consent_id -> Exchange status
        self.consent_links: dict[str, str] = {}  # consent_id -> link_id
        self.obligations: dict[str, dict] = {}  # loan_id -> last body (+ seq)
        self.valuation = {"eligible_collateral": "10000", "holdings": [], "existing_debt": "0"}
        self.stale: str | None = None  # a symbol whose mark is stale
        self.margin = {"margin_ratio": "0.9", "margin_call": None}

    def transport(self):
        import httpx

        return httpx.MockTransport(self.handle)

    def _verify(self, request) -> bool:
        import hashlib
        import hmac

        h = request.headers
        payload = request.url.query if request.method == "GET" else request.content
        msg = (
            f"{h.get('x-bank-timestamp')}\n{h.get('x-bank-nonce')}\n{request.method}\n"
            f"{request.url.path}\n{hashlib.sha256(payload).hexdigest()}"
        )
        good = hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        return bool(h.get("x-bank-client")) and hmac.compare_digest(
            good, h.get("x-bank-signature", "")
        )

    def handle(self, request):
        import json

        import httpx

        def out(status, body):
            return httpx.Response(status, json=body)

        if not self._verify(request):
            return out(401, {"detail": "bad signature"})
        route = request.url.path.removeprefix(self.BASE)
        body = json.loads(request.content) if request.content else {}
        m = request.method
        self.calls.append((m, route, body))
        for (fm, prefix), queue in self.fail.items():
            if fm == m and route.startswith(prefix) and queue:
                return out(queue.pop(0), {"detail": "injected failure"})
        for field in ("amount", "principal", "outstanding", "max_obligation"):
            if field in body and not self._money(body[field]):
                return out(422, {"detail": f"{field} has more than 2 decimals"})
        resp = self._route(m, route, body, out)
        for (fm, prefix), queue in self.lost_reply.items():
            if fm == m and route.startswith(prefix) and queue:
                return out(queue.pop(0), {"detail": "answer lost"})
        return resp

    @staticmethod
    def _money(v) -> bool:
        from decimal import Decimal, InvalidOperation

        try:
            d = Decimal(str(v))
        except InvalidOperation:
            return False
        return d.is_finite() and d >= 0 and d == d.quantize(Decimal("0.01"))

    def _route(self, m, route, body, out):
        parts = route.strip("/").split("/")
        if (m, route) == ("POST", "/links/resolve"):
            u = self.users.get(body["discord_id"])
            return out(200, u) if u else out(404, {"detail": "no such user"})
        if (m, route) == ("POST", "/links"):
            u = self.users.get(body["discord_id"])
            if not u:
                return out(409, {"detail": "discord_mismatch"})
            self.links[body["link_id"]] = body
            return out(200, {"link_id": body["link_id"], "status": "active"})
        if m == "POST" and parts[0] == "links" and parts[-1] == "revoke":
            pinned = [
                c
                for c, link in self.consent_links.items()
                if link == parts[1] and self.consents.get(c) in ("affirmed", "bound")
            ]
            if pinned:
                return out(409, {"detail": "consent_bound"})
            return out(200, {"link_id": parts[1], "status": "revoked"})
        if (m, route) == ("POST", "/withdrawals"):
            w = self.withdrawals.setdefault(
                body["pull_id"],
                {
                    "withdrawal_id": "wr" + secrets.token_hex(6),
                    "status": "pending",
                    "amount": body["amount"],
                    "fee": "0.00",
                    "net_amount": body["amount"],
                },
            )
            return out(200, w)
        if m == "GET" and parts[0] == "withdrawals":
            w = next((w for w in self.withdrawals.values() if w["withdrawal_id"] == parts[1]), None)
            return out(200, w) if w else out(404, {"detail": "not found"})
        if (m, route) == ("POST", "/consents"):
            self.consents.setdefault(body["consent_id"], "pending_exchange")
            self.consent_links.setdefault(body["consent_id"], body["link_id"])
            return out(200, {"consent_id": body["consent_id"], "status": "pending_exchange"})
        if parts[0] == "consents" and len(parts) >= 2:
            cid = parts[1]
            if cid not in self.consents:
                return out(404, {"detail": "consent not found"})
            if m == "GET" and len(parts) == 2:
                return out(200, {"consent_id": cid, "status": self.consents[cid]})
            if m == "POST" and parts[2] == "revoke":
                if self.consents[cid] in ("bound", "released"):
                    return out(409, {"detail": "consent is bound to a loan"})
                self.consents[cid] = "revoked"
                return out(200, {"status": "revoked"})
            if m == "GET" and parts[2] == "valuation":
                if self.consents[cid] not in ("affirmed", "bound"):
                    return out(409, {"detail": "consent_not_affirmed"})
                if self.stale:
                    return out(409, {"detail": f"stale_mark:{self.stale}"})
                return out(200, dict(self.valuation))
            if m == "POST" and parts[2] == "bind":
                if self.consents[cid] != "affirmed":
                    return out(409, {"detail": "consent_not_affirmed"})
                self.consents[cid] = "bound"
                self.obligations[body["loan_id"]] = {**body, "as_of_seq": 0}
                return out(
                    200,
                    {"consent_id": cid, "obligation": body, "margin": dict(self.margin)},
                )
        if parts[0] == "obligations":
            loan = parts[1]
            if m == "PUT":
                prev = self.obligations.get(loan, {"as_of_seq": 0})
                if body["as_of_seq"] <= prev["as_of_seq"]:
                    return out(409, {"detail": "stale_seq"})
                self.obligations[loan] = {**prev, **body}
                return out(200, {"loan_id": loan, **body, "margin": dict(self.margin)})
            if m == "POST" and parts[-1] == "close":
                if loan not in self.obligations:
                    return out(404, {"detail": "no such obligation"})
                self.obligations[loan]["closed"] = body.get("reason")
                return out(200, {"status": "closed"})
        return out(404, {"detail": f"no route {m} {route}"})
