"""FastAPI application for Den Danske Ordpresse with modular routers and Two-Zone defense."""

import asyncio
from contextlib import asynccontextmanager
import hmac
import logging
from pathlib import Path
import re
import time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ordpresse import __version__
from ordpresse.db import Database
from ordpresse.web.plugin_store import get_plugin_by_id
from ordpresse.sources.rate_limiter import coordinator
from ordpresse.web.auth import (
    is_external_request,
    is_lan_auth_bypassed,
    verify_session_token,
)
from ordpresse.web.routers import (
    books,
    build,
    discovery,
    goodreads,
    keys,
    koreader,
    opds,
    pages,
    preview,
    store,
)
from ordpresse.web.routers.build import submit_cache
from ordpresse.web.state import (
    ACTIVE_BUILDS,
    BuildJob,
    CacheSubmitPayload,
    ChangePasswordPayload,
    ProvisionKeyPayload,
    crosspoint_service,
    goodreads_service,
    mirror_prober,
    templates,
)

logger = logging.getLogger(__name__)

_BOOKMARKLET_PATH_RE = re.compile(r"^/api/(?:build|jobs)/([^/]+)/(?:missing-words|skip-queue)$")


def _has_valid_worker_token(request: Request, path: str) -> bool:
    """Lyn-Henter (bookmarklet on ordnet.dk) has no session cookie; accept a per-build token instead."""
    token = request.headers.get("x-ordpresse-token", "")
    if not token:
        return False
    m = _BOOKMARKLET_PATH_RE.match(path)
    if m:
        job = ACTIVE_BUILDS.get(m.group(1))
        return bool(job and hmac.compare_digest(token, job.worker_token))
    if path.rstrip("/") == "/api/cache/submit":
        return any(hmac.compare_digest(token, j.worker_token) for j in list(ACTIVE_BUILDS.values()))
    return False


async def _crosspoint_poll_loop():
    """Periodically poll sync.crosspointreader.com, flush pending Goodreads queue, and keep cookies fresh."""
    last_run = 0.0
    last_queue_flush = 0.0
    last_gr_heartbeat = time.monotonic()
    while True:
        try:
            await asyncio.sleep(30)
            with Database() as db:
                cfg = db.get_goodreads_config()
                has_pending_queue = bool(
                    db.list_goodreads_queue(statuses=["pending"], limit=1)
                )
            now = time.monotonic()
            if (
                cfg.get("enabled")
                and cfg.get("cookie_header")
                and cfg.get("session_valid")
                and (now - last_gr_heartbeat >= 86400)
            ):
                last_gr_heartbeat = now
                try:
                    await goodreads_service.verify_session()
                except Exception as hb_exc:
                    logger.warning(f"Goodreads daglig keep-alive heartbeat fejlede: {hb_exc}")

            if (
                cfg.get("enabled")
                and cfg.get("cookie_header")
                and cfg.get("session_valid")
                and has_pending_queue
                and (now - last_queue_flush >= 300)
            ):
                last_queue_flush = now
                try:
                    await goodreads_service.flush_queue(respect_backoff=True)
                except Exception as fl_exc:
                    logger.warning(f"Goodreads automatisk queue-flush fejlede: {fl_exc}")

            if not cfg.get("crosspoint_enabled"):
                continue
            interval = max(30, int(cfg.get("crosspoint_poll_seconds") or 300))
            if now - last_run >= interval:
                last_run = now
                from ordpresse.web.state import hardcover_sync_service

                await crosspoint_service.poll_and_sync(
                    goodreads_service,
                    hardcover_service=hardcover_sync_service,
                )
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning(f"CrossPoint baggrundspolling fejl: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        with Database() as db:
            purged = db.clean_corrupted_cached_definitions()
        if purged > 0:
            logger.info(f"Startup: Cleaned {purged} corrupted definition entries from cache.sqlite3")
    except Exception as e:
        logger.warning(f"Startup cache cleanup warning: {e}")
    poll_task = asyncio.create_task(_crosspoint_poll_loop())
    try:
        yield
    finally:
        poll_task.cancel()
        try:
            await poll_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="Den Danske Ordpresse",
    description="Historisk og moderne dansk StarDict-ordbogsbygger til KOReader",
    version=__version__,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://ordnet.dk", "https://www.ordnet.dk"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Ordpresse-Token"],
)

static_path = Path(__file__).parent / "static"
static_path.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_path)), name="static")


@app.middleware("http")
async def enforce_two_zone_boundary_and_auth(request: Request, call_next):
    """
    Two-Zone Defense-in-Depth Middleware:
    - Layer 1 (External / Cloudflare Tunnel): ONLY /api/v1/koreader/lookup is accessible.
      All other endpoints return HTTP 404 Not Found.
    - Layer 2 (LAN Zone): Requires admin password login via session cookie for management UI/APIs.
    """
    path = request.url.path
    clean_path = path.rstrip("/")
    is_opds_or_lookup = (
        clean_path in (
            "/api/v1/koreader/lookup",
            "/api/v1/koreader/laundry",
            "/api/v1/koreader/sync/progress",
            "/api/v1/koreader/udklip/sync",
            "/api/v1/koreader/articles",
            "/opds",
            "/api/v1/opds",
            "/opds/articles",
            "/api/v1/opds/articles",
            "/opds/opensearch.xml",
            "/api/v1/opds/opensearch.xml",
            "/opds/search",
            "/opds/recent",
            "/opds/all",
            "/opds/reading",
            "/opds/authors",
            "/opds/author",
            "/opds/letters",
            "/opds/formats",
        )
        or path.startswith("/api/v1/koreader/articles/")
        or path.startswith("/api/v1/koreader/goodreads/")
        or path.startswith("/api/v1/koreader/dictionary/")
        or path.startswith("/opds/download/")
        or path.startswith("/opds/articles/download/")
        or path.startswith("/opds/letter/")
        or path.startswith("/opds/format/")
        or path.startswith("/opds/cover/")
    )

    # Layer 1: Strict External Zone Boundary
    if is_external_request(request):
        if not is_opds_or_lookup:
            resp = PlainTextResponse("Not Found", status_code=404)
        else:
            resp = await call_next(request)
    elif is_lan_auth_bypassed(request) or request.method == "OPTIONS":
        resp = await call_next(request)
    elif _has_valid_worker_token(request, path):
        resp = await call_next(request)
    elif path.startswith("/static/") or path == "/sw.js":
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-cache"
    elif (
        path in ("/login", "/logout", "/health")
        or clean_path == "/api/books"
        or path.startswith("/api/books/")
        or is_opds_or_lookup
    ):
        resp = await call_next(request)
    else:
        session_cookie = request.cookies.get("ordpresse_session")
        if session_cookie and verify_session_token(session_cookie):
            resp = await call_next(request)
        elif path == "/" or ("text/html" in request.headers.get("accept", "") and not path.startswith("/api/")):
            resp = RedirectResponse(url="/login", status_code=302)
        else:
            resp = JSONResponse(status_code=401, content={"detail": "Kræver godkendelse."})

    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'self'")
    return resp


# Include modular routers
app.include_router(pages.router)
app.include_router(preview.router)
app.include_router(build.router)
app.include_router(keys.router)
app.include_router(store.router)
app.include_router(books.router)
app.include_router(opds.router)
app.include_router(koreader.router)
app.include_router(goodreads.router)
app.include_router(discovery.router)

# Re-exports for backward compatibility and test monkeypatching
__all__ = [
    "app",
    "Database",
    "get_plugin_by_id",
    "templates",
    "ACTIVE_BUILDS",
    "BuildJob",
    "CacheSubmitPayload",
    "ProvisionKeyPayload",
    "ChangePasswordPayload",
    "coordinator",
    "submit_cache",
    "mirror_prober",
]
