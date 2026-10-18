"""Every read endpoint, hit with real data behind it. Catches SQL errors (ambiguous columns,
bad casts) that the write-path tests never touch."""

from tests.test_business import make_org


async def test_every_get_endpoint_returns_ok(new_client, admin, fund):
    owner, member = await new_client("owner"), await new_client("member")
    org_id, op, _ = await make_org(owner)
    await fund(owner, 2000)
    await fund(owner, 500, op)
    await owner.post(
        f"/api/orgs/{org_id}/members", json={"handle": member.me["handle"], "role": "viewer"}
    )
    await owner.http.patch(f"/api/orgs/{org_id}", json={"approval_threshold": "100"})
    await owner.post(
        "/api/transfers",
        json={"from_account": op, "to": "@" + member.me["handle"], "amount": "200"},
    )  # -> approval
    await owner.post(f"/api/orgs/{org_id}/invoices", json={"amount": "10", "description": "x"})
    await owner.post("/api/cards", json={"account_id": owner.checking})
    await owner.post("/api/keys", json={"org_id": org_id, "scopes": ["account:read"]})
    await owner.post("/api/payees", json={"to": "@" + member.me["handle"], "label": "m"})
    prod = (await owner.get("/api/loans/products")).json()[0]
    await owner.post(
        "/api/loans",
        json={
            "product_id": prod["product_id"],
            "amount": "300",
            "term_months": 3,
            "deposit_account": owner.checking,
            "repay_account": owner.checking,
        },
    )
    await owner.post(
        "/api/withdrawals",
        json={"account_id": owner.checking, "rail": "mock", "destination": "p", "amount": "5"},
    )
    paths = [
        "/auth/me",
        "/auth/config",
        "/api/accounts",
        f"/api/accounts/{owner.checking}/history",
        f"/api/accounts/{owner.checking}/statements",
        "/api/payees",
        "/api/schedules",
        "/api/orgs",
        f"/api/orgs/{org_id}/members",
        f"/api/orgs/{org_id}/approvals",
        f"/api/orgs/{org_id}/invoices",
        "/api/keys",
        "/api/cards",
        "/api/loans",
        "/api/loans/products",
        "/api/loans/score",
        "/api/rails",
        "/api/withdrawals",
    ]
    for path in paths:
        r = await owner.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
    approvals = (await owner.get(f"/api/orgs/{org_id}/approvals")).json()
    assert approvals and approvals[0]["status"] == "pending" and approvals[0]["requested_by"]
    # the member sees the org read-only
    for path in (
        f"/api/orgs/{org_id}/members",
        f"/api/orgs/{org_id}/approvals",
        f"/api/orgs/{org_id}/invoices",
    ):
        assert (await member.get(path)).status_code == 200, path
    for path in (
        "/admin/summary",
        "/admin/customers",
        "/admin/loans",
        "/admin/withdrawals",
        "/admin/deposits/unmatched",
        "/admin/audit",
    ):
        r = await admin.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
