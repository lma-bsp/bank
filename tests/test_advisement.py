"""The onboarding advisement: a new customer is not 'advised' until they acknowledge it once."""

from sqlalchemy import text


async def test_new_customer_acknowledges_the_advisement_once(new_client, engine):
    c = await new_client("adv")
    assert c.me["advised"] is False
    cfg = (await c.get("/auth/config")).json()
    assert {"on", "enabled", "weekday", "hour"} <= set(cfg["notes"])

    r = await c.post("/auth/me/advised", json={})
    assert r.status_code == 200 and r.json()["advised"] is True
    assert (await c.get("/auth/me")).json()["advised"] is True

    async with engine.begin() as conn:
        first = (
            await conn.execute(
                text("SELECT advised_ts FROM customers WHERE customer_id=:c"),
                {"c": c.me["customer_id"]},
            )
        ).scalar_one()
        assert first is not None
    # acknowledging again keeps the original time and does not audit twice
    assert (await c.post("/auth/me/advised", json={})).status_code == 200
    async with engine.begin() as conn:
        again = (
            await conn.execute(
                text("SELECT advised_ts FROM customers WHERE customer_id=:c"),
                {"c": c.me["customer_id"]},
            )
        ).scalar_one()
        n = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE action='customer.advised' AND target=:t"
                ),
                {"t": c.me["customer_id"]},
            )
        ).scalar_one()
    assert again == first and n == 1


async def test_advisement_needs_a_session(new_client):
    import httpx

    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": "http://test"},
    ) as http:
        assert (await http.post("/auth/me/advised", json={})).status_code == 401
