"""Safety guard: tests only ever run against a database named bank_test."""

import os

import pytest_asyncio

url = os.environ.get("BANK_DATABASE_URL", "")
if not url.rstrip("/").endswith("bank_test"):
    raise RuntimeError("refusing to run: BANK_DATABASE_URL must point at bank_test")
os.environ.setdefault("BANK_ENVIRONMENT", "test")
os.environ.setdefault("BANK_DEV_LOGIN", "true")
os.environ.setdefault("BANK_ALLOW_PRIVATE_WEBHOOKS", "true")
os.environ.setdefault("BANK_PUBLIC_URL", "http://test")
os.environ.setdefault("BANK_AUTH_RATE_PER_MINUTE", "100000")
os.environ.setdefault(
    "BANK_CARD_KEY", "dGVzdC1jYXJkLWtleS10ZXN0LWNhcmQta2V5LTAwMDAwMDAw"
)  # 32 bytes

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import db  # noqa: E402
from app.main import app  # noqa: E402
from app.services import discord  # noqa: E402
from tests.fakes import DMS  # noqa: E402


@pytest.fixture(autouse=True)
def fake_discord_dm(monkeypatch):
    async def send_dm(discord_id: str, content: str) -> str:
        DMS.append((discord_id, content))
        return discord.DELIVERED

    monkeypatch.setattr(discord, "send_dm", send_dm)


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    # In-process buckets outlive a test; without this, tests that poll the fake DC a lot use up
    # the per-minute budget of whichever tests run next.
    from app import ratelimit

    ratelimit._buckets.clear()


@pytest_asyncio.fixture(scope="session")
async def engine():
    await db.apply_migrations()
    yield db.engine
    await db.engine.dispose()


@pytest_asyncio.fixture
async def conn(engine):
    async with engine.connect() as c:
        yield c
        await c.rollback()


class Client:
    """A browser: its own cookie jar, signed in as `name` via dev login."""

    def __init__(self, name: str):
        self.name = name
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"origin": "http://test"},
        )
        self.me: dict = {}
        self.accounts: dict = {}

    async def start(self) -> "Client":
        r = await self.http.post("/auth/dev-login", json={"name": self.name})
        assert r.status_code == 200, r.text
        self.me = (await self.http.get("/auth/me")).json()
        await self.refresh()
        return self

    async def refresh(self) -> None:
        self.accounts = {
            a["kind"] + ("" if a["owner_kind"] == "customer" else "_" + a["org_name"]): a
            for a in (await self.http.get("/api/accounts")).json()
        }

    @property
    def checking(self) -> str:
        return self.accounts["checking"]["account_id"]

    async def balance(self, account_id: str) -> str:
        await self.refresh()
        return next(
            a["balance"]
            for a in (await self.http.get("/api/accounts")).json()
            if a["account_id"] == account_id
        )

    async def post(self, path, **kw):
        return await self.http.post(path, **kw)

    async def get(self, path, **kw):
        return await self.http.get(path, **kw)


@pytest_asyncio.fixture
async def new_client(engine):
    made: list[Client] = []

    async def make(prefix: str = "u") -> Client:
        import secrets

        c = Client(f"{prefix}_{secrets.token_hex(4)}")
        made.append(c)
        return await c.start()

    yield make
    for c in made:
        await c.http.aclose()


@pytest_asyncio.fixture
async def admin(new_client, engine):
    c = await new_client("admin")
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE customers SET role='admin' WHERE handle=:h"), {"h": c.me["handle"]}
        )
    return c


@pytest_asyncio.fixture
async def fund(admin):
    async def do(client: Client, amount, account_id: str | None = None) -> None:
        await client.refresh()
        dest = account_id or client.checking
        r = await admin.post(
            "/admin/dev/mock-deposit", json={"destination": dest, "amount": str(amount)}
        )
        assert r.status_code == 200 and r.json()["status"] == "credited", r.text

    return do
