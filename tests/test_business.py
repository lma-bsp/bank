import secrets


def alias() -> str:
    """A company alias unique in the shared test database."""
    return "Co " + secrets.token_hex(4)


async def make_org(owner, name="Acme", business_name=None):
    handle = "org_" + secrets.token_hex(4)
    r = await owner.post(
        "/api/orgs",
        json={"name": name, "handle": handle, "business_name": business_name or alias()},
    )
    assert r.status_code == 200, r.text
    await owner.refresh()
    orgs = (await owner.get("/api/orgs")).json()
    org = next(o for o in orgs if o["handle"] == handle)
    accts = [
        a
        for a in (await owner.get("/api/accounts")).json()
        if a["org_name"] == name and a["owner_id"] == org["org_id"]
    ]
    return org["org_id"], accts[0]["account_id"], handle


async def test_org_roles_and_member_permissions(new_client, fund):
    owner, viewer, outsider = (
        await new_client("owner"),
        await new_client("viewer"),
        await new_client("out"),
    )
    org_id, op, _ = await make_org(owner)
    await fund(owner, 500, op)
    r = await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": viewer.me["handle"], "role": "viewer"}
    )
    assert r.status_code == 200
    # viewer can see the account and history but not pay
    assert any(a["account_id"] == op for a in (await viewer.get("/api/accounts")).json())
    assert (await viewer.get(f"/api/accounts/{op}/history")).status_code == 200
    r = await viewer.post(
        "/api/transfers", json={"from_account": op, "to": "@" + owner.me["handle"], "amount": "5"}
    )
    assert r.status_code == 404
    # an outsider sees nothing
    assert (await outsider.get(f"/api/accounts/{op}/history")).status_code == 404
    assert (await outsider.get(f"/api/orgs/{org_id}/members")).status_code == 404
    # viewer cannot add members
    r = await viewer.post(
        f"/api/orgs/{org_id}/members", json={"handle": outsider.me["handle"], "role": "admin"}
    )
    assert r.status_code == 404
    # owner cannot be demoted or removed
    r = await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": owner.me["handle"], "role": "viewer"}
    )
    assert r.status_code == 409


async def test_maker_checker_approval(new_client, fund):
    owner, acct = await new_client("owner"), await new_client("acct")
    org_id, op, _ = await make_org(owner)
    await fund(owner, 5000, op)
    await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": acct.me["handle"], "role": "accountant"}
    )
    await owner.http.patch(f"/api/orgs/{org_id}", json={"approval_threshold": "1000"})
    payee = await new_client("payee")
    body = {"from_account": op, "to": "@" + payee.me["handle"], "amount": "1500"}
    r = await acct.post("/api/transfers", json=body)
    assert r.status_code == 202 and r.json()["status"] == "pending_approval"
    action = r.json()["action_id"]
    assert await payee.balance(payee.checking) == "0"
    # requester cannot approve their own request, and an accountant has no approve right at all
    assert (await acct.post(f"/api/approvals/{action}/approve")).status_code == 404
    # a second admin can
    admin2 = await new_client("admin2")
    await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": admin2.me["handle"], "role": "admin"}
    )
    assert (await admin2.post(f"/api/approvals/{action}/approve")).json()["status"] == "approved"
    assert await payee.balance(payee.checking) == "1500.0000"
    assert (await admin2.post(f"/api/approvals/{action}/approve")).status_code == 409
    # the owner cannot approve their own request either
    r = await owner.post("/api/transfers", json={**body, "amount": "2000"})
    assert r.status_code == 202
    assert (await owner.post(f"/api/approvals/{r.json()['action_id']}/approve")).status_code == 403
    # below the threshold goes straight through
    assert (await acct.post("/api/transfers", json={**body, "amount": "10"})).status_code == 200


async def test_invoice_flow(new_client, fund, admin):
    owner, customer = await new_client("owner"), await new_client("cust")
    org_id, op, _ = await make_org(owner)
    await fund(customer, 300)
    # invoicing is admin-only for now: a business owner cannot issue one
    r = await owner.post(
        f"/api/orgs/{org_id}/invoices", json={"amount": "120", "description": "Widgets"}
    )
    assert r.status_code == 403
    await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": admin.me["handle"], "role": "admin"}
    )
    r = await admin.post(
        f"/api/orgs/{org_id}/invoices", json={"amount": "120", "description": "Widgets"}
    )
    assert r.status_code == 200, r.text
    link = r.json()["link"]
    token = link.rsplit("/", 1)[1]
    assert (await customer.get(f"/api/invoices/{token}")).json()["status"] == "open"
    r = await customer.post(f"/api/invoices/{token}/pay", json={"from_account": customer.checking})
    assert r.status_code == 200 and r.json()["status"] == "paid"
    assert await customer.balance(customer.checking) == "180.0000"
    await owner.refresh()
    assert (
        await customer.post(f"/api/invoices/{token}/pay", json={"from_account": customer.checking})
    ).status_code == 409
    assert await customer.balance(customer.checking) == "180.0000"


async def test_payroll_atomic_and_approval(new_client, fund):
    owner, admin2 = await new_client("owner"), await new_client("admin2")
    org_id, op, _ = await make_org(owner)
    await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": admin2.me["handle"], "role": "admin"}
    )
    e1, e2 = await new_client("emp"), await new_client("emp")
    await fund(owner, 400, op)
    lines = [
        {"to": "@" + e1.me["handle"], "amount": "250"},
        {"to": "@" + e2.me["handle"], "amount": "250"},
    ]
    r = await owner.post(
        f"/api/orgs/{org_id}/payroll", json={"from_account": op, "label": "May", "lines": lines}
    )
    batch = r.json()["batch_id"]
    # 500 > 400 available: the whole batch fails and nobody is paid
    assert (await owner.post(f"/api/payroll/{batch}/submit")).status_code == 400
    assert await e1.balance(e1.checking) == "0" and await e2.balance(e2.checking) == "0"
    await fund(owner, 200, op)
    assert (await owner.post(f"/api/payroll/{batch}/submit")).json()["status"] == "executed"
    assert (
        await e1.balance(e1.checking) == "250.0000" and await e2.balance(e2.checking) == "250.0000"
    )
    # executing again does not pay twice
    assert (await owner.post(f"/api/payroll/{batch}/submit")).status_code == 409
    # with a threshold, payroll needs a second approver
    await owner.http.patch(f"/api/orgs/{org_id}", json={"approval_threshold": "100"})
    await fund(owner, 600, op)
    b2 = (
        await owner.post(
            f"/api/orgs/{org_id}/payroll",
            json={"from_account": op, "label": "June", "lines": lines},
        )
    ).json()["batch_id"]
    r = await owner.post(f"/api/payroll/{b2}/submit")
    assert r.json()["status"] == "pending_approval"
    assert (await admin2.post(f"/api/approvals/{r.json()['action_id']}/approve")).json()[
        "status"
    ] == "approved"
    assert await e1.balance(e1.checking) == "500.0000"


async def test_api_keys_scopes_deny_by_default(new_client):
    owner = await new_client("owner")
    org_id, op, _ = await make_org(owner)
    k = (
        await owner.post("/api/keys", json={"org_id": org_id, "scopes": ["merchant:checkout"]})
    ).json()
    assert (
        await owner.post("/api/keys", json={"org_id": org_id, "scopes": ["root"]})
    ).status_code == 400
    import httpx

    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as anon:
        h = {"authorization": "Bearer " + k["api_key"]}
        r = await anon.post("/merchant/v1/checkouts", json={"amount": "5"}, headers=h)
        assert r.status_code == 200
        # scope not granted -> 403, wrong secret -> 401, none -> 401
        assert (
            await anon.post(
                "/merchant/v1/charges", json={}, headers={**h, "idempotency-key": "x" * 8}
            )
        ).status_code == 403
        bad = {"authorization": "Bearer " + k["api_key"][:-3] + "AAA"}
        assert (
            await anon.post("/merchant/v1/checkouts", json={"amount": "5"}, headers=bad)
        ).status_code == 401
        assert (await anon.post("/merchant/v1/checkouts", json={"amount": "5"})).status_code == 401
    # revoked keys stop working
    await owner.http.delete(f"/api/keys/{k['key_id']}")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as anon:
        assert (
            await anon.post("/merchant/v1/checkouts", json={"amount": "5"}, headers=h)
        ).status_code == 401
