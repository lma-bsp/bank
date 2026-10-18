from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.api import demo
from app.config import settings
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


if settings.environment == "dev":
    app.include_router(demo.router)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(Path(__file__).parent / "static" / "index.html")
