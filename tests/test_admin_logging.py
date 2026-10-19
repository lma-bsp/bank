"""Activity logging: security failures that survive the request's rollback, throttled rows,
rail_events for polls and payouts, and the audit viewer's filters and paging.

The database is shared and never reset: rows are found by a unique address (X-Forwarded-For
from the trusted 127.0.0.1 peer), a unique target, or a fresh customer/withdrawal id."""

import csv
import io
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app import db
from app.main import app
from app.security import sign_body
from app.services import audit as audit_mod
from app.services import discord, rails
from app.services.audit import audit, audit_detached
from tests.conftest import Client
from tests.fakes import dm_code
from tests.test_admin_views import audit_rows, discord_admin, unique_ip
from tests.test_core_flow import link_discord
from tests.test_dc_treasury import fake, linked_client, poll, uuid32  # noqa: F401
from tests.test_rails import make_partner


def anon(ip: str | None = None) -> httpx.AsyncClient:
    headers = {"origin": "http://test"}
    if ip:
        headers["x-forwarded-for"] = ip
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    )


async def max_event_id(engine) -> int:
    async with engine.connect() as c:
        return (
            await c.execute(text("SELECT COALESCE(max(event_id), 0) FROM rail_events"))
        ).scalar()


async def events_after(engine, after: int, **where) -> list[dict]:
    conds = ["event_id > :after"] + [f"{k} = :{k}" for k in where]
    async with engine.connect() as c:
        rows = (
            await c.execute(
                text(
                    "SELECT event_id, rail, kind, ok, ref, amount, detail FROM rail_events "
                    f"WHERE {' AND '.join(conds)} ORDER BY event_id"
                ),
                {"after": after, **where},
            )
        ).all()
    keys = ("event_id", "rail", "kind", "ok", "ref", "amount", "detail")
    return [dict(zip(keys, r, strict=True)) for r in rows]


# --- two-factor failures --------------------------------------------------------------------


async def test_bad_codes_and_lockout_are_logged_despite_the_rollback(new_client, engine):
    boss = await discord_admin(new_client, engine)
    ip = unique_ip()
    boss.http.headers["x-forwarded-for"] = ip
    r = await boss.post("/admin/view-unlock")
    assert r.status_code == 202, r.text
    cid = r.json()["challenge_id"]
    wrong = "111111" if dm_code(boss.discord_id) != "111111" else "222222"
    hdr = {"x-step-up-challenge": cid, "x-step-up-code": wrong}
    for i in range(5):
        r = await boss.post("/admin/view-unlock", headers=hdr)
        assert r.status_code == (429 if i == 4 else 401), r.text
    rows = [x for x in await audit_rows(engine, ip=ip) if x["action"].startswith("sec.")]
    assert [x["action"] for x in rows] == ["sec.bad_code"] * 4 + ["sec.code_locked"]
    assert all(x["target"] == boss.me["customer_id"] for x in rows)
    assert all(x["actor_id"] == boss.me["customer_id"] for x in rows)
    assert [x["detail"]["attempts"] for x in rows] == [1, 2, 3, 4, 5]
    assert rows[0]["detail"]["purpose"] == "admin_action"
    assert wrong not in json.dumps([x["detail"] for x in rows])  # the guess is not logged
    # and the session was never unlocked
    assert (await boss.get("/admin/view-unlock")).json()["unlocked"] is False


async def test_bad_step_up_code_on_confirm_is_logged(new_client, fund, engine):
    a, b = await new_client("bc"), await new_client("bd")
    await fund(a, 2000)
    await link_discord(a)
    await a.refresh()
    ip = unique_ip()
    a.http.headers["x-forwarded-for"] = ip
    r = await a.post(
        "/api/transfers",
        json={"from_account": a.checking, "to": "@" + b.me["handle"], "amount": "700"},
    )
    assert r.status_code == 202
    wrong = "333333" if dm_code(a.discord_id) != "333333" else "444444"
    r = await a.post(
        "/api/step-up/confirm", json={"challenge_id": r.json()["challenge_id"], "code": wrong}
    )
    assert r.status_code == 401
    rows = await audit_rows(engine, action="sec.bad_code", ip=ip)
    assert len(rows) == 1 and rows[0]["target"] == a.me["customer_id"]
    assert rows[0]["detail"]["purpose"] != "login"


async def test_code_for_another_action_is_refused_and_logged(new_client, engine):
    boss = await discord_admin(new_client, engine)
    ip = unique_ip()
    boss.http.headers["x-forwarded-for"] = ip
    cid = (await boss.post("/admin/view-unlock")).json()["challenge_id"]
    code = dm_code(boss.discord_id)
    jid = "00000000-0000-0000-0000-" + secrets.token_hex(6)
    r = await boss.post(
        f"/admin/journals/{jid}/reverse",
        headers={"x-step-up-challenge": cid, "x-step-up-code": code},
    )
    assert r.status_code == 403, r.text
    rows = await audit_rows(engine, action="sec.step_up_refused", ip=ip)
    assert len(rows) == 1
    assert rows[0]["actor_id"] == boss.me["customer_id"]
    assert rows[0]["detail"] == {"method": "POST", "path": f"/admin/journals/{jid}/reverse"}
    # the refusal rolled back with the request: the code still works for what it was issued for
    r = await boss.post(
        "/admin/view-unlock", headers={"x-step-up-challenge": cid, "x-step-up-code": code}
    )
    assert r.status_code == 200, r.text


# --- rate limits ----------------------------------------------------------------------------


async def test_rate_limit_writes_one_throttled_row_without_the_card_number(engine):
    ip = unique_ip()
    pan = "4" + "".join(secrets.choice("0123456789") for _ in range(15))
    body = {"card_number": pan, "cvv": "123", "exp_month": 1, "exp_year": 2030}
    codes = []
    try:
        async with anon(ip) as http:
            for _ in range(13):  # pan: bucket allows 10 per 5 minutes
                r = await http.post(f"/api/checkouts/{secrets.token_hex(8)}/card", json=body)
                codes.append(r.status_code)
                if r.status_code == 429:
                    assert r.json() == {"detail": "rate limited"}
    finally:
        audit_mod._recent.pop(f"rl:pan:{ip}", None)
    assert codes.count(429) == 3, codes
    rows = await audit_rows(engine, action="sec.rate_limited", ip=ip)
    assert len(rows) == 1, rows  # throttled: one row for the burst
    assert rows[0]["target"] == "pan"
    assert rows[0]["actor_kind"] == "anonymous"
    dumped = json.dumps(rows[0], default=str)
    assert pan not in dumped and pan[-4:] not in dumped


# --- access and sessions --------------------------------------------------------------------


async def test_admin_denied_is_logged_once_per_minute(new_client, engine):
    user = await new_client("nosy")
    ip = unique_ip()
    user.http.headers["x-forwarded-for"] = ip
    key = f"admin_denied:{user.me['customer_id']}"
    try:
        assert (await user.get("/admin/accounts")).status_code == 403
        assert (await user.get("/admin/treasury")).status_code == 403
    finally:
        audit_mod._recent.pop(key, None)
    rows = await audit_rows(engine, action="sec.admin_denied", actor_id=user.me["customer_id"])
    assert len(rows) == 1
    assert rows[0]["detail"] == {"path": "/admin/accounts"} and rows[0]["ip"] == ip


async def test_session_stores_ip_and_logout_is_logged(engine):
    ip = unique_ip()
    c = Client("ipc_" + secrets.token_hex(4))
    c.http.headers["x-forwarded-for"] = ip
    c.http.headers["user-agent"] = "logging-test/1"
    try:
        await c.start()
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT ip_address, user_agent FROM sessions "
                        "WHERE customer_id = CAST(:c AS uuid)"
                    ),
                    {"c": c.me["customer_id"]},
                )
            ).all()
        assert rows == [(ip, "logging-test/1")]
        assert (await c.post("/auth/logout")).status_code == 200
        assert (await c.get("/auth/me")).status_code == 401
    finally:
        await c.http.aclose()
    rows = await audit_rows(engine, action="logout", actor_id=c.me["customer_id"])
    assert len(rows) == 1 and rows[0]["ip"] == ip and rows[0]["user_agent"] == "logging-test/1"


async def test_failed_login_and_blacklist_are_logged(new_client, engine, monkeypatch):
    ip = unique_ip()
    async with anon(ip) as http:
        r = await http.get("/auth/discord/callback", params={"error": "access_denied"})
        assert r.status_code in (302, 303, 307)
    rows = await audit_rows(engine, action="sec.login_failed", ip=ip)
    assert len(rows) == 1 and rows[0]["detail"] == {"reason": "discord_denied"}

    c = await new_client("bl")
    await link_discord(c)

    async def blacklisted(discord_id, *, fresh=False):
        return discord_id == c.discord_id

    monkeypatch.setattr(discord, "is_blacklisted", blacklisted)
    assert (await c.get("/auth/me")).status_code == 403
    rows = await audit_rows(engine, action="sec.blacklisted", target=c.discord_id)
    assert len(rows) == 1 and rows[0]["actor_id"] == c.me["customer_id"]
    assert (await c.get("/api/accounts")).status_code == 401  # signed out everywhere


# --- partner API ----------------------------------------------------------------------------


async def test_partner_bad_signature_and_replay_are_logged(admin, engine):
    ip = unique_ip()
    p, _ = await make_partner(admin)
    try:
        async with anon(ip) as http:
            ts = str(int(time.time()))
            q = "after=0&limit=5"
            bad = {"x-rail-client": p.id, "x-rail-timestamp": ts, "x-rail-signature": "00" * 32}
            assert (await http.get("/rail/v1/transactions?" + q, headers=bad)).status_code == 401
            assert (await http.get("/rail/v1/transactions?" + q, headers=bad)).status_code == 401
            good = {**bad, "x-rail-signature": sign_body(p.secret, q.encode(), ts)}
            assert (await http.get("/rail/v1/transactions?" + q, headers=good)).status_code == 200
            assert (await http.get("/rail/v1/transactions?" + q, headers=good)).status_code == 401
    finally:
        await p.http.aclose()
        for reason in ("bad_signature", "replayed"):
            audit_mod._recent.pop(f"railauth:{ip}:{reason}", None)
    rows = await audit_rows(engine, action="sec.rail_auth_failed", ip=ip)
    assert [x["detail"]["reason"] for x in rows] == ["bad_signature", "replayed"]  # throttled
    assert all(x["target"] == p.id and x["actor_kind"] == "rail_client" for x in rows)
    assert p.secret not in json.dumps(rows, default=str)


async def test_partner_payout_is_audited(new_client, admin, fund, engine):
    p, settle = await make_partner(admin)
    user = await new_client("pp")
    await fund(user, 100)
    await user.post(
        "/api/transfers", json={"from_account": user.checking, "to": settle, "amount": "60"}
    )
    try:
        key = "payout-" + secrets.token_hex(4)
        body = {"destination": "@" + user.me["handle"], "amount": "25", "idempotency_key": key}
        r = await p.post("/rail/v1/payouts", body)
        assert r.status_code == 200, r.text
        # (a fresh timestamp: the same signature twice is refused as a replayed request)
        again = await p.post("/rail/v1/payouts", body, ts=str(int(time.time()) + 1))
        assert again.status_code == 200 and again.json()["replayed"] is True, again.text
    finally:
        await p.http.aclose()
    rows = await audit_rows(engine, action="partner.payout", actor_id=p.id)
    assert len(rows) == 1  # the replay writes nothing
    assert rows[0]["target"] == user.checking
    assert rows[0]["detail"]["amount"] == "25.0000"
    assert rows[0]["detail"]["journal_id"] == r.json()["journal_id"]


# --- audit viewer ---------------------------------------------------------------------------


async def test_audit_filters_and_paging(new_client, admin, engine):
    target = "t-" + secrets.token_hex(6)
    ip = unique_ip()
    async with engine.begin() as c:
        for i in range(5):
            await audit(
                c,
                actor_kind="system",
                actor_id="tester",
                action="test.one" if i % 2 == 0 else "test.two",
                target=target,
                detail={"i": i},
            )
    page1 = (await admin.get("/admin/audit", params={"target": target, "limit": 2})).json()
    assert [x["detail"]["i"] for x in page1] == [4, 3]
    assert set(page1[0]) >= {"audit_id", "actor_handle", "ip", "user_agent", "action", "detail"}
    page2 = (
        await admin.get(
            "/admin/audit", params={"target": target, "limit": 2, "before": page1[-1]["audit_id"]}
        )
    ).json()
    assert [x["detail"]["i"] for x in page2] == [2, 1]
    page3 = (
        await admin.get(
            "/admin/audit", params={"target": target, "limit": 2, "before": page2[-1]["audit_id"]}
        )
    ).json()
    assert [x["detail"]["i"] for x in page3] == [0]
    by_action = (
        await admin.get("/admin/audit", params={"target": target, "action": "test.one"})
    ).json()
    assert [x["detail"]["i"] for x in by_action] == [4, 2, 0]
    prefix = (await admin.get("/admin/audit", params={"target": target, "action": "test."})).json()
    assert len(prefix) == 5
    # a LIKE wildcard in the prefix is taken literally
    assert (
        await admin.get("/admin/audit", params={"target": target, "action": "test%"})
    ).json() == []
    assert (
        len((await admin.get("/admin/audit", params={"target": target, "actor": "tester"})).json())
        == 5
    )
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert (
        await admin.get("/admin/audit", params={"target": target, "since": future})
    ).json() == []
    assert (
        len((await admin.get("/admin/audit", params={"target": target, "until": future})).json())
        == 5
    )
    assert (
        await admin.get("/admin/audit", params={"actor": "@nobody_" + secrets.token_hex(4)})
    ).json() == []
    assert (await admin.get("/admin/audit", params={"since": "soon"})).status_code == 400
    # actor by @handle and by ip: a customer's own request rows
    u = await new_client("au")
    u.http.headers["x-forwarded-for"] = ip
    await u.post("/auth/logout")
    mine = (await admin.get("/admin/audit", params={"actor": "@" + u.me["handle"]})).json()
    assert [x["action"] for x in mine] == ["logout"]
    assert mine[0]["actor_handle"] == u.me["handle"] and mine[0]["ip"] == ip
    assert [x["action"] for x in (await admin.get("/admin/audit", params={"ip": ip})).json()] == [
        "logout"
    ]
    # CSV of the same filter, audited
    r = await admin.get("/admin/audit.csv", params={"target": target})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0][0] == "audit_id" and len(rows) == 6
    assert json.loads(rows[1][7]) == {"i": 4}
    ex = await audit_rows(engine, action="admin.exported", actor_id=admin.me["customer_id"])
    assert any(x["target"] == "audit" and x["detail"] == {"target": target} for x in ex)


async def test_security_summary_counts_recent_failures(admin, engine):
    ip = unique_ip()
    async with engine.begin() as c:
        for _ in range(2):
            await c.execute(
                text(
                    "INSERT INTO audit_log (actor_kind, action, ip) VALUES ('anonymous', "
                    "'sec.login_failed', :ip)"
                ),
                {"ip": ip},
            )
    s = (await admin.get("/admin/security-summary")).json()
    assert s["hours"] == 24 and s["total"] >= 2
    assert next(x for x in s["by_action"] if x["action"] == "sec.login_failed")["count"] >= 2
    assert all(x["action"].startswith("sec.") for x in s["by_action"])


# --- rail events ----------------------------------------------------------------------------


async def test_poll_writes_a_summary_event(new_client, fake, engine, admin):  # noqa: F811
    c = await new_client("pe")
    await poll()  # sets the watermark if there is none
    start = await max_event_id(engine)
    assert await poll() == 0
    assert await events_after(engine, start, rail="dc_treasury") == []  # idle feed: no row
    fake.add("12", memo=f"for {c.accounts['checking']['number']}", uuid=uuid32())
    fake.add("3", memo="nobody", uuid=uuid32())
    assert await poll() == 1
    ev = await events_after(engine, start, rail="dc_treasury", kind="poll")
    assert len(ev) == 1 and ev[0]["ok"] is True
    d = ev[0]["detail"]
    assert d["found"] == 2 and d["credited"] == 1 and d["parked"] == 1
    assert d["foreign"] == 0 and d["complete"] is True
    # the same items again are only duplicates: not worth a row
    mid = ev[0]["event_id"]
    assert await poll() == 0
    assert await events_after(engine, mid, rail="dc_treasury") == []
    # another service's traffic alone is
    fake.add("9", memo="Auto-sweep to treasury", uuid=uuid32())
    assert await poll() == 0
    ev2 = await events_after(engine, mid, rail="dc_treasury", kind="poll")
    assert len(ev2) == 1 and ev2[0]["detail"]["foreign"] == 1 and ev2[0]["detail"]["credited"] == 0
    ev = ev2
    listed = (
        await admin.get("/admin/rail-events", params={"rail": "dc_treasury", "kind": "poll"})
    ).json()
    assert listed[0]["event_id"] == ev[0]["event_id"]


class BrokenRail:
    def __init__(self, key):
        self.key = key
        self.calls = 0

    async def list_transactions(self, cursor):
        self.calls += 1
        raise RuntimeError("feed is down")

    async def withdraw(self, *a, **k):
        raise AssertionError

    async def health(self):
        return False


async def test_poll_error_is_throttled_and_other_rails_still_poll(engine, monkeypatch):
    key = "brk" + secrets.token_hex(3)
    rail = BrokenRail(key)
    rails.register(rail)
    polled = []

    class Spy:
        key = "aaa" + secrets.token_hex(3)  # sorts before the broken one

        async def list_transactions(self, cursor):
            polled.append(1)
            return [], cursor

    rails.register(Spy())
    start = await max_event_id(engine)
    try:
        await rails.poll_rails()
        await rails.poll_rails()
    finally:
        rails._REGISTRY.pop(key, None)
        rails._REGISTRY.pop(Spy.key, None)
        audit_mod._recent.pop(f"poll_error:{key}", None)
    assert rail.calls == 2 and len(polled) == 2
    ev = await events_after(engine, start, rail=key)
    assert len(ev) == 1 and ev[0]["kind"] == "poll_error" and ev[0]["ok"] is False
    assert "feed is down" in ev[0]["detail"]["error"]


async def test_mock_payout_writes_event_and_audit(new_client, fund, engine, admin):
    c = await new_client("mp")
    await fund(c, 50)
    r = await c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "mock", "destination": "p", "amount": "8"},
    )
    wid = r.json()["withdrawal_id"]
    await rails.process_withdrawals(limit=100_000)
    async with engine.connect() as conn:
        ev = (
            await conn.execute(
                text("SELECT rail, kind, ok, amount, detail FROM rail_events WHERE ref = :w"),
                {"w": wid},
            )
        ).all()
    assert len(ev) == 1
    assert ev[0][:4] == ("mock", "payout", True, Decimal("8"))
    assert ev[0][4]["outcome"] == "completed" and ev[0][4]["rail_ref"] == f"mock-bank-wd-{wid}"
    rows = await audit_rows(engine, target=wid)
    assert [x["action"] for x in rows if x["action"].startswith("withdrawal.")] == [
        "withdrawal.requested",
        "withdrawal.completed",
    ]
    assert rows[-1]["actor_kind"] == "system"
    listed = (
        await admin.get("/admin/rail-events", params={"kind": "payout", "rail": "mock"})
    ).json()
    assert any(x["ref"] == wid for x in listed)


@pytest.mark.parametrize("status,outcome", [(400, "failed"), (503, "held")])
async def test_dc_payout_outcome_is_logged(new_client, fake, fund, engine, status, outcome):  # noqa: F811
    c = await linked_client(new_client, fake, fund)
    fake.payout_status = status
    r = await c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "dc_treasury", "destination": "", "amount": "6"},
    )
    assert r.status_code == 200, r.text
    wid = r.json()["withdrawal_id"]
    await rails.process_withdrawals(limit=100_000)
    async with engine.connect() as conn:
        ev = (
            await conn.execute(
                text("SELECT kind, ok, detail FROM rail_events WHERE ref = :w"), {"w": wid}
            )
        ).all()
    assert len(ev) == 1 and ev[0][0] == "payout" and ev[0][1] is False
    assert ev[0][2]["outcome"] == outcome and ev[0][2]["error"]
    rows = await audit_rows(engine, action=f"withdrawal.{outcome}", target=wid)
    assert len(rows) == 1 and rows[0]["detail"]["rail"] == "dc_treasury"


# --- audit_detached -------------------------------------------------------------------------


async def test_audit_detached_never_masks_the_real_error(new_client, monkeypatch):
    real = audit_mod.audit

    async def broken(conn, **kw):
        if kw["action"].startswith("sec."):
            raise RuntimeError("audit table is gone")
        return await real(conn, **kw)

    monkeypatch.setattr(audit_mod, "audit", broken)
    # direct: swallowed
    await audit_detached(actor_kind="system", actor_id=None, action="sec.test")
    # through a request: still the 403, not a 500
    user = await new_client("mask")
    try:
        assert (await user.get("/admin/accounts")).status_code == 403
    finally:
        audit_mod._recent.pop(f"admin_denied:{user.me['customer_id']}", None)

    # and a broken database connection is swallowed too
    class NoEngine:
        def begin(self):
            raise OSError("db down")

    monkeypatch.setattr(db, "engine", NoEngine())
    await audit_detached(actor_kind="system", actor_id=None, action="sec.test2")


def test_audit_detached_throttle_is_bounded(monkeypatch):
    monkeypatch.setattr(audit_mod, "_RECENT_MAX", 3)
    saved = dict(audit_mod._recent)
    try:
        audit_mod._recent.clear()
        assert audit_mod._throttled("k1", 60) is False
        assert audit_mod._throttled("k1", 60) is True
        assert audit_mod._throttled("k1", 0) is False  # window passed
        for k in ("k2", "k3", "k4"):
            audit_mod._throttled(k, 60)
        assert len(audit_mod._recent) <= 3
    finally:
        audit_mod._recent.clear()
        audit_mod._recent.update(saved)
