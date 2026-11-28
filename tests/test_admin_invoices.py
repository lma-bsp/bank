"""Admin-only invoicing: docket import, signing and sealing, logo, access control."""

import base64
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from app.services import docket
from tests.test_admin_views import DMS, discord_admin, dm_code  # noqa: F401
from tests.test_business import make_org

FIXTURE = (Path(__file__).parent / "fixtures" / "docket_willowloans.html").read_text()
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
LINES = [{"description": "Consulting", "qty": "2", "unit_price": "150"}]


def body(org_id, **kw):
    return {
        "org_id": org_id,
        "receiver": {"name": "WillowLoans", "firm": "WillowLoans", "docket_no": "DOC-CO-0132"},
        "lines": LINES,
        **kw,
    }


async def draft(admin, org_id, **kw):
    r = await admin.post("/admin/invoices", json=body(org_id, **kw))
    assert r.status_code == 200, r.text
    return r.json()


# --- docket parser ------------------------------------------------------------------------


def test_parse_fixture_and_title_variants():
    d = docket.parse(FIXTURE, "u")
    assert d["entity_name"] == "WillowLoans" and d["ingame_firm"] == "WillowLoans"
    assert d["firm_type"] == "Corporation" and d["designee"] == "Daiseeyy"
    assert d["economy_link"] == "https://economy.democracycraft.net/firms/WillowLoans"
    assert d["owner"] is None and d["licence"] is None
    page = '<h1 class="p-title-value"><span class="label">Ongoing</span> Theory, Talion and Partners (DOC-CO-0132)</h1>'
    d = docket.parse(page)
    assert d["docket_no"] == "DOC-CO-0132" and d["status"] == "Ongoing"
    assert d["entity_name"] == "Theory, Talion and Partners" and d["firm_type"] is None
    assert docket.parse("<html></html>")["entity_name"] is None


def fx(name):
    return docket.parse((Path(__file__).parent / "fixtures" / name).read_text())


def test_parse_other_post_formats():
    # the DOC-register format: other labels, a register number, a reviewer's note on the designee
    d = fx("docket_doc_register.html")
    assert d["entity_name"] == "Theory, Talion and Partners" and d["docket_no"] == "DOC-CO-0132"
    assert d["ingame_firm"] == "TTP" and d["owner"] == "CreeperTD"  # "In-game company owner" apart
    assert d["designee"] == "0nly4creeper"  # "(accepted)" dropped
    assert d["firm_type"] == "Limited Liability Partnership (LLP)"  # "llp" expanded
    assert d["purpose"].startswith("The practice of law")
    # the legacy format: "Label:" lines, no type, no designee
    d = fx("docket_legacy.html")
    assert d["entity_name"] == "Bastion" and d["ingame_firm"] == "Bastion"
    assert d["firm_type"] is None and d["designee"] is None and d["status"] == "Ongoing"
    # a licensed firm: the licence banner, and "(DID NOT ANSWER QUESTION)"-style fillers
    d = fx("docket_llc_licensed.html")
    assert d["ingame_firm"] == "TCU" and d["licence"] == "Class B: Credit Union"
    assert d["firm_type"] == "Limited Liability Company (LLC)"
    assert d["economy_link"].endswith("/firms/TCU")


@pytest.mark.parametrize(
    "url",
    [
        "http://www.democracycraft.net/threads/a.1/",
        "https://evil.example/threads/a.1/",
        "https://www.democracycraft.net@evil.example/threads/a.1/",
        "https://www.democracycraft.net:8443/threads/a.1/",
        "https://www.democracycraft.net.evil.example/threads/a.1/",
        "https://www.democracycraft.net/members/1/",
        "file:///etc/passwd",
    ],
)
def test_docket_url_allowlist(url):
    with pytest.raises(Exception) as e:
        docket.check_url(url)
    assert getattr(e.value, "status_code", None) == 400


async def test_docket_fetch_follows_only_safe_redirects(admin, monkeypatch):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/threads/willow.1/":
            return httpx.Response(200, text=FIXTURE)
        if req.url.path == "/threads/1/":
            return httpx.Response(301, headers={"location": "/threads/willow.1/"})
        return httpx.Response(302, headers={"location": "https://evil.example/threads/x/"})

    monkeypatch.setattr(docket, "transport", httpx.MockTransport(handler))
    ok = await admin.post(
        "/admin/invoices/docket", json={"url": "https://www.democracycraft.net/threads/1/"}
    )
    assert ok.status_code == 200 and ok.json()["entity_name"] == "WillowLoans"
    bad = await admin.post(
        "/admin/invoices/docket", json={"url": "https://www.democracycraft.net/threads/2/"}
    )
    assert bad.status_code == 400


# --- access -------------------------------------------------------------------------------


async def test_non_admin_is_refused_everywhere(new_client):
    owner = await new_client("owner")
    org_id, _, _ = await make_org(owner)
    fake = "00000000-0000-0000-0000-000000000000"
    calls = [
        ("get", "/admin/invoices", None),
        ("get", "/admin/invoices/orgs", None),
        ("post", "/admin/invoices", body(org_id)),
        ("post", "/admin/invoices/docket", {"url": "https://www.democracycraft.net/threads/a.1/"}),
        ("post", f"/admin/invoices/{fake}/sign", {"name": "Owner Person"}),
        ("post", f"/admin/invoices/{fake}/void", {}),
        ("get", f"/admin/invoices/{fake}/verify", None),
        ("post", f"/admin/orgs/{org_id}/logo", {"data": base64.b64encode(PNG).decode()}),
        ("post", f"/api/orgs/{org_id}/invoices", {"amount": "5", "description": "x"}),
        ("get", f"/api/orgs/{org_id}/invoices", None),
    ]
    for method, path, js in calls:
        r = await (owner.get(path) if method == "get" else owner.post(path, json=js))
        assert r.status_code == 403, (path, r.status_code)


# --- lifecycle ----------------------------------------------------------------------------


async def test_draft_sign_pay_flow(new_client, admin, fund):
    owner, payer = await new_client("owner"), await new_client("payer")
    org_id, _, _ = await make_org(owner)
    await fund(payer, 500)
    inv = await draft(admin, org_id)
    assert inv["status"] == "draft" and inv["amount"] == "300.0000"
    token = inv["link"].rsplit("/", 1)[1]
    # a draft is neither public nor payable
    assert (await payer.get(f"/api/invoices/{token}")).status_code == 404
    pay = {"from_account": payer.checking}
    assert (await payer.post(f"/api/invoices/{token}/pay", json=pay)).status_code == 409
    # a draft can be edited
    r = await admin.http.patch(
        f"/admin/invoices/{inv['invoice_id']}",
        json=body(org_id, lines=[{"description": "Consulting", "qty": "3", "unit_price": "100"}]),
    )
    assert r.status_code == 200 and r.json()["amount"] == "300.0000"
    # sign
    r = await admin.post(f"/admin/invoices/{inv['invoice_id']}/sign", json={"name": "A. Admin"})
    assert r.status_code == 200, r.text
    sig = r.json()["signature"]
    assert r.json()["status"] == "open" and sig["name"] == "A. Admin" and len(sig["seal"]) == 64
    v = (await admin.get(f"/admin/invoices/{inv['invoice_id']}/verify")).json()
    assert v == {"signed": True, "valid": True, "seal": sig["seal"]}
    # frozen after signing
    r = await admin.http.patch(f"/admin/invoices/{inv['invoice_id']}", json=body(org_id))
    assert r.status_code == 409
    assert (await admin.post(f"/admin/invoices/{inv['invoice_id']}/sign", json={"name": "Again"})).status_code == 409
    pub = (await payer.get(f"/api/invoices/{token}")).json()
    assert pub["receiver"]["docket_no"] == "DOC-CO-0132" and pub["signature"]["seal"] == sig["seal"]
    r = await payer.post(f"/api/invoices/{token}/pay", json=pay)
    assert r.status_code == 200 and r.json()["status"] == "paid"
    assert await payer.balance(payer.checking) == "200.0000"
    # a paid invoice cannot be voided
    assert (await admin.post(f"/admin/invoices/{inv['invoice_id']}/void", json={})).status_code == 409


async def test_tampering_breaks_the_seal(new_client, admin, engine):
    owner = await new_client("owner")
    org_id, _, _ = await make_org(owner)
    inv = await draft(admin, org_id)
    await admin.post(f"/admin/invoices/{inv['invoice_id']}/sign", json={"name": "A. Admin"})
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE invoices SET amount=1 WHERE invoice_id=:i"), {"i": inv["invoice_id"]}
        )
    v = (await admin.get(f"/admin/invoices/{inv['invoice_id']}/verify")).json()
    assert v["signed"] is True and v["valid"] is False


async def test_void_blocks_payment_and_numbers_stay_unique(new_client, admin, fund):
    owner, payer = await new_client("owner"), await new_client("payer")
    org_id, _, _ = await make_org(owner)
    await fund(payer, 500)
    a = await draft(admin, org_id)
    await admin.post(f"/admin/invoices/{a['invoice_id']}/sign", json={"name": "A. Admin"})
    assert (await admin.post(f"/admin/invoices/{a['invoice_id']}/void", json={})).json()["status"] == "void"
    r = await payer.post(
        f"/api/invoices/{a['link'].rsplit('/', 1)[1]}/pay", json={"from_account": payer.checking}
    )
    assert r.status_code == 409
    b = await draft(admin, org_id)
    assert (a["number"], b["number"]) == ("INV-0001", "INV-0002")


async def test_sign_needs_receiver_and_valid_lines(new_client, admin):
    owner = await new_client("owner")
    org_id, _, _ = await make_org(owner)
    r = await admin.post("/admin/invoices", json=body(org_id, receiver={}))
    inv = r.json()
    assert (await admin.post(f"/admin/invoices/{inv['invoice_id']}/sign", json={"name": "A. Admin"})).status_code == 400
    bad = await admin.post("/admin/invoices", json=body(org_id, lines=[{"description": "x", "unit_price": "-1"}]))
    assert bad.status_code == 422


async def test_sign_uses_discord_step_up(new_client, engine):
    boss = await discord_admin(new_client, engine)
    owner = await new_client("owner")
    org_id, _, _ = await make_org(owner)
    inv = await draft(boss, org_id)
    path, js = f"/admin/invoices/{inv['invoice_id']}/sign", {"name": "A. Admin"}
    r = await boss.post(path, json=js)
    assert r.status_code == 202 and r.json()["status"] == "step_up_required", r.text
    cid = r.json()["challenge_id"]
    r = await boss.post(
        path, json=js,
        headers={"x-step-up-challenge": cid, "x-step-up-code": dm_code(boss.discord_id)},
    )  # fmt: skip
    assert r.status_code == 200 and r.json()["status"] == "open", r.text


# --- logo ---------------------------------------------------------------------------------


async def test_logo_rules_and_public_serving(new_client, admin):
    owner = await new_client("owner")
    org_id, _, _ = await make_org(owner)
    b64 = lambda b: {"data": base64.b64encode(b).decode()}  # noqa: E731
    for bad in (b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>", b"GIF89a....", b"x" * 300_000):
        r = await admin.post(f"/admin/orgs/{org_id}/logo", json=b64(bad))
        assert r.status_code in (400, 422)  # 422: refused by the request size limit
    assert (await admin.post(f"/admin/orgs/{org_id}/logo", json={"data": "!!notbase64"})).status_code == 400
    inv = await draft(admin, org_id)
    token = inv["link"].rsplit("/", 1)[1]
    assert (await admin.post(f"/admin/orgs/{org_id}/logo", json=b64(PNG))).status_code == 200
    # not served while the invoice is a draft
    assert (await owner.get(f"/api/invoices/{token}/logo")).status_code == 404
    await admin.post(f"/admin/invoices/{inv['invoice_id']}/sign", json={"name": "A. Admin"})
    r = await owner.get(f"/api/invoices/{token}/logo")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff" and r.content == PNG
    assert (await owner.get(f"/api/invoices/{token}")).json()["has_logo"] is True
