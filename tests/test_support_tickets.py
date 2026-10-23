"""Support tickets: anyone with a Discord id can open one (no bank or Exchange account), the
web and the private thread are one conversation, staff work the queue.

Discord is faked: every REST call the code makes is recorded in DISCORD below. The test database
is shared and never reset, so assertions are scoped to tickets this test made."""

import secrets
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app import db
from app.services import discord, support
from tests.fakes import DMS
from tests.test_admin_views import discord_admin, unlock
from tests.test_core_flow import link_discord

DISCORD: list[tuple] = []


@pytest.fixture(autouse=True)
def fake_discord_rest(monkeypatch):
    DISCORD.clear()

    async def find_or_create_text_channel(name):
        DISCORD.append(("channel", name))
        return "900000000000000001"

    async def create_private_thread(channel_id, name):
        tid = str(800000000000000000 + secrets.randbelow(10**17))
        DISCORD.append(("thread", channel_id, name, tid))
        return tid

    async def post_message(channel_id, *, content=None, embeds=None, components=None):
        DISCORD.append(("post", channel_id, embeds, components))
        return "1"

    async def add_thread_member(thread_id, user_id):
        DISCORD.append(("member", thread_id, user_id))
        return True

    async def members_with_roles(role_ids):
        return []

    monkeypatch.setattr(discord, "find_or_create_text_channel", find_or_create_text_channel)
    monkeypatch.setattr(discord, "create_private_thread", create_private_thread)
    monkeypatch.setattr(discord, "post_message", post_message)
    monkeypatch.setattr(discord, "add_thread_member", add_thread_member)
    monkeypatch.setattr(discord, "members_with_roles", members_with_roles)
    monkeypatch.setattr(support, "_schedule_delete", lambda tid: DISCORD.append(("delete", tid)))


def did() -> str:
    return str(10**17 + secrets.randbelow(10**18 - 10**17))


async def open_from_discord(discord_id: str, subject="Can't open an account", **kw) -> dict:
    async with db.engine.begin() as conn:
        return await support.create_ticket(
            conn,
            discord_id=discord_id,
            name=kw.pop("name", "amah853"),
            category=kw.pop("category", "account"),
            priority=kw.pop("priority", "normal"),
            subject=subject,
            body=kw.pop("body", "I just joined and the Exchange bot says I need an account."),
            source="discord",
        )


def posts_to(thread_id: str) -> list:
    return [e for e in DISCORD if e[0] == "post" and e[1] == thread_id]


async def thread_of(ticket_id: str) -> str:
    async with db.engine.connect() as c:
        return (
            await c.execute(
                text("SELECT discord_thread_id FROM support_tickets WHERE ticket_id=:t"),
                {"t": ticket_id},
            )
        ).scalar()


async def test_discord_user_without_any_account_can_open_a_ticket(new_client, engine):
    staff = await discord_admin(new_client, engine)
    uid = did()
    t = await open_from_discord(uid)
    assert t["ticket_id"].startswith("BNK-")
    assert t["customer_id"] is None and t["status"] == "open" and t["source"] == "discord"
    assert t["has_thread"] and t["messages"][0]["role"] == "user"
    thread = await thread_of(t["ticket_id"])
    made = next(e for e in DISCORD if e[0] == "thread")
    assert made[2].startswith(f"{t['ticket_id']}: ")
    members = {e[2] for e in DISCORD if e[0] == "member" and e[1] == thread}
    assert {uid, staff.discord_id} <= members
    # the opening report carries the persistent close buttons the bot handles
    buttons = [c for e in posts_to(thread) if e[3] for c in e[3][0]["components"]]
    assert {b["custom_id"] for b in buttons} == {"bank_ticket_close", "bank_ticket_close_24h"}
    async with engine.connect() as c:
        snap = (
            await c.execute(
                text("SELECT context_snapshot FROM support_tickets WHERE ticket_id=:t"),
                {"t": t["ticket_id"]},
            )
        ).scalar()
    assert snap["linked"] is False and snap["discord_id"] == uid


async def test_web_ticket_needs_discord_and_links_the_customer(new_client):
    c = await new_client("tk")
    body = {"category": "card", "subject": "Card declined", "body": "My card was declined."}
    r = await c.post("/api/support/tickets", json=body)
    assert r.status_code == 409, r.text
    await link_discord(c)
    r = await c.post("/api/support/tickets", json=body)
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["customer_handle"] == c.me["handle"] and t["source"] == "web"
    assert "snapshot" not in t
    mine = (await c.get("/api/support/tickets")).json()
    assert [x["ticket_id"] for x in mine["rows"]] == [t["ticket_id"]]
    async with db.engine.connect() as conn:
        snap = (
            await conn.execute(
                text("SELECT context_snapshot FROM support_tickets WHERE ticket_id=:t"),
                {"t": t["ticket_id"]},
            )
        ).scalar()
    assert snap["linked"] and snap["profile"]["handle"] == c.me["handle"]
    assert {a["kind"] for a in snap["accounts"]} >= {"checking", "savings"}
    assert "sessions" not in snap and "audit" not in snap
    # someone else cannot read or answer it
    other = await new_client("tk2")
    await link_discord(other)
    assert (await other.get(f"/api/support/tickets/{t['ticket_id']}")).status_code == 404
    r = await other.post(f"/api/support/tickets/{t['ticket_id']}/messages", json={"body": "hi"})
    assert r.status_code == 404


async def test_discord_ticket_shows_on_the_web_once_the_person_signs_in(new_client):
    c = await new_client("later")
    await link_discord(c)
    t = await open_from_discord(c.discord_id)
    assert (await c.get(f"/api/support/tickets/{t['ticket_id']}")).status_code == 200


async def test_replies_move_the_status_and_reach_the_thread(new_client, admin):
    uid = did()
    t = await open_from_discord(uid)
    tid, thread = t["ticket_id"], await thread_of(t["ticket_id"])
    before = len(posts_to(thread))
    r = await admin.post(f"/admin/support/tickets/{tid}/messages", json={"body": "Looking."})
    assert r.json()["status"] == "in_progress"
    assert len(posts_to(thread)) == before + 1
    r = await admin.post(f"/admin/support/tickets/{tid}/messages", json={"body": "Try now?"})
    assert r.json()["status"] == "awaiting_user"
    # a reply typed in the thread is stored but not echoed back into it
    async with db.engine.begin() as conn:
        out = await support.add_message(
            conn,
            tid,
            discord_id=uid,
            customer_id=None,
            name="amah853",
            role="user",
            body="Still broken",
            notify=False,
        )
    assert out["status"] == "open"
    assert len(posts_to(thread)) == before + 2
    assert await support_messages(tid) == ["user", "admin", "admin", "user"]


async def support_messages(tid: str) -> list[str]:
    async with db.engine.connect() as conn:
        return [m["role"] for m in await support.messages(conn, tid)]


async def test_admin_detail_is_behind_the_unlock_and_search_finds_it(new_client, engine):
    a = await discord_admin(new_client, engine)
    marker = secrets.token_hex(5)
    t = await open_from_discord(did(), subject=f"Lost deposit {marker}")
    r = await a.get("/admin/support/tickets?q=" + marker)
    assert [x["ticket_id"] for x in r.json()["rows"]] == [t["ticket_id"]]
    r = await a.get("/admin/support/tickets?q=" + t["ticket_id"])
    assert r.json()["total"] == 1
    assert (await a.get(f"/admin/support/tickets/{t['ticket_id']}")).status_code == 428
    await unlock(a)
    d = (await a.get(f"/admin/support/tickets/{t['ticket_id']}")).json()
    assert d["snapshot"]["linked"] is False
    r = await a.post(f"/admin/support/tickets/{t['ticket_id']}/snapshot")
    assert r.status_code == 200 and r.json()["messages"][-1]["role"] == "system"


async def test_patch_assign_and_staff_close_sends_transcript(new_client, engine):
    a = await discord_admin(new_client, engine)
    uid = did()
    t = await open_from_discord(uid)
    tid, thread = t["ticket_id"], await thread_of(t["ticket_id"])
    me = a.me["customer_id"]
    r = await a.http.patch(
        f"/admin/support/tickets/{tid}", json={"assigned_admin_id": me, "priority": "high"}
    )
    assert r.status_code == 200 and r.json()["assigned_handle"] == a.me["handle"]
    assert r.json()["priority"] == "high"
    other = await new_client("notadmin")
    r = await a.http.patch(
        f"/admin/support/tickets/{tid}", json={"assigned_admin_id": other.me["customer_id"]}
    )
    assert r.status_code == 400
    await a.post(f"/admin/support/tickets/{tid}/messages", json={"body": "Fixed it for you."})
    DMS.clear()
    r = await a.http.patch(f"/admin/support/tickets/{tid}", json={"status": "closed"})
    assert r.json()["status"] == "closed" and r.json()["closed"]
    assert ("delete", thread) in DISCORD
    dms = [m for d, m in DMS if d == uid]
    assert tid in dms[0] and any("Fixed it for you." in m for m in dms[1:])
    r = await a.post(f"/admin/support/tickets/{tid}/messages", json={"body": "more"})
    assert r.status_code == 409


async def test_owner_close_sends_no_transcript(new_client):
    c = await new_client("own")
    await link_discord(c)
    t = await open_from_discord(c.discord_id)
    DMS.clear()
    r = await c.post(f"/api/support/tickets/{t['ticket_id']}/close")
    assert r.status_code == 200 and r.json()["status"] == "closed"
    assert not [m for d, m in DMS if d == c.discord_id]


async def test_bans_and_open_ticket_cap(admin):
    uid = did()
    r = await admin.post("/admin/support/bans", json={"discord_id": uid, "reason": "spam"})
    assert r.status_code == 200
    with pytest.raises(HTTPException) as e:
        await open_from_discord(uid)
    assert e.value.status_code == 403 and "spam" in e.value.detail
    assert uid in {b["discord_id"] for b in (await admin.get("/admin/support/bans")).json()}
    assert (await admin.http.delete(f"/admin/support/bans/{uid}")).status_code == 200
    for _ in range(support.MAX_OPEN):
        await open_from_discord(uid)
    with pytest.raises(HTTPException) as e:
        await open_from_discord(uid)
    assert e.value.status_code == 429


async def test_close_in_24h_is_cancelled_by_a_reply_or_runs_when_due(admin):
    uid = did()
    t = await open_from_discord(uid)
    tid = t["ticket_id"]
    async with db.engine.begin() as conn:
        await support.schedule_close(conn, tid, uid, "amah853")
    r = await admin.post(f"/admin/support/tickets/{tid}/messages", json={"body": "wait"})
    assert r.status_code == 200
    async with db.engine.begin() as conn:
        assert (await support.get_ticket(conn, tid, with_snapshot=False))[
            "pending_close_at"
        ] is None
        await support.schedule_close(conn, tid, uid, "amah853")
        await support.run_autoclose(conn, datetime.now(UTC) + timedelta(hours=1))
        assert (await support.get_ticket(conn, tid, with_snapshot=False))["status"] != "closed"
        DMS.clear()
        n = await support.run_autoclose(conn, datetime.now(UTC) + timedelta(hours=25))
        assert n >= 1
        assert (await support.get_ticket(conn, tid, with_snapshot=False))["status"] == "closed"
    assert not [m for d, m in DMS if d == uid]  # the opener asked for it: no transcript


async def test_support_page_can_be_switched_off(new_client, admin):
    c = await new_client("off")
    was = (await admin.get("/admin/pages")).json()["disabled"]
    try:
        r = await admin.http.put("/admin/pages", json={"disabled": [*was, "support"]})
        assert r.status_code == 200, r.text
        assert (await c.get("/api/support/tickets")).status_code == 403
        assert (await admin.get("/api/support/tickets")).status_code == 200
    finally:
        await admin.http.put("/admin/pages", json={"disabled": was})
    assert (await c.get("/api/support/tickets")).status_code == 200
    assert (await c.get("/api/support/meta")).status_code == 200
