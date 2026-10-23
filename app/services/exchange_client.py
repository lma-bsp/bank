"""Signed client for the Exchange's partner API for BANK. (BANK. -> Exchange).

Base path /api/v1/partner/bank on settings.exchange_api_url. Every request carries:

    X-Bank-Client     settings.exchange_client_id
    X-Bank-Timestamp  unix seconds
    X-Bank-Nonce      a fresh uuid4 (the Exchange refuses a nonce it has seen)
    X-Bank-Signature  hex HMAC-SHA256(settings.exchange_secret, message), where
                      message = f"{ts}\\n{nonce}\\n{METHOD}\\n{path}\\n{sha256_hex(payload)}"

`path` is the URL path as sent, without the query (e.g. /api/v1/partner/bank/links). `payload`
is the exact body bytes for requests with a body (compact JSON), or the raw query string for
GETs (b"" when there is none). The Exchange allows +-300 s of clock skew and fails closed (503)
without a secret.

Outcomes follow the rails rule: a 4xx is definitive (the Exchange refused, nothing happened),
a network error or 5xx is ambiguous (it may have happened) and goes to the outbox to be retried
with the same body (exchange_link.enqueue)."""

import hashlib
import hmac
import json
import time
import uuid
from decimal import ROUND_CEILING, Decimal
from urllib.parse import urlsplit

import httpx

from app.config import settings

BASE_PATH = "/api/v1/partner/bank"
TIMEOUT = 10.0
# Tests swap in an httpx.MockTransport (tests/fakes.py FakeExchange).
transport: httpx.AsyncBaseTransport | None = None


CENT = Decimal("0.01")


def amount(v, *, debt: bool = False) -> str:
    """Every amount BANK. sends to the Exchange, as it takes them: at most 2 decimals (its _money
    answers 422 otherwise). Debt (an obligation's principal or outstanding) is rounded UP to the
    cent so the Exchange never understates what is owed; any other amount must already be whole
    cents (ValueError otherwise)."""
    d = Decimal(str(v))
    if debt:
        return str(d.quantize(CENT, rounding=ROUND_CEILING))
    if d != d.quantize(CENT):
        raise ValueError(f"{d} has more than 2 decimals; the Exchange takes whole cents")
    return str(d.quantize(CENT))


class ExchangeError(Exception):
    """status_code None = network error or not configured. definitive = the Exchange answered
    with a 4xx, so the request provably did nothing."""

    def __init__(self, detail: str, status_code: int | None = None):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code

    @property
    def definitive(self) -> bool:
        return self.status_code is not None and 400 <= self.status_code < 500


def configured() -> bool:
    return bool(settings.exchange_api_url and settings.exchange_secret)


def public_url() -> str:
    return (settings.exchange_public_url or settings.exchange_api_url).rstrip("/")


def sign(secret: str, ts: str, nonce: str, method: str, path: str, payload: bytes) -> str:
    msg = f"{ts}\n{nonce}\n{method.upper()}\n{path}\n{hashlib.sha256(payload).hexdigest()}"
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def body_bytes(body) -> bytes:
    return json.dumps(body, separators=(",", ":"), default=str).encode()


async def request(method: str, path: str, *, body=None, query: str = "") -> dict:
    """`path` is relative to BASE_PATH, e.g. "/links". Returns the JSON answer or raises
    ExchangeError."""
    if not configured():
        raise ExchangeError("the Exchange link is not configured", None)
    method = method.upper()
    url = settings.exchange_api_url.rstrip("/") + BASE_PATH + path
    full_path = urlsplit(url).path
    content = b"" if method == "GET" else body_bytes(body if body is not None else {})
    ts, nonce = str(int(time.time())), str(uuid.uuid4())
    headers = {
        "x-bank-client": settings.exchange_client_id,
        "x-bank-timestamp": ts,
        "x-bank-nonce": nonce,
        "x-bank-signature": sign(
            settings.exchange_secret,
            ts,
            nonce,
            method,
            full_path,
            query.encode() if method == "GET" else content,
        ),
    }
    if method != "GET":
        headers["content-type"] = "application/json"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as http:
            r = await http.request(
                method,
                url + (f"?{query}" if query else ""),
                content=content or None,
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ExchangeError(f"network error: {type(e).__name__}", None) from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise ExchangeError(str(detail)[:300], r.status_code)
    try:
        return r.json()
    except ValueError:
        return {}
