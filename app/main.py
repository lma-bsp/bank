import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy import text

from app import auth, ratelimit
from app.api import (
    accounts,
    admin,
    admin_invoices,
    admin_treasury,
    admin_views,
    auth_routes,
    business,
    exchange,
    lending,
    merchant,
    rails_api,
    support,
)
from app.api import cards as cards_api
from app.db import SessionLocal, apply_migrations
from app.services import cards, dc_treasury
from app.services.accounts import StepUpRequired

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("bank")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await apply_migrations()
    n = await cards.backfill_pan_hashes()
    if n:
        log.info("hashed %s card numbers that were stored in plaintext", n)
    dc_treasury.register_if_configured()
    yield


app = FastAPI(title="Bank", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.middleware("http")(auth.origin_guard)

# The pages are small inline-module scripts with inline styles, hence 'unsafe-inline' for both;
# every other source is the site itself (plus Google Fonts on the landing page).
CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'"
)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("content-security-policy", CSP)
    response.headers.setdefault("x-frame-options", "DENY")
    response.headers.setdefault("x-content-type-options", "nosniff")
    response.headers.setdefault("referrer-policy", "same-origin")
    response.headers.setdefault("permissions-policy", "camera=(), microphone=(), geolocation=()")
    if request.url.path.startswith(("/api/", "/admin/", "/auth/", "/rail/", "/merchant/")):
        response.headers.setdefault("cache-control", "no-store")
    return response


@app.exception_handler(ratelimit.RateLimited)
async def rate_limited(request, exc: ratelimit.RateLimited):
    from app.services.audit import audit_detached

    # Throttled per bucket and address: a flood is one row a minute, not one per request.
    await audit_detached(
        actor_kind="anonymous",
        actor_id=None,
        action="sec.rate_limited",
        target=exc.bucket,
        detail={"path": request.url.path},
        request=request,
        throttle=f"rl:{exc.bucket}:{auth.client_ip(request)}",
    )
    # Same body and headers as FastAPI's default HTTPException handler.
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(StepUpRequired)
async def step_up_required(_, exc: StepUpRequired):
    # The same request, repeated with X-Step-Up-Challenge and X-Step-Up-Code, goes through.
    return JSONResponse(
        {"status": "step_up_required", "challenge_id": exc.challenge_id, "retry": True},
        status_code=202,
    )


for r in (
    auth_routes.router,
    accounts.router,
    business.router,
    cards_api.router,
    merchant.router,
    lending.router,
    exchange.router,
    rails_api.router,
    support.router,
    admin_views.router,
    admin_treasury.router,
    admin_invoices.router,
    admin.router,
):
    app.include_router(r)


@app.get("/healthz")
async def healthz() -> dict:
    async with SessionLocal() as s:
        await s.execute(text("SELECT 1"))
    return {"ok": True}


# The landing page's runtime (support.js) compiles the page's logic class with `new Function`,
# which needs 'unsafe-eval'. Only this response gets it; the console and everything else keep CSP.
LANDING_CSP = CSP.replace("script-src 'self' 'unsafe-inline'", "script-src 'self' 'unsafe-inline' 'unsafe-eval'")
assert LANDING_CSP != CSP


@app.get("/")
async def landing() -> FileResponse:
    return FileResponse(
        STATIC / "landing.dc.html",
        headers={"cache-control": "no-cache", "content-security-policy": LANDING_CSP},
    )


@app.get("/accounts")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"cache-control": "no-cache"})


@app.get("/app")
async def old_index() -> RedirectResponse:
    # The signed-in app used to live here. Browsers keep the #fragment across the redirect.
    return RedirectResponse("/accounts", status_code=301)


def _page(name: str):
    async def view() -> FileResponse:
        return FileResponse(STATIC / name, headers={"cache-control": "no-cache"})

    return view


app.get("/statements/{token}")(_page("statement.html"))
app.get("/invoice/{token}")(_page("invoice.html"))


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    # Browsers ask for /favicon.ico on their own, even on pages without an icon link.
    return FileResponse(STATIC / "favicon-32.png", media_type="image/png")


@app.get("/static/{name}")
async def static(name: str) -> FileResponse:
    p = (STATIC / name).resolve()
    if p.parent != STATIC.resolve() or not p.is_file():
        raise HTTPException(404)
    # Revalidate every time (a cheap 304 via the ETag). Without it browsers keep serving an old
    # app.css/app.js from their heuristic cache after a deploy.
    return FileResponse(p, headers={"cache-control": "no-cache"})


@app.get("/static/vendor/{name}")
async def static_vendor(name: str) -> FileResponse:
    # Pinned third-party bundles (React, Babel) served from here instead of a CDN so the
    # script-src 'self' CSP holds. The files never change under a given name, so cache hard.
    vendor = STATIC / "vendor"
    p = (vendor / name).resolve()
    if p.parent != vendor.resolve() or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, headers={"cache-control": "public, max-age=31536000, immutable"})
