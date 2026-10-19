"""Discord login with a DM'd 2FA code, the Exchange's flow. Discord itself is faked."""

import secrets
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import text

from app.config import settings
from app.main import app
from app.services import discord
from tests.fakes import DMS, dm_code


@pytest.fixture
def discord_user(monkeypatch):
    monkeypatch.setattr(settings, "discord_client_id", "cid")
    user = {"id": str(secrets.randbelow(10**18)), "username": f"d_{secrets.token_hex(3)}"}

    async def exchange_identity(code):
        return dict(user) if code == "good" else None

    monkeypatch.setattr(discord, "exchange_identity", exchange_identity)
    return user


def browser() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": "http://test"},
    )


def fragment(r: httpx.Response) -> dict:
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    assert loc.startswith("/accounts#")
    return {k: v[0] for k, v in parse_qs(urlparse(loc).fragment).items()}


async def start(http: httpx.AsyncClient, code: str = "good") -> dict:
    r = await http.get("/auth/discord/login")
    assert r.status_code == 307
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["scope"] == ["identify"] and q["redirect_uri"] == ["http://test/auth/discord/callback"]
    return fragment(
        await http.get("/auth/discord/callback", params={"code": code, "state": q["state"][0]})
    )


async def test_login_needs_the_dm_code_before_any_session(discord_user):
    async with browser() as http:
        f = await start(http)
        assert "2fa" in f and f["expires_in"] == "300"
        assert DMS[-1][0] == discord_user["id"] and "login code" in DMS[-1][1]
        assert (await http.get("/auth/me")).status_code == 401  # no session yet
        wrong = "000000" if dm_code(discord_user["id"]) != "000000" else "111111"
        r = await http.post("/auth/2fa/verify", json={"challenge_id": f["2fa"], "code": wrong})
        assert r.status_code == 401 and r.json()["detail"] == "bad_code"
        assert (await http.get("/auth/me")).status_code == 401
        r = await http.post(
            "/auth/2fa/verify",
            json={"challenge_id": f["2fa"], "code": dm_code(discord_user["id"])},
        )
        assert r.status_code == 200, r.text
        me = (await http.get("/auth/me")).json()
        assert me["handle"].startswith("d_") and me["discord"] is True
        # single use
        r = await http.post(
            "/auth/2fa/verify",
            json={"challenge_id": f["2fa"], "code": dm_code(discord_user["id"])},
        )
        assert r.status_code == 410 and r.json()["detail"] == "already_used"


async def test_second_login_reuses_the_customer(discord_user):
    handles = []
    for _ in range(2):
        async with browser() as http:
            f = await start(http)
            await http.post(
                "/auth/2fa/verify",
                json={"challenge_id": f["2fa"], "code": dm_code(discord_user["id"])},
            )
            handles.append((await http.get("/auth/me")).json()["handle"])
    assert handles[0] == handles[1]


async def test_oauth_state_is_single_use_and_bound_to_the_browser(discord_user):
    async with browser() as http, browser() as other:
        r = await http.get("/auth/discord/login")
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        # a different browser cannot complete it
        r = await other.get("/auth/discord/callback", params={"code": "good", "state": state})
        assert fragment(r) == {"login_error": "bad_state"}
        # and it was spent by that attempt
        r = await http.get("/auth/discord/callback", params={"code": "good", "state": state})
        assert fragment(r) == {"login_error": "bad_state"}


async def test_discord_errors_come_back_as_login_errors(discord_user):
    async with browser() as http:
        assert await start(http, code="bad") == {"login_error": "discord_failed"}
        r = await http.get("/auth/discord/callback", params={"error": "access_denied"})
        assert fragment(r) == {"login_error": "discord_denied"}


@pytest.mark.parametrize(
    "delivery,error",
    [(discord.BLOCKED, "twofa_dm_blocked"), (discord.BOT_DOWN, "twofa_bot_unavailable")],
)
async def test_undeliverable_code_fails_closed(discord_user, monkeypatch, engine, delivery, error):
    async def send_dm(discord_id, content):
        return delivery

    monkeypatch.setattr(discord, "send_dm", send_dm)
    async with browser() as http:
        assert await start(http) == {"login_error": error}
    async with engine.connect() as conn:
        n = (
            await conn.execute(
                text("SELECT count(*) FROM twofa_challenges WHERE discord_id = :d"),
                {"d": discord_user["id"]},
            )
        ).scalar_one()
    assert n == 0


async def test_login_code_cannot_approve_a_payment(discord_user, new_client, fund):
    async with browser() as http:
        f = await start(http)
        r = await http.post(
            "/api/step-up/confirm",
            json={"challenge_id": f["2fa"], "code": dm_code(discord_user["id"])},
        )
        assert r.status_code == 401  # not signed in at all
        await http.post(
            "/auth/2fa/verify",
            json={"challenge_id": f["2fa"], "code": dm_code(discord_user["id"])},
        )
        # a second login challenge, presented as a step-up, is unknown there
        f2 = await start(http)
        r = await http.post(
            "/api/step-up/confirm",
            json={"challenge_id": f2["2fa"], "code": dm_code(discord_user["id"])},
        )
        assert r.status_code == 410 and r.json()["detail"] == "unknown"


async def test_resend_is_limited_to_three_codes_per_ten_minutes(discord_user):
    async with browser() as http:
        cid = (await start(http))["2fa"]
        for _ in range(2):
            r = await http.post("/auth/2fa/resend", json={"challenge_id": cid})
            assert r.status_code == 200, r.text
            cid = r.json()["challenge_id"]
        r = await http.post("/auth/2fa/resend", json={"challenge_id": cid})
        assert r.status_code == 429 and r.json()["detail"] == "resend_rate_limit"
        # the latest code still works
        r = await http.post(
            "/auth/2fa/verify", json={"challenge_id": cid, "code": dm_code(discord_user["id"])}
        )
        assert r.status_code == 200


async def test_blacklist_role_blocks_login_and_ends_sessions(discord_user, monkeypatch):
    monkeypatch.setattr(settings, "discord_guild_id", "g")
    monkeypatch.setattr(settings, "discord_blacklist_role_id", "bad")
    roles: list[str] = []

    async def member_roles(discord_id, *, fresh=False):
        return list(roles)

    monkeypatch.setattr(discord, "member_roles", member_roles)
    async with browser() as http:
        f = await start(http)
        await http.post(
            "/auth/2fa/verify",
            json={"challenge_id": f["2fa"], "code": dm_code(discord_user["id"])},
        )
        assert (await http.get("/auth/me")).status_code == 200
        roles.append("bad")
        r = await http.get("/auth/me")
        assert r.status_code == 403 and r.json()["detail"] == "blacklisted"
        roles.clear()
        assert (await http.get("/auth/me")).status_code == 401  # the session was deleted
        roles.append("bad")
        assert await start(http) == {"login_error": "blacklisted"}


async def test_blacklist_check_fails_closed_at_login(discord_user, monkeypatch):
    monkeypatch.setattr(settings, "discord_guild_id", "g")
    monkeypatch.setattr(settings, "discord_blacklist_role_id", "bad")

    async def member_roles(discord_id, *, fresh=False):
        return None

    monkeypatch.setattr(discord, "member_roles", member_roles)
    async with browser() as http:
        assert await start(http) == {"login_error": "twofa_bot_unavailable"}


async def test_unverified_session_row_does_not_authenticate(new_client, engine):
    from app.auth import COOKIE
    from app.security import new_token, sha256_hex

    c = await new_client("half")
    tok = new_token()
    async with engine.begin() as conn:
        cid = (
            await conn.execute(
                text("SELECT customer_id FROM customers WHERE handle = :h"),
                {"h": c.me["handle"]},
            )
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO sessions (token_hash, customer_id, expires_ts) "
                "VALUES (:h, :c, now() + interval '1 hour')"
            ),
            {"h": sha256_hex(tok), "c": cid},
        )
    async with browser() as http:
        http.cookies.set(COOKIE, tok)
        assert (await http.get("/auth/me")).status_code == 401
