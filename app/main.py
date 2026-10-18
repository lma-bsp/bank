import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import text

from app import auth
from app.api import accounts, admin, auth_routes, business, cards, lending, merchant, rails_api
from app.db import SessionLocal, apply_migrations
from app.services import dc_treasury

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("bank")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await apply_migrations()
    dc_treasury.register_if_configured()
    yield


app = FastAPI(title="Bank", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.middleware("http")(auth.origin_guard)

for r in (
    auth_routes.router,
    accounts.router,
    business.router,
    cards.router,
    merchant.router,
    lending.router,
    rails_api.router,
    admin.router,
):
    app.include_router(r)


@app.get("/healthz")
async def healthz() -> dict:
    async with SessionLocal() as s:
        await s.execute(text("SELECT 1"))
    return {"ok": True}


@app.get("/")
async def landing() -> FileResponse:
    return FileResponse(STATIC / "landing.dc.html", headers={"cache-control": "no-cache"})


@app.get("/app")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"cache-control": "no-cache"})


def _page(name: str):
    async def view() -> FileResponse:
        return FileResponse(STATIC / name, headers={"cache-control": "no-cache"})

    return view


app.get("/statements/{token}")(_page("statement.html"))
app.get("/invoice/{token}")(_page("invoice.html"))


@app.get("/static/{name}")
async def static(name: str) -> FileResponse:
    p = (STATIC / name).resolve()
    if p.parent != STATIC.resolve() or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p)
