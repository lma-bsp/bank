"""Moving money between a customer's own accounts (POST /api/transfers/own), off by default."""

import pytest_asyncio
from sqlalchemy import text


@pytest_asyncio.fixture
async def restore_own_transfers(engine):
    """The setting is global: put it back so other tests see the default (off)."""
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM bank_settings WHERE key='own_transfers'"))
    yield
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM bank_settings WHERE key='own_transfers'"))


def move(c, src, dst, amount="10", **kw):
    return c.post(
        "/api/transfers/own",
        json={"from_account": src, "to_account": dst, "amount": amount},
        **kw,
    )


async def test_off_by_default_and_admin_toggle(new_client, admin, fund, restore_own_transfers):
    c = await new_client("ot")
    await fund(c, 100)
    sav = c.accounts["savings"]["account_id"]
    assert (await c.get("/auth/config")).json()["own_transfers"] is False
    assert (await admin.get("/admin/own-transfers")).json() == {"enabled": False}
    assert (await move(c, c.checking, sav)).status_code == 403
    assert (await c.http.put("/admin/own-transfers", json={"enabled": True})).status_code == 403

    r = await admin.http.put("/admin/own-transfers", json={"enabled": True})
    assert r.status_code == 200 and r.json() == {"enabled": True}
    assert (await c.get("/auth/config")).json()["own_transfers"] is True
    r = await move(c, c.checking, sav, "40", headers={"Idempotency-Key": "k1"})
    assert r.status_code == 200 and r.json()["status"] == "posted", r.text
    again = await move(c, c.checking, sav, "40", headers={"Idempotency-Key": "k1"})
    assert again.json()["replayed"] is True
    assert await c.balance(c.checking) == "60.0000"
    assert await c.balance(sav) == "40.0000"

    await admin.http.put("/admin/own-transfers", json={"enabled": False})
    assert (await move(c, sav, c.checking)).status_code == 403


async def test_only_own_personal_accounts(new_client, admin, fund, restore_own_transfers):
    c, other = await new_client("ot"), await new_client("oo")
    await fund(c, 100)
    await admin.http.put("/admin/own-transfers", json={"enabled": True})
    sav = c.accounts["savings"]["account_id"]
    assert (await move(c, c.checking, other.checking)).status_code == 404  # not mine
    assert (await move(other, c.checking, other.checking)).status_code == 404  # not theirs
    assert (await move(c, c.checking, c.checking)).status_code == 400  # same account
    assert (await move(c, c.checking, sav, "500")).status_code == 400  # insufficient funds
    assert await c.balance(c.checking) == "100.0000"
