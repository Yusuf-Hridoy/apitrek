"""
FastAPI entry point for the Smart API Testing Assistant web UI.
"""
import hashlib
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse

from web.limiter import limiter
from web.routes.generate import router as generate_router
from web.routes.export import router as export_router
from web.routes import cicd
from web.routes import execute
from web.routes import security
from web.routes import openapi
from web.routes import history
from web.routes import agent
from core.database import init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Smart API Testing Assistant",
    description="AI-powered API test case generator",
    version="1.0.0",
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={
            "detail": "Rate limit exceeded. Please slow down and try again shortly.",
            "limit": str(exc.limit.limit) if getattr(exc, "limit", None) else None,
        },
        headers={"Retry-After": "60"},
    )


# The UI is served same-origin, so CORS is only for local cross-port dev tools.
# Restrict to localhost (any port); a wildcard origin with credentials is invalid.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_methods=["*"],
    allow_headers=["*"],
)

class GuardedStaticFiles(StaticFiles):
    """Never serve a zero-byte asset.

    A 0-rule style.css (seen rarely, ~1 in 15 reloads) means the file on disk
    was empty when served — a half-written deploy/save. Browsers cache CSS
    aggressively, so serving the empty file once can pin an unstyled page.
    A 503 tells the browser to retry on the next load instead.
    """

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        stat = getattr(response, "stat_result", None)
        if stat is not None and getattr(stat, "st_size", 1) == 0:
            return PlainTextResponse(
                "Static asset is empty (still being updated) — please reload.",
                status_code=503,
            )
        return response


app.include_router(generate_router)
app.include_router(export_router)
app.include_router(cicd.router, prefix="/api")
app.include_router(execute.router, prefix="/api")
app.include_router(security.router, prefix="/api")
app.include_router(openapi.router, prefix="/api")
app.include_router(history.router, prefix="/api")
app.include_router(agent.router, prefix="/api")
app.mount("/static", GuardedStaticFiles(directory=str(PROJECT_ROOT / "web" / "static")), name="static")

_STATIC_DIR = PROJECT_ROOT / "web" / "static"
_INDEX_HTML = PROJECT_ROOT / "web" / "templates" / "index.html"


def _asset_version() -> str:
    """Short hash of the static assets so the URL version changes when they do."""
    h = hashlib.md5()
    for name in ("app.js", "style.css", "darkmode.js", "curl.js", "format.js"):
        p = _STATIC_DIR / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:8]


@app.get("/")
async def index(request: Request):
    html = _INDEX_HTML.read_text(encoding="utf-8")
    v = _asset_version()
    html = (
        html
        .replace("/static/app.js", f"/static/app.js?v={v}")
        .replace("/static/style.css", f"/static/style.css?v={v}")
        .replace("/static/darkmode.js", f"/static/darkmode.js?v={v}")
        .replace("/static/curl.js", f"/static/curl.js?v={v}")
        .replace("/static/format.js", f"/static/format.js?v={v}")
    )
    return HTMLResponse(
        html,
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/version")
async def version() -> dict:
    """Which build is live: the deployed commit (back end) and the asset
    hash (front end), so a back-end-only deploy can be confirmed too."""
    return {
        "commit": os.getenv("RENDER_GIT_COMMIT") or "local",
        "assets": _asset_version(),
    }
