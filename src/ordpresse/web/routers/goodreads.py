"""LAN Web UI Router for Goodreads synchronization settings, edition resolution, and queue management."""

from datetime import datetime
import io
import json
import logging
import re
from typing import Optional
import zipfile

from fastapi import APIRouter, HTTPException, Request, Response
import httpx
from pydantic import BaseModel, Field

from ordpresse.db import Database
from ordpresse.net_security import SSRFError, validate_outbound_url
from ordpresse.services.crosspoint_sync import (
    DEFAULT_CROSSPOINT_SYNC_URL,
    format_utc_date_from_timestamp,
    hash_kosync_password,
    parse_crosspoint_timestamp,
)
from ordpresse.web.state import crosspoint_service, goodreads_service

logger = logging.getLogger(__name__)

_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
router = APIRouter()


class GoodreadsConfigPayload(BaseModel):
    enabled: Optional[bool] = None
    cookie_header: Optional[str] = None
    notify_webhook_url: Optional[str] = None
    min_progress_delta: Optional[float] = Field(default=None, ge=0.5, le=50.0)
    start_threshold_pct: Optional[float] = Field(default=None, ge=0.0, le=25.0)
    finish_threshold_pct: Optional[float] = Field(default=None, ge=80.0, le=100.0)
    verify: bool = True


class GoodreadsResolvePayload(BaseModel):
    book_key: str = ""
    partial_md5: str = ""
    title: str = ""
    author: str = ""
    goodreads_book_id: str = Field(..., min_length=1)


class GoodreadsSearchPayload(BaseModel):
    query: str = ""


class GoodreadsWebhookTestPayload(BaseModel):
    notify_webhook_url: Optional[str] = None


class CrossPointConfigPayload(BaseModel):
    crosspoint_enabled: Optional[bool] = None
    crosspoint_url: Optional[str] = None
    crosspoint_username: Optional[str] = None
    crosspoint_password: Optional[str] = None
    crosspoint_auth_key: Optional[str] = None
    crosspoint_poll_seconds: Optional[int] = Field(default=None, ge=30, le=86400)
    verify: bool = True
    sync_now: bool = False


class CrossPointSyncPayload(BaseModel):
    include_old_finished: bool = False
    force_all: bool = False


def _mask_cookie(cookie: str) -> str:
    c = (cookie or "").strip()
    if not c:
        return ""
    if len(c) <= 12:
        return "***"
    return f"{c[:6]}...{c[-6:]} ({len(c)} tegn)"


def extract_cookie_header_from_input(raw: str) -> str:
    """Extract a clean Cookie header value from raw cookies, 'Cookie: ...', or a pasted 'Copy as cURL' command."""
    text = (raw or "").strip()
    if not text:
        return ""

    # 1. Chrome/Firefox "Copy as cURL": -b '...' or -H 'cookie: ...'
    m_b = re.search(r"""(?:^|\s)(?:-b|--cookie)\s+(['"])(.*?)\1""", text, re.S)
    if m_b:
        return m_b.group(2).strip()

    m_h = re.search(r"""(?:-H|--header)\s+(['"])cookie\s*:\s*(.*?)\1""", text, re.I | re.S)
    if m_h:
        return m_h.group(2).strip()

    # 2. Windows cmd cURL with ^ escapes or double quotes: -H "cookie: ..."
    m_cmd = re.search(r"""(?:-H|--header)\s+"cookie\s*:\s*([^"]+)" """, text + " ", re.I)
    if m_cmd:
        return m_cmd.group(1).replace("^", "").strip()

    # 3. Raw "Cookie: ..." header prefix
    if re.match(r"^cookie\s*:", text, re.I):
        return re.sub(r"^cookie\s*:\s*", "", text, flags=re.I).strip()

    return text


def build_goodreads_extension_zip(server_origin: str) -> bytes:
    """Build a minimal Manifest V3 Chrome/Edge/Brave extension ZIP that extracts Goodreads HttpOnly cookies."""
    origin = (server_origin or "http://192.168.50.5:18088").rstrip("/")
    manifest = {
        "manifest_version": 3,
        "name": "Ordpresse Goodreads Cookie-Henter",
        "version": "1.0.0",
        "description": "Henter Goodreads-cookies (inkl. HttpOnly) med ét klik til Den Danske Ordpresse.",
        "permissions": ["cookies", "clipboardWrite"],
        "host_permissions": ["https://*.goodreads.com/*"],
        "action": {
            "default_popup": "popup.html",
            "default_title": "Hent Goodreads-cookie til Ordpresse",
        },
    }
    popup_html = """<!doctype html>
<html lang="da">
<head>
<meta charset="utf-8">
<style>
  body { font-family: system-ui, sans-serif; background: #0f172a; color: #f8fafc; width: 320px; padding: 16px; margin: 0; }
  h3 { margin: 0 0 6px; font-size: 14px; color: #34d399; }
  p { margin: 0 0 12px; font-size: 12px; color: #cbd5e1; line-height: 1.4; }
  button { width: 100%; padding: 9px 12px; border-radius: 8px; border: 1px solid rgba(52,211,153,.4); background: rgba(16,185,129,.2); color: #6ee7b7; font-weight: 600; font-size: 12px; cursor: pointer; }
  button:hover { background: rgba(16,185,129,.3); }
  .secondary { margin-top: 8px; border-color: #334155; background: #1e293b; color: #e2e8f0; }
  #status { margin-top: 10px; font-size: 11px; color: #94a3b8; word-break: break-word; }
</style>
</head>
<body>
  <h3>Ordpresse Goodreads-Henter</h3>
  <p>Læser alle aktive Goodreads-cookies (inkl. HttpOnly-sessionscookies) og kopierer dem til udklipsholderen.</p>
  <button id="copyBtn">Kopier Goodreads Cookie-header</button>
  <button id="openBtn" class="secondary">Åbn Ordpresse Admin</button>
  <div id="status"></div>
  <script src="popup.js"></script>
</body>
</html>
"""
    popup_js = f"""const ORDPRESSE_ADMIN_URL = {json.dumps(origin + "/#tab-admin")};

async function extractAndCopy() {{
  const statusEl = document.getElementById("status");
  try {{
    const all = await chrome.cookies.getAll({{ domain: "goodreads.com" }});
    if (!all || all.length === 0) {{
      statusEl.style.color = "#f87171";
      statusEl.textContent = "Ingen Goodreads-cookies fundet. Log ind på goodreads.com i browseren først.";
      return;
    }}
    const seen = new Map();
    for (const c of all) {{
      if (!seen.has(c.name)) seen.set(c.name, c.value);
    }}
    const hasSession = seen.has("session-id") || seen.has("x-main") || seen.has("at-main");
    const header = Array.from(seen.entries()).map(([k, v]) => `${{k}}=${{v}}`).join("; ");
    await navigator.clipboard.writeText(header);
    statusEl.style.color = hasSession ? "#34d399" : "#fbbf24";
    statusEl.textContent = hasSession
      ? `Kopierede ${{seen.size}} cookies (inkl. HttpOnly session)! Indsæt med Ctrl+V i Ordpresse Admin.`
      : `Kopierede ${{seen.size}} cookies, men ingen aktiv login-session fundet. Er du logget ind på goodreads.com?`;
  }} catch (err) {{
    statusEl.style.color = "#f87171";
    statusEl.textContent = "Fejl: " + err.message;
  }}
}}

document.getElementById("copyBtn").addEventListener("click", extractAndCopy);
document.getElementById("openBtn").addEventListener("click", () => {{
  chrome.tabs.create({{ url: ORDPRESSE_ADMIN_URL }});
}});
extractAndCopy();
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ordpresse-goodreads-extension/manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        zf.writestr("ordpresse-goodreads-extension/popup.html", popup_html)
        zf.writestr("ordpresse-goodreads-extension/popup.js", popup_js)
    return buf.getvalue()


@router.get("/api/v1/goodreads/status")
def get_goodreads_status_admin():
    """Return Goodreads sync configuration (cookie masked), mappings, queue, and Want-to-Read summary."""
    db = Database()
    cfg = db.get_goodreads_config()
    wtr = db.list_goodreads_want_to_read(limit=500)
    mappings = db.list_goodreads_mappings(limit=200)
    queue = db.list_goodreads_queue(limit=100)
    cp_snapshots = db.list_crosspoint_snapshots(limit=100)

    gr_configured = bool(cfg.get("cookie_header"))
    if cfg["enabled"] and cfg.get("session_valid"):
        gr_status = "active"
    elif cfg["enabled"] and gr_configured and not cfg.get("session_valid"):
        gr_status = "expired"
    elif gr_configured:
        gr_status = "inactive"
    else:
        gr_status = "unconfigured"

    cp_configured = bool(cfg.get("crosspoint_username") and cfg.get("crosspoint_auth_key"))
    if cfg.get("crosspoint_enabled") and cp_configured and not cfg.get("crosspoint_last_error"):
        cp_status = "active"
    elif cfg.get("crosspoint_enabled") and cfg.get("crosspoint_last_error"):
        cp_status = "error"
    elif cp_configured:
        cp_status = "inactive"
    else:
        cp_status = "unconfigured"

    return {
        "config": {
            "enabled": cfg["enabled"],
            "has_cookie": gr_configured,
            "goodreads_configured": gr_configured,
            "goodreads_status": gr_status,
            "cookie_preview": _mask_cookie(cfg.get("cookie_header", "")),
            "user_id": cfg.get("user_id", ""),
            "user_name": cfg.get("user_name", ""),
            "session_valid": cfg.get("session_valid", False),
            "last_verified_at": cfg.get("last_verified_at", ""),
            "last_error": cfg.get("last_error", ""),
            "notify_webhook_url": cfg.get("notify_webhook_url", ""),
            "min_progress_delta": cfg.get("min_progress_delta", 5.0),
            "start_threshold_pct": cfg.get("start_threshold_pct", 2.0),
            "finish_threshold_pct": cfg.get("finish_threshold_pct", 98.0),
            "crosspoint_enabled": cfg.get("crosspoint_enabled", False),
            "crosspoint_configured": cp_configured,
            "crosspoint_status": cp_status,
            "crosspoint_url": cfg.get("crosspoint_url", DEFAULT_CROSSPOINT_SYNC_URL),
            "crosspoint_username": cfg.get("crosspoint_username", ""),
            "crosspoint_has_key": bool(cfg.get("crosspoint_auth_key")),
            "crosspoint_poll_seconds": cfg.get("crosspoint_poll_seconds", 300),
            "crosspoint_last_poll_at": cfg.get("crosspoint_last_poll_at", ""),
            "crosspoint_last_error": cfg.get("crosspoint_last_error", ""),
        },
        "want_to_read_count": len(wtr),
        "needs_review_count": sum(1 for m in mappings if m.get("status") == "needs_review"),
        "pending_queue_count": sum(
            1 for q in queue if q.get("status") in ("pending", "needs_auth", "needs_match")
        ),
        "mappings": mappings,
        "queue": queue,
        "crosspoint_books": cp_snapshots,
    }


@router.post("/api/v1/goodreads/config")
async def save_goodreads_config_admin(payload: GoodreadsConfigPayload):
    """Save Goodreads settings/cookie, optionally verify session, refresh Want-to-Read, and flush queue."""
    db = Database()
    cleaned_cookie: Optional[str] = None
    if payload.cookie_header is not None and payload.cookie_header.strip() != "":
        cleaned_cookie = extract_cookie_header_from_input(payload.cookie_header)

    saved = db.save_goodreads_config(
        enabled=payload.enabled,
        cookie_header=cleaned_cookie,
        notify_webhook_url=payload.notify_webhook_url,
        min_progress_delta=payload.min_progress_delta,
        start_threshold_pct=payload.start_threshold_pct,
        finish_threshold_pct=payload.finish_threshold_pct,
    )

    verification = None
    flushed = None
    wtr_count = None

    if payload.verify and saved.get("cookie_header"):
        verification = await goodreads_service.verify_session()
        if verification.get("valid"):
            try:
                wtr_items = await goodreads_service.refresh_want_to_read(force=True)
                wtr_count = len(wtr_items)
            except Exception as exc:
                logger.warning(f"Kunne ikke hente Want-to-Read efter verificering: {exc}")
            flushed = await goodreads_service.flush_queue()
    elif payload.verify and not saved.get("cookie_header"):
        verification = {"valid": False, "error": "Indsæt din Goodreads Cookie-header først."}

    return {
        "status": "ok",
        "verification": verification,
        "want_to_read_count": wtr_count,
        "flushed": flushed,
    }


@router.post("/api/v1/goodreads/verify")
async def verify_goodreads_session_admin():
    """Verify the stored Goodreads session cookie and replay queued events if valid."""
    verification = await goodreads_service.verify_session()
    flushed = None
    if verification.get("valid"):
        flushed = await goodreads_service.flush_queue()
    return {"status": "ok", "verification": verification, "flushed": flushed}


@router.get("/api/v1/goodreads/want-to-read")
def list_want_to_read_admin():
    """List cached Goodreads Want-to-Read shelf books."""
    db = Database()
    return {"items": db.list_goodreads_want_to_read(limit=500)}


@router.post("/api/v1/goodreads/want-to-read/refresh")
async def refresh_want_to_read_admin():
    """Force refresh of the user's Goodreads Want-to-Read ('to-read') shelf."""
    try:
        items = await goodreads_service.refresh_want_to_read(force=True)
    except Exception as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return {"status": "ok", "count": len(items), "items": items}


@router.post("/api/v1/goodreads/mappings/resolve")
async def resolve_goodreads_mapping_admin(payload: GoodreadsResolvePayload):
    """Manually bind a book to a Goodreads edition ID/URL and replay pending sync events."""
    try:
        result = await goodreads_service.bind_manual_edition(
            book_key=payload.book_key,
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
            goodreads_book_id=payload.goodreads_book_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@router.post("/api/v1/goodreads/mappings/{book_key}/search")
async def search_goodreads_mapping_editions_admin(book_key: str, payload: Optional[GoodreadsSearchPayload] = None):
    """Search alternative Goodreads editions for an existing mapping and reopen edition selection."""
    opts = payload or GoodreadsSearchPayload()
    try:
        return await goodreads_service.search_edition_candidates(book_key=book_key, query=opts.query)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/v1/goodreads/webhook/test")
async def test_goodreads_webhook_admin(payload: Optional[GoodreadsWebhookTestPayload] = None):
    """Send a test notification to the configured (or unsaved input) Goodreads webhook URL."""
    opts = payload or GoodreadsWebhookTestPayload()
    cfg = Database().get_goodreads_config()
    url = (opts.notify_webhook_url or cfg.get("notify_webhook_url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Indtast en webhook-URL først.")
    is_real_client = httpx.AsyncClient is _REAL_HTTPX_ASYNC_CLIENT
    try:
        safe_url = validate_outbound_url(url, resolve_dns=is_real_client)
    except SSRFError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            resp = await client.post(
                safe_url,
                json={
                    "event": "goodreads_webhook_test",
                    "source": "ordpresse",
                    "message": "Test-notifikation fra Den Danske Ordpresse",
                    "timestamp": datetime.now().isoformat(),
                },
            )
            resp.raise_for_status()
            return {"status": "ok", "http_status": resp.status_code}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Webhook-test fejlede: {exc}") from exc


@router.post("/api/v1/goodreads/mappings/{book_key}/ignore")
def ignore_goodreads_mapping_admin(book_key: str):
    """Mark a book mapping as ignored so Ordpresse will not sync it to Goodreads."""
    db = Database()
    existing = db.get_goodreads_mapping(book_key=book_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Bog-mapping ikke fundet.")
    updated = db.upsert_goodreads_mapping({"book_key": book_key, "status": "ignored"})
    return {"status": "ok", "mapping": updated}


@router.delete("/api/v1/goodreads/mappings/{book_key}")
def delete_goodreads_mapping_admin(book_key: str):
    """Remove a Goodreads book mapping so it can be re-matched on next sync."""
    db = Database()
    deleted = db.delete_goodreads_mapping(book_key)
    return {"status": "ok", "deleted": deleted}


@router.get("/api/v1/goodreads/extension.zip")
def download_goodreads_extension_zip(request: Request):
    """Download a Manifest V3 browser extension ZIP for 1-click extraction of Goodreads HttpOnly cookies."""
    origin = str(request.base_url).rstrip("/")
    zip_bytes = build_goodreads_extension_zip(origin)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="ordpresse-goodreads-extension.zip"',
        },
    )


@router.post("/api/v1/goodreads/queue/flush")
async def flush_goodreads_queue_admin():
    """Replay all pending/needs_auth/needs_match items in the Goodreads sync queue."""
    res = await goodreads_service.flush_queue()
    return {"status": "ok", **res}


@router.post("/api/v1/goodreads/crosspoint/config")
async def save_crosspoint_config_admin(payload: CrossPointConfigPayload):
    """Save CrossPoint Reader Sync (sync.crosspointreader.com) credentials & optionally test + poll."""
    if payload.crosspoint_url is not None and payload.crosspoint_url.strip():
        try:
            validate_outbound_url(
                payload.crosspoint_url,
                require_https=True,
                resolve_dns=(crosspoint_service.transport is None),
            )
        except SSRFError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    db = Database()
    auth_key: Optional[str] = None
    if payload.crosspoint_auth_key is not None and payload.crosspoint_auth_key.strip():
        auth_key = payload.crosspoint_auth_key.strip().lower()
    elif payload.crosspoint_password is not None and payload.crosspoint_password.strip():
        auth_key = hash_kosync_password(payload.crosspoint_password)

    username_to_save: Optional[str] = None
    if payload.crosspoint_username is not None and payload.crosspoint_username.strip():
        username_to_save = payload.crosspoint_username.strip()

    saved = db.save_goodreads_config(
        crosspoint_enabled=payload.crosspoint_enabled,
        crosspoint_url=payload.crosspoint_url,
        crosspoint_username=username_to_save,
        crosspoint_auth_key=auth_key,
        crosspoint_poll_seconds=payload.crosspoint_poll_seconds,
    )

    verification = None
    poll_result = None
    if payload.verify:
        if not saved.get("crosspoint_username"):
            err = "Indtast dit CrossPoint-brugernavn (x-auth-user)."
            db.save_goodreads_config(crosspoint_last_error=err)
            verification = {"valid": False, "error": err}
        elif not saved.get("crosspoint_auth_key"):
            err = "Indtast din CrossPoint-adgangskode."
            db.save_goodreads_config(crosspoint_last_error=err)
            verification = {"valid": False, "error": err}
        else:
            verification = await crosspoint_service.verify_connection(
                base_url=saved.get("crosspoint_url", DEFAULT_CROSSPOINT_SYNC_URL),
                username=saved["crosspoint_username"],
                auth_key=saved["crosspoint_auth_key"],
            )
            if not verification.get("valid"):
                db.save_goodreads_config(crosspoint_last_error=verification.get("error", ""))
            else:
                db.save_goodreads_config(crosspoint_last_error="")
                if payload.sync_now and saved.get("crosspoint_enabled"):
                    poll_result = await crosspoint_service.poll_and_sync(goodreads_service)

    return {
        "status": "ok",
        "verification": verification,
        "poll": poll_result,
    }


@router.post("/api/v1/goodreads/crosspoint/sync")
async def sync_crosspoint_now_admin(payload: Optional[CrossPointSyncPayload] = None):
    """Trigger an immediate pull from CrossPoint Sync (sync.crosspointreader.com) to Goodreads."""
    opts = payload or CrossPointSyncPayload()
    return await crosspoint_service.poll_and_sync(
        goodreads_service,
        include_old_finished=opts.include_old_finished,
        force_all=opts.force_all,
    )


@router.post("/api/v1/goodreads/crosspoint/books/{document}/sync")
async def sync_single_crosspoint_book_admin(document: str):
    """Force-sync a single CrossPoint snapshot book to Goodreads."""
    db = Database()
    snap = db.get_crosspoint_snapshot(document)
    if not snap:
        raise HTTPException(status_code=404, detail="CrossPoint-bog ikke fundet.")

    cp_status = str(snap.get("status") or "").lower()
    pct = float(snap.get("percentage") or 0.0)
    is_finished = cp_status in ("finished", "completed", "read") or pct >= 98.0
    ts = parse_crosspoint_timestamp(snap.get("remote_timestamp"))
    event_date = format_utc_date_from_timestamp(ts)

    res = await goodreads_service.sync_reading_event(
        partial_md5=snap["document"],
        title=snap.get("title", ""),
        author=snap.get("authors", ""),
        percentage=100.0 if is_finished and pct < 98.0 else pct,
        is_close=True,
        finished=is_finished,
        force=True,
        event_date=event_date,
    )
    if res.get("status") == "synced":
        db.upsert_crosspoint_snapshot({**snap, "synced_to_goodreads": 1})
    return res
