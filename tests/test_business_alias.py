"""Business accounts: the required company alias, deposits routed by it, payouts to its firm."""

from decimal import Decimal

from sqlalchemy import text

from app.config import settings
from app.services import rails
from tests.test_business import alias, make_org
from tests.test_core_flow import link_discord
from tests.test_dc_treasury import (  # noqa: F401  (fixtures via import)
    clean_cursor,
    fake,
    poll,
    uuid32,
)


async def balance(client, account_id) -> Decimal:
    rows = (await client.get("/api/accounts")).json()
    return Decimal(next(a["balance"] for a in rows if a["account_id"] == account_id))


async def drop_alias(engine, org_id) -> None:
    """A business from before the alias was required."""
    async with engine.begin() as c:
        await c.execute(
            text("UPDATE orgs SET business_name=NULL WHERE org_id=CAST(:o AS uuid)"), {"o": org_id}
        )


async def test_alias_is_required_validated_and_unique(new_client, admin, monkeypatch):
    owner, other = await new_client("al"), await new_client("ao")
    base = {"name": "Acme", "handle": "org_" + alias()[3:]}
    assert (await owner.post("/api/orgs", json=base)).status_code == 422
    for bad in ("", " ", "x", "a -> b", "semi;colon", "y" * 65):
        r = await owner.post("/api/orgs", json={**base, "business_name": bad})
        assert r.status_code == 422, bad
    name = alias()
    org_id, _, _ = await make_org(owner, business_name=f"  {name}  ")
    orgs = (await owner.get("/api/orgs")).json()
    assert next(o for o in orgs if o["org_id"] == org_id)["business_name"] == name
    # unique ignoring case, at creation and on change
    r = await other.post(
        "/api/orgs",
        json={"name": "Bee", "handle": "org_" + alias()[3:], "business_name": name.upper()},
    )
    assert r.status_code == 409
    org2, _, _ = await make_org(other, "Other")
    url2 = f"/api/orgs/{org2}/business-name"
    assert (await other.http.put(url2, json={"business_name": name.lower()})).status_code == 409
    # only the business (or a bank admin) may change it, and it can never be cleared
    url = f"/api/orgs/{org_id}/business-name"
    assert (await other.http.put(url, json={"business_name": alias()})).status_code == 404
    for blank in (None, "", "  "):
        assert (await owner.http.put(url, json={"business_name": blank})).status_code == 422
        assert (await admin.http.put(url, json={"business_name": blank})).status_code == 422
    new = alias()
    r = await admin.http.put(url, json={"business_name": new})
    assert r.status_code == 200 and r.json()["business_name"] == new
    # the bank's own firm is reserved
    monkeypatch.setattr(settings, "dc_firm_name", "TSEGovtBank")
    assert (await owner.http.put(url, json={"business_name": "tsegovtbank"})).status_code == 409


async def test_alias_cannot_be_another_players_minecraft_name(new_client, engine):
    owner, player = await new_client("ap"), await new_client("pl")
    mc_name = "Mc" + alias()[3:]
    async with engine.begin() as c:
        for who, name in ((player, mc_name), (owner, mc_name + "x")):
            await c.execute(
                text(
                    "INSERT INTO minecraft_links (customer_id, mc_uuid, mc_username) "
                    "VALUES (CAST(:c AS uuid), :u, :n)"
                ),
                {"c": who.me["customer_id"], "u": uuid32(), "n": name},
            )
    r = await owner.post(
        "/api/orgs",
        json={"name": "Pee", "handle": "org_" + alias()[3:], "business_name": mc_name.lower()},
    )
    assert r.status_code == 409 and "player" in r.text
    # a member's own Minecraft name is fine (a one-person company named after its owner)
    org_id, _, _ = await make_org(owner, business_name=mc_name + "x")
    # ...until it is somebody else's
    url = f"/api/orgs/{org_id}/business-name"
    assert (await owner.http.put(url, json={"business_name": mc_name})).status_code == 409


async def test_business_without_alias_cannot_move_money(new_client, fund, engine):
    owner, member = await new_client("na"), await new_client("nm")
    await link_discord(owner)
    org_id, op, _ = await make_org(owner)
    r = await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": member.me["handle"], "role": "accountant"}
    )
    assert r.status_code == 200
    await fund(owner, 500, op)
    # payroll drafted while the alias existed
    batch = await owner.post(
        f"/api/orgs/{org_id}/payroll",
        json={
            "from_account": op,
            "label": "p",
            "lines": [{"to": "@" + member.me["handle"], "amount": "5"}],
        },
    )
    await owner.http.patch(f"/api/orgs/{org_id}", json={"approval_threshold": "100"})
    held = await member.post(
        "/api/transfers",
        json={"from_account": op, "to": "@" + owner.me["handle"], "amount": "150", "memo": "x"},
    )
    assert held.status_code == 202, held.text
    await drop_alias(engine, org_id)

    def refused(r):
        return r.status_code == 409 and r.json()["detail"] == "business_name_required"

    to_owner = {"from_account": op, "to": "@" + owner.me["handle"], "amount": "5", "memo": "x"}
    assert refused(await owner.post("/api/transfers", json=to_owner))
    wd = {"account_id": op, "rail": "mock", "destination": "me", "amount": "5"}
    assert refused(await owner.post("/api/withdrawals", json=wd))
    inv = {"amount": "10", "description": "x"}
    assert refused(await owner.post(f"/api/orgs/{org_id}/invoices", json=inv))
    assert refused(await owner.post(f"/api/orgs/{org_id}/accounts", json={"nickname": "n"}))
    assert batch.status_code == 200, batch.text
    assert refused(await owner.post(f"/api/payroll/{batch.json()['batch_id']}/submit"))
    assert refused(await owner.post(f"/api/approvals/{held.json()['action_id']}/approve"))
    assert await balance(owner, op) == 500
    # money still comes in by account number
    await fund(owner, 7, op)
    assert await balance(owner, op) == 507
    # and everything works again once the alias is set
    r = await owner.http.put(f"/api/orgs/{org_id}/business-name", json={"business_name": alias()})
    assert r.status_code == 200
    assert (await owner.post("/api/transfers", json=to_owner)).status_code == 200


async def test_business_payment_from_the_alias_lands_in_operating(new_client, fake, engine):  # noqa: F811
    owner, payer = await new_client("rb"), await new_client("rp")
    name = "Mine " + alias()[3:]
    org_id, op, _ = await make_org(owner, business_name=name)
    async with engine.begin() as c:
        mc = uuid32()
        await c.execute(
            text(
                "INSERT INTO minecraft_links (customer_id, mc_uuid) VALUES (CAST(:c AS uuid), :u)"
            ),
            {"c": payer.me["customer_id"], "u": mc},
        )
    await poll()  # watermark
    # case and spacing do not matter; the payer's own link does not win over the alias
    fake.add("40", memo=f"Business payment:  {name.upper()}   ->  TestFirm", uuid=mc)
    # an unknown company falls back to the paying player's linked account
    fake.add("15", memo="Business payment: Nobody Inc -> TestFirm", uuid=mc)
    # an account number in the memo still decides first
    fake.add(
        "5", memo=f"Business payment: {name} -> TestFirm {payer.accounts['checking']['number']}"
    )
    assert await poll() == 3
    assert await balance(owner, op) == 40
    assert await balance(payer, payer.checking) == 20
    # a later sub-account does not take the Operating account's deposits
    await owner.post(f"/api/orgs/{org_id}/accounts", json={"nickname": "Reserve"})
    fake.add("2", memo=f"Business payment: {name} -> TestFirm", uuid=uuid32())
    assert await poll() == 1 and await balance(owner, op) == 42


async def business_with_dc_money(new_client, fake, engine, amount="300"):  # noqa: F811
    owner = await new_client("wf")
    await link_discord(owner)
    name = "Firm " + alias()[3:]
    org_id, op, _ = await make_org(owner, business_name=name)
    await poll()
    fake.add(amount, memo=f"Business payment: {name} -> TestFirm", uuid=uuid32())
    await poll()  # real DC money in, so it backs the payout
    owner.org_id, owner.op, owner.alias = org_id, op, name
    return owner


async def test_business_withdrawal_pays_the_company_firm(new_client, fake, engine):  # noqa: F811
    owner = await business_with_dc_money(new_client, fake, engine)
    wd = {"account_id": owner.op, "rail": "dc_treasury", "destination": "attacker", "amount": "50"}
    # no Minecraft link needed: the money goes to the company, not the member
    r = await owner.post("/api/withdrawals", json=wd)
    assert r.status_code == 200, r.text
    await rails.process_withdrawals()
    assert len(fake.payouts) == 1
    p = fake.payouts[0]
    assert p["toFirm"] == owner.alias and "toPlayerUuid" not in p
    assert p["amount"] == "50.0000" and p["key"].startswith("bank-wd-")
    mine = (await owner.get("/api/withdrawals")).json()
    assert mine[0]["destination"] == f"firm:{owner.alias}" and mine[0]["status"] == "completed"
    assert await balance(owner, owner.op) == 250


async def test_unknown_firm_is_refunded(new_client, fake, engine):  # noqa: F811
    owner = await business_with_dc_money(new_client, fake, engine)
    fake.payout_status = 404
    wd = {"account_id": owner.op, "rail": "dc_treasury", "destination": "", "amount": "30"}
    assert (await owner.post("/api/withdrawals", json=wd)).status_code == 200
    await rails.process_withdrawals()
    assert (await owner.get("/api/withdrawals")).json()[0]["status"] == "failed"
    assert await balance(owner, owner.op) == 300


async def test_approved_business_withdrawal_pays_the_firm_unless_the_alias_changed(
    new_client,
    fake,  # noqa: F811
    engine,
):
    owner = await business_with_dc_money(new_client, fake, engine)
    acct = await new_client("wa")
    await owner.post(
        f"/api/orgs/{owner.org_id}/members",
        json={"handle": acct.me["handle"], "role": "accountant"},
    )
    await owner.http.patch(f"/api/orgs/{owner.org_id}", json={"approval_threshold": "20"})
    wd = {"account_id": owner.op, "rail": "dc_treasury", "destination": "", "amount": "25"}
    first = await acct.post("/api/withdrawals", json=wd)
    second = await acct.post("/api/withdrawals", json=wd)
    assert first.status_code == 202 and second.status_code == 202
    ok = await owner.post(f"/api/approvals/{first.json()['action_id']}/approve")
    assert ok.status_code == 200, ok.text
    await rails.process_withdrawals()
    assert [p["toFirm"] for p in fake.payouts] == [owner.alias]
    # the alias changes while the second waits: approving it moves nothing
    r = await owner.http.put(
        f"/api/orgs/{owner.org_id}/business-name", json={"business_name": alias()}
    )
    assert r.status_code == 200
    stale = await owner.post(f"/api/approvals/{second.json()['action_id']}/approve")
    assert stale.status_code == 409
    await rails.process_withdrawals()
    assert len(fake.payouts) == 1 and await balance(owner, owner.op) == 275


async def test_personal_account_cannot_be_paid_to_a_firm(new_client, fake, fund):  # noqa: F811
    from tests.test_dc_treasury import linked_client

    c = await linked_client(new_client, fake, fund)
    p = {
        "account_id": c.checking,
        "rail": "dc_treasury",
        "destination": "firm:Evil",
        "amount": "10",
        "withdrawal_id": None,
    }
    from app import db
    from app.services.rails import execute_withdrawal

    async with db.engine.connect() as conn:
        try:
            await execute_withdrawal(conn, c.me["customer_id"], p)
            raise AssertionError("a crafted firm destination was accepted")
        except Exception as e:
            assert getattr(e, "status_code", None) == 409
        await conn.rollback()
    # the normal path still pays the player
    r = await c.post("/api/withdrawals", json={**p, "destination": ""})
    assert r.status_code == 200
    await rails.process_withdrawals()
    assert "toPlayerUuid" in fake.payouts[-1] and "toFirm" not in fake.payouts[-1]
