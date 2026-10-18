"""Safety guard: tests only ever run against a database named bank_test."""

import os

import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

url = os.environ.get("BANK_DATABASE_URL", "")
if not url.rstrip("/").endswith("bank_test"):
    raise RuntimeError("refusing to run: BANK_DATABASE_URL must point at bank_test")

from app.db import apply_migrations  # noqa: E402


@pytest_asyncio.fixture(scope="session")
async def engine():
    eng = create_async_engine(url)
    await apply_migrations(eng)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def conn(engine):
    async with engine.connect() as c:
        yield c
        await c.rollback()
