"""Router for HTML pages, login, session auth, stats, and healthcheck."""

from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from ordpresse import __version__
from ordpresse.config import (
    CACHE_DB_PATH,
    DATASETS_DB_PATH,
    DEFAULT_BOOKNAME,
    get_public_url,
)
from ordpresse.db import Database
from ordpresse.web.auth import (
    LOGIN_RATE_LIMITER,
    ORDPRESSE_ADMIN_PASSWORD,
    create_session_token,
    get_client_ip,
    is_external_request,
    is_https_request,
    verify_session_token,
)
from ordpresse.web.plugin_builder import PLUGIN_RELEASE_NOTES, PLUGIN_VERSION
from ordpresse.web.plugin_store import get_catalog_json
from ordpresse.web.state import ChangePasswordPayload, templates

router = APIRouter()


@router.get("/sw.js")
def service_worker():
    """Serve the minimal PWA Service Worker at root scope (LAN-only via Layer 1)."""
    sw_path = Path(__file__).parent.parent / "static" / "pwa" / "sw.js"
    return FileResponse(
        path=str(sw_path),
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )


@router.get("/health")
def healthcheck():
    """Healthcheck endpoint for Docker and monitoring."""
    return {
        "status": "ok",
        "version": __version__,
        "datasets_ready": DATASETS_DB_PATH.exists(),
        "cache_ready": CACHE_DB_PATH.exists(),
    }


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Render the LAN login screen."""
    if not is_external_request(request):
        cookie = request.cookies.get("ordpresse_session")
        if cookie and verify_session_token(cookie):
            return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": None},
    )


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, password: str = Form("")):
    """Verify admin password (from database or environment) and issue signed session cookie."""
    client_ip = get_client_ip(request)
    if LOGIN_RATE_LIMITER.is_blocked(client_ip):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "For mange fejlede loginforsøg. Prøv igen senere."},
            status_code=429,
        )

    with Database() as db:
        if db.verify_admin_password(password, fallback_password=ORDPRESSE_ADMIN_PASSWORD):
            LOGIN_RATE_LIMITER.clear(client_ip)
            token = create_session_token(db)
            resp = RedirectResponse(url="/", status_code=303)
            resp.set_cookie(
                key="ordpresse_session",
                value=token,
                max_age=30 * 86400,
                httponly=True,
                samesite="lax",
                secure=is_https_request(request),
            )
            return resp

    LOGIN_RATE_LIMITER.record_failure(client_ip)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": "Forkert adgangskode"},
        status_code=401,
    )


@router.post("/logout")
async def logout():
    """Clear session cookie and redirect to login."""
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(key="ordpresse_session")
    return resp


@router.get("/", response_class=HTMLResponse)
async def index_page(request: Request):
    """Render the main dashboard."""
    datasets_ready = DATASETS_DB_PATH.exists() and DATASETS_DB_PATH.stat().st_size > 1024
    cache_ready = CACHE_DB_PATH.exists()
    public_url = get_public_url() or str(request.base_url).rstrip("/")
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "version": __version__,
            "plugin_version": PLUGIN_VERSION,
            "plugin_release_notes": PLUGIN_RELEASE_NOTES,
            "store_catalog": get_catalog_json(),
            "datasets_ready": datasets_ready,
            "cache_ready": cache_ready,
            "default_bookname": DEFAULT_BOOKNAME,
            "public_url": public_url,
        },
    )


@router.get("/api/stats")
def get_stats():
    """Get system and dataset status."""
    return {
        "datasets_sqlite_exists": DATASETS_DB_PATH.exists(),
        "datasets_sqlite_size_mb": round(DATASETS_DB_PATH.stat().st_size / (1024 * 1024), 2)
        if DATASETS_DB_PATH.exists()
        else 0,
        "cache_sqlite_exists": CACHE_DB_PATH.exists(),
        "cache_sqlite_size_mb": round(CACHE_DB_PATH.stat().st_size / (1024 * 1024), 2)
        if CACHE_DB_PATH.exists()
        else 0,
    }


@router.post("/api/v1/auth/change-password")
def change_admin_password_endpoint(payload: ChangePasswordPayload, request: Request):
    """Update administrator password in database (LAN-Only, session protected)."""
    if payload.new_password != payload.confirm_password:
        raise HTTPException(status_code=400, detail="De to nye adgangskoder stemmer ikke overens.")

    with Database() as db:
        if not db.verify_admin_password(payload.current_password, fallback_password=ORDPRESSE_ADMIN_PASSWORD):
            raise HTTPException(status_code=400, detail="Den nuværende adgangskode er forkert.")

        db.set_admin_password(payload.new_password)
        fresh_token = create_session_token(db)
    resp = JSONResponse({"status": "ok", "message": "Adgangskoden er opdateret!"})
    resp.set_cookie(
        key="ordpresse_session",
        value=fresh_token,
        max_age=30 * 86400,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
    )
    return resp

