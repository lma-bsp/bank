from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.db import SessionLocal, apply_migrations


@asynccontextmanager
async def lifespan(_: FastAPI):
    await apply_migrations()
    yield


app = FastAPI(title="Bank", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict:
    async with SessionLocal() as s:
        await s.execute(text("SELECT 1"))
    return {"ok": True}
