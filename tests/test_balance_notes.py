"""Balance notes: encrypted balance snapshots in DC payout memos (app/notecodec.py, notes.py)."""

# The DC fixtures are imported from test_dc_treasury, so tests taking them "redefine" the import.
# ruff: noqa: F811

import json
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from app import notecodec, ratelimit
from app.config import settings
from app.services import notes, rails
from tests.test_business import make_org
from tests.test_dc_treasury import clean_cursor, fake, linked_client  # noqa: F401  (fixtures)

KEY = notecodec.new_key()
CODEC = Path(__file__).resolve().parents[1] / "app" / "notecodec.py"


def snap(n=2):
    return notecodec.Snapshot(
        ts=datetime(2026, 10, 18, 12, 0, 0, 123456, tzinfo=UTC),
        uuid="ab" * 16,
        entries=[
            notecodec.Entry(str(4000000000 + i), Decimal(i) - Decimal("0.0001"), org=i % 2 == 1)
            for i in range(n)
        ],
    )


# --- codec ----------------------------------------------------------------------------------


@pytest.mark.parametrize("n,memo_max", [(1, 120), (3, 120), (12, 60), (2, 400)])
def test_codec_round_trip_and_split(n, memo_max):
    s = snap(n)
    parts = notecodec.encode(KEY, s, memo_max)
    assert len(parts) == notecodec.part_count(n, memo_max)
    assert all(len(p) <= memo_max for p in parts)
    got = notecodec.decode(KEY, list(reversed(parts)))  # order does not matter
    assert got.entries == s.entries and got.ts == s.ts.replace(microsecond=0)
    assert got.uuid == s.uuid[:8]  # v2 keeps a UUID prefix
    assert not any(e.number in "".join(parts) for e in s.entries)  # nothing readable


def test_codec_rejects_tampering_wrong_key_and_missing_parts():
    parts = notecodec.encode(KEY, snap(3), 40)  # several parts
    raw = bytearray(notecodec._unb64(parts[0]))
    raw[10] ^= 1
    with pytest.raises(notecodec.NoteError, match="verify"):
        notecodec.decode(KEY, [notecodec._b64(bytes(raw)), *parts[1:]])
    with pytest.raises(notecodec.NoteError, match="verify"):
        notecodec.decode(notecodec.new_key(), parts)
    with pytest.raises(notecodec.NoteError, match="parts"):
        notecodec.decode(KEY, parts[:1])
    with pytest.raises(notecodec.NoteError):
        notecodec.decode(KEY, ["bank withdrawal"])


def test_codec_runs_standalone_and_recovers_latest(tmp_path):
    old, new = snap(2), snap(2)
    new.ts += timedelta(days=7)
    new.entries[0].balance = Decimal("42.5")
    feed = [
        {"txnId": i, "amount": "-0.01", "memo": m}
        for i, m in enumerate(
            notecodec.encode(KEY, old, 120)
            + ["someone else's memo"]
            + notecodec.encode(KEY, new, 120)
        )
    ]
    path = tmp_path / "feed.json"
    path.write_text(json.dumps({"items": feed}))

    # -I: isolated from this repo, as on an operator's laptop with only the one file
    def run(*a):
        cmd = [sys.executable, "-I", str(CODEC), *a]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout

    out = json.loads(run("recover", "--key", KEY, str(path)))
    assert out["notes_found"] == 2
    assert out["accounts"]["4000000000"]["balance"] == "42.5000"
    assert out["accounts"]["4000000000"]["as_of"] == new.ts.replace(microsecond=0).isoformat()
    one = json.loads(run("decode", "--key", KEY, *notecodec.encode(KEY, old, 120)))
    assert one["accounts"][1] == {
        "number": "4000000001",
        "balance": "0.9999",
        "org": True,
        "savings": False,
    }


def encode_v1(key, snap):
    """The v1 encoder, as it shipped (2 real v1 notes exist in DC's history)."""
    import hashlib
    import hmac
    import secrets
    import struct

    kenc, kmac = notecodec._keys(notecodec.parse_key(key))
    us = int(snap.ts.timestamp() * 1_000_000)
    plain = bytearray(struct.pack(">BBQ", 1, snap.key_id, us) + bytes.fromhex(snap.uuid))
    for e in snap.entries:
        flags = (1 if e.org else 0) | (2 if e.savings else 0)
        units = int(Decimal(e.balance) / notecodec.UNIT)
        plain += int(e.number).to_bytes(5, "big") + struct.pack(">Bq", flags, units)
    nonce = secrets.token_bytes(8)
    ct = bytes(
        a ^ b for a, b in zip(plain, notecodec._stream(kenc, nonce, len(plain)), strict=True)
    )
    blob = nonce + ct + hmac.new(kmac, nonce + ct, hashlib.sha256).digest()[:12]
    cap = 120 * 3 // 4 - 3
    n = -(-len(blob) // cap)
    return [
        notecodec._b64(struct.pack(">HB", 7, (i << 4) | n) + blob[i * cap : (i + 1) * cap])
        for i in range(n)
    ]


def test_v2_is_much_shorter_and_v1_notes_still_decode():
    s = snap(3)
    old, new = encode_v1(KEY, s), notecodec.encode(KEY, s, 120)
    assert len(old) == 2 and len(new) == 1 and len(new[0]) == 72
    got = notecodec.decode(KEY, old)
    assert got.entries == s.entries and got.uuid == s.uuid and got.ts == s.ts and got.key_id == 1


# --- server ---------------------------------------------------------------------------------


@pytest.fixture
def notes_on(monkeypatch):
    monkeypatch.setattr(settings, "note_key", KEY)
    monkeypatch.setattr(settings, "dc_memo_max", 120)


@pytest.fixture(autouse=True)
async def clean_notes(engine):
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM note_checks"))
        await c.execute(text("DELETE FROM rail_cursors WHERE rail=:r"), {"r": notes.CURSOR})
        await c.execute(text("DELETE FROM job_runs WHERE name=:n"), {"n": notes.WEEKLY_JOB})
        await c.execute(text("DELETE FROM bank_settings WHERE key='note_schedule'"))


def wd(c, amount):
    return c.post(
        "/api/withdrawals",
        json={"account_id": c.checking, "rail": "dc_treasury", "destination": "", "amount": amount},
    )


async def test_memo_unchanged_when_notes_are_off(new_client, fake, fund):
    c = await linked_client(new_client, fake, fund)
    assert (await wd(c, "5")).status_code == 200
    await rails.process_withdrawals()
    assert [p["memo"] for p in fake.payouts] == ["bank withdrawal"]


async def test_withdrawal_note_shows_balances_after_it_including_business(
    new_client, fake, fund, notes_on
):
    c = await linked_client(new_client, fake, fund)
    await make_org(c, name="Notes Co")  # checking + savings + one business account
    accounts = (await c.get("/api/accounts")).json()
    assert len(accounts) == 3 and notecodec.part_count(3, 120) == 1  # one memo, no extra 0.01
    r = await wd(c, "50")
    assert r.status_code == 200 and Decimal(r.json()["note_charge"]) == 0, r.text
    await rails.process_withdrawals()
    assert [p["amount"] for p in fake.payouts] == ["50.0000"]
    assert len(fake.payouts[0]["memo"]) <= 72
    assert all(p["toPlayerUuid"].replace("-", "") == c.mc for p in fake.payouts)
    got = notecodec.decode(KEY, [p["memo"] for p in fake.payouts])
    assert c.mc.startswith(got.uuid)
    bal = {e.number: e.balance for e in got.entries}
    after = {a["number"]: Decimal(a["balance"]) for a in (await c.get("/api/accounts")).json()}
    assert bal == after
    assert after[next(a["number"] for a in accounts if a["account_id"] == c.checking)] == (
        c.base - Decimal("50")
    )
    assert [e.org for e in got.entries].count(True) == 1


async def test_note_parts_count_against_funds_and_backing(
    new_client, fake, fund, notes_on, monkeypatch
):
    monkeypatch.setattr(settings, "dc_memo_max", 40)  # 2 accounts -> several parts
    c = await linked_client(new_client, fake, fund, amount=10)
    n = notecodec.part_count(2, 40)
    assert n > 1
    extra = Decimal("0.01") * (n - 1)
    r = await wd(c, str(c.base - extra + Decimal("0.01")))  # fits alone, not with the parts
    assert r.status_code == 400 and "not enough money" in r.text
    assert (await wd(c, str(c.base - extra))).status_code == 200
    assert Decimal(await c.balance(c.checking)) == 0
    await rails.process_withdrawals()
    assert len(fake.payouts) == n
    assert notecodec.decode(KEY, [p["memo"] for p in fake.payouts]).entries[0].balance == 0


async def test_weekly_note_once_per_week_and_only_with_money(
    new_client, fake, fund, notes_on, engine
):
    c = await linked_client(new_client, fake, fund)
    empty = await linked_client(new_client, fake, fund, amount=0)
    await empty.post(  # empty its checking: the link payment was credited there
        "/api/transfers",
        json={"from_account": empty.checking, "to": c.checking, "amount": str(empty.base)},
    )
    monday = date(2026, 10, 19)
    for day in (monday, monday + timedelta(days=2)):  # second run that week is a replay
        async with engine.begin() as conn:
            await notes.weekly(conn, day)
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT customer_id::text, amount FROM withdrawals WHERE purpose='balance_note' "
                    "AND customer_id IN (CAST(:a AS uuid), CAST(:b AS uuid))"
                ),
                {"a": c.me["customer_id"], "b": empty.me["customer_id"]},
            )
        ).all()
    assert rows == [(c.me["customer_id"], Decimal("0.0100"))]
    for _ in range(50):  # other linked customers in the test DB get one too
        ratelimit._buckets.clear()
        if not await rails.process_withdrawals():
            break
    mine = [p for p in fake.payouts if p["toPlayerUuid"].replace("-", "") == c.mc]
    assert len(mine) == 1
    got = notecodec.decode(KEY, [mine[0]["memo"]])
    assert Decimal(await c.balance(c.checking)) == c.base + empty.base - Decimal("0.01")
    assert got.entries[0].balance == c.base + empty.base - Decimal("0.01")
    async with engine.begin() as conn:  # next week: a new one
        await notes.weekly(conn, monday + timedelta(days=7))
    async with engine.connect() as conn:
        n = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM withdrawals WHERE purpose='balance_note' "
                    "AND customer_id=CAST(:a AS uuid)"
                ),
                {"a": c.me["customer_id"]},
            )
        ).scalar_one()
    assert n == 2


async def test_reconcile_matches_then_flags_a_ledger_change(
    new_client, fake, fund, notes_on, engine
):
    c = await linked_client(new_client, fake, fund)
    assert (await wd(c, "20")).status_code == 200
    await rails.process_withdrawals()
    for p in fake.payouts:  # our payouts show up in the payout account's feed, negative
        fake.add("-" + p["amount"], memo=p["memo"])
    async with engine.begin() as conn:
        assert await notes.reconcile(conn, fake.rail) == {"checked": 1, "mismatched": 0}
        assert await notes.reconcile(conn, fake.rail) == {"checked": 0, "mismatched": 0}

    # A validly signed note that disagrees with the ledger (what a restore from an old backup, or
    # a hand edit after the fact, looks like from the other side): it must be flagged.
    wrong = notecodec.decode(KEY, [fake.payouts[0]["memo"]])
    wrong.entries[0].balance += Decimal("5")
    for m in notecodec.encode(KEY, wrong, settings.dc_memo_max):
        fake.add("-0.0100", memo=m)
    async with engine.begin() as conn:
        assert await notes.reconcile(conn, fake.rail) == {"checked": 1, "mismatched": 1}
        detail = (await conn.execute(text("SELECT detail FROM note_checks WHERE NOT ok"))).scalar()
    # not one the bank sent, and its balance is off
    assert {"problem": "no payout with this note in the bank's records"} in detail["diffs"]
    assert any(d.get("number") == wrong.entries[0].number for d in detail["diffs"])


async def test_players_decode_only_their_own_notes(new_client, fake, fund, notes_on):
    c = await linked_client(new_client, fake, fund)
    other = await linked_client(new_client, fake, fund)
    assert (await wd(c, "3")).status_code == 200
    await rails.process_withdrawals()
    memos = [p["memo"] for p in fake.payouts]
    r = await c.post("/api/notes/decode", json={"memos": memos})
    assert r.status_code == 200 and c.mc.startswith(r.json()["minecraft_uuid"])
    assert (await other.post("/api/notes/decode", json={"memos": memos})).status_code == 404
    assert (await c.post("/api/notes/decode", json={"memos": ["garbage"]})).status_code == 404


async def test_weekly_runs_on_the_admin_schedule_once_a_week(
    new_client, fake, fund, notes_on, engine, admin
):
    c = await linked_client(new_client, fake, fund)
    wed = datetime(2026, 10, 21, 10, 0, tzinfo=UTC)
    mine = "SELECT count(*) FROM withdrawals WHERE purpose='balance_note' AND customer_id=CAST(:c AS uuid)"

    async def sent():
        async with engine.connect() as conn:
            return (await conn.execute(text(mine), {"c": c.me["customer_id"]})).scalar_one()

    async def tick(at):
        async with engine.begin() as conn:
            return await notes.run_weekly(conn, at)

    assert await tick(wed) is None  # off until an admin turns it on
    assert (await admin.get("/admin/note-schedule")).json()["enabled"] is False
    bad = await admin.http.put(
        "/admin/note-schedule", json={"enabled": True, "weekday": 7, "hour": 0}
    )
    assert bad.status_code == 422
    assert (
        await c.http.put("/admin/note-schedule", json={"enabled": True, "weekday": 2, "hour": 12})
    ).status_code == 403
    r = await admin.http.put(
        "/admin/note-schedule", json={"enabled": True, "weekday": 2, "hour": 12}
    )
    assert r.status_code == 200 and r.json()["weekday"] == 2 and r.json()["notes_on"] is True

    assert await tick(wed) is None and await sent() == 0  # Wednesday, but before 12:00 UTC
    assert (await tick(wed + timedelta(hours=3)))["sent"] >= 1
    assert await sent() == 1
    assert await tick(wed + timedelta(days=2)) is None  # later that week: already done
    assert (await admin.get("/admin/note-schedule")).json()["last_result"]["sent"] >= 1
    await tick(wed + timedelta(days=7, hours=3))  # next week
    assert await sent() == 2
    # a withdrawal is not a weekly note
    assert (await wd(c, "1")).status_code == 200
    assert await sent() == 2
