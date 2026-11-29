"""
FastAPI Server Gateway: Webhooks, REST API, and the multi-page dashboard.
"""

import os
import asyncio
from contextlib import asynccontextmanager
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from patchwork.auth import get_current_user
from patchwork.config import settings
from patchwork.database import init_db
from patchwork.settings_store import load_and_apply
from patchwork.queue.worker import worker
from patchwork.smee_runner import start_smee, stop_smee
from patchwork.gateway.webhook import router as webhook_router
from patchwork.dashboard.api import router as dashboard_router
from patchwork.dashboard.auth_pages import router as auth_router
from patchwork.dashboard.pages import router as pages_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize DB tables, then apply settings saved from the dashboard
    await init_db()
    await load_and_apply()
    # Start background task worker
    worker_task = asyncio.create_task(worker.start())
    # Start automatic Smee webhook runner if configured
    await start_smee()
    try:
        yield
    finally:
        await stop_smee()
        await worker.stop()
        worker_task.cancel()


app = FastAPI(
    title=settings.APP_NAME,
    description="Autonomous CI Self-Healing & PR Remediation Engine",
    version="1.0.0",
    lifespan=lifespan
)

# CORS setup (deny cross-origin credentialed requests by default unless explicitly configured)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=bool(settings.ALLOWED_ORIGINS),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# Static assets for the dashboard shell
static_dir = os.path.join(os.path.dirname(__file__), "..", "dashboard", "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Mount Routers
app.include_router(webhook_router)
app.include_router(dashboard_router)
app.include_router(auth_router)
app.include_router(pages_router)

PUBLIC_PATHS = {"/", "/guide", "/login", "/register", "/healthz", "/health", "/api/v1/webhook"}
PUBLIC_PREFIXES = ("/static",)
_STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def _is_cross_site_request(request: Request) -> bool:
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return True
    expected_host = (request.headers.get("host") or request.url.netloc or "").lower()
    origin = request.headers.get("origin")
    if origin:
        parsed = urlparse(origin)
        if parsed.netloc.lower() != expected_host:
            return True
    referer = request.headers.get("referer")
    if not origin and referer:
        parsed = urlparse(referer)
        if parsed.netloc and parsed.netloc.lower() != expected_host:
            return True
    return False


@app.middleware("http")
async def dashboard_auth(request: Request, call_next):
    """Require authentication for dashboard and API routes (except public/webhook paths) and attach security headers."""
    path = request.url.path
    user = await get_current_user(request)
    if user is None and not _is_public(path):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        return RedirectResponse(f"/login?next={quote(path)}", status_code=303)

    if path != "/api/v1/webhook" and request.method in _STATE_CHANGING_METHODS:
        if _is_cross_site_request(request):
            return JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; "
        "base-uri 'self'; form-action 'self'",
    )
    return response


@app.get("/healthz", tags=["System"])
async def health_check():
    """Health check probe."""
    return {"status": "healthy", "service": "patchwork", "version": "1.0.0"}


@app.get("/health", include_in_schema=False)
async def health_check_alias():
    """Alias for uptime probes that expect /health."""
    return await health_check()
