"""Every read endpoint, hit with real data behind it. Catches SQL errors (ambiguous columns,
bad casts) that the write-path tests never touch."""

from tests.test_business import make_org
from tests.test_rails import make_partner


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
        "/admin/accounts",
        "/admin/accounts?q=" + owner.me["handle"] + "&owner_kind=customer&kind=checking&sort=label",
        "/admin/customers?q=" + owner.me["handle"] + "&status=active&sort=-balance",
        "/admin/ledger",
        "/admin/ledger?kind=transfer&min=1&max=1000&since=2020-01-01&until=2100-01-01&limit=5",
        "/admin/journal-kinds",
        "/admin/treasury",
        "/admin/treasury/reconcile",
        "/admin/rail-events",
        "/admin/rail-events?rail=mock&kind=payout&ok=true&limit=5",
        "/admin/webhook-events",
        "/admin/webhook-events?status=pending&limit=5",
        "/admin/view-unlock",
        "/admin/security-summary",
        "/admin/audit?action=sec.&limit=5",
        "/admin/audit?actor=@" + owner.me["handle"] + "&since=2020-01-01&until=2100-01-01",
        "/admin/audit?target=x&ip=127.0.0.1&before=999999999",
        "/admin/audit.csv?action=admin.",
    ):
        r = await admin.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
    # drill-downs (and filtered ledger reads) once this session is unlocked
    assert (await admin.post("/admin/view-unlock")).status_code == 200
    cid = owner.me["customer_id"]
    for path in (
        f"/admin/customers/{cid}",
        f"/admin/customers/{cid}/withdrawals",
        f"/admin/accounts/{owner.checking}",
        f"/admin/accounts/{owner.checking}/history",
        f"/admin/accounts/{op}/history?limit=1",
        f"/admin/ledger?account={owner.checking}",
        "/admin/ledger?customer=@" + owner.me["handle"],
        f"/admin/ledger.csv?customer=@{owner.me['handle']}",
    ):
        r = await admin.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
    # a partner's webhook deliveries are labelled with the partner, never with secrets
    p, settle = await make_partner(admin)
    await p.http.aclose()
    await owner.post(
        "/api/transfers", json={"from_account": owner.checking, "to": settle, "amount": "3"}
    )
    events = (await admin.get("/admin/webhook-events?limit=500")).json()
    mine = [e for e in events if e["owner_id"] == p.id]
    assert mine and all(e["owner_label"] == "Exchange" for e in mine), mine
    assert all("secret" not in e and "payload" not in e for e in events)
    assert p.secret not in str(events)
