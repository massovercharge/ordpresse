"""LAN Web UI Router for Goodreads synchronization settings, edition resolution, and queue management."""

from datetime import datetime
import io
import json
import logging
import re
import time
from typing import Any, Optional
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
from ordpresse.services.goodreads_sync import (
    MIN_SESSION_SECONDS,
    SESSION_START_THRESHOLD_PCT,
    WTR_START_THRESHOLD_PCT,
    evaluate_auto_sync_eligibility,
)
from ordpresse.web.routers.opds import _resolve_safe_base_url
from ordpresse.web.state import crosspoint_service, goodreads_service, hardcover_sync_service

logger = logging.getLogger(__name__)

_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
router = APIRouter()


class GoodreadsConfigPayload(BaseModel):
    enabled: Optional[bool] = None
    cookie_header: Optional[str] = None
    notify_webhook_url: Optional[str] = None
    min_progress_delta: Optional[float] = Field(default=None, ge=0.5, le=50.0)
    start_threshold_pct: Optional[float] = Field(default=None, ge=0.0, le=50.0)
    finish_threshold_pct: Optional[float] = Field(default=None, ge=80.0, le=100.0)
    verify: bool = True


class GoodreadsBookActionPayload(BaseModel):
    book_key: str = ""
    partial_md5: str = ""
    title: str = ""
    author: str = ""
    percentage: Optional[float] = None
    finished: Optional[bool] = None
    remote_timestamp: Optional[int] = None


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


def _build_unified_books(
    db: Database,
    cfg: dict,
    mappings: list[dict],
    cp_snapshots: list[dict],
    reading_progress: list[dict],
    wtr_items: list[dict],
    *,
    now_ts: Optional[int] = None,
) -> list[dict]:
    """Merge Goodreads mappings, CrossPoint snapshots, and KOReader progress into one deduplicated lifecycle list."""
    current_ts = int(now_ts if now_ts is not None else time.time())
    finish_thresh = float(cfg.get("finish_threshold_pct", 98.0))

    records: list[dict] = []
    by_book_key: dict[str, int] = {}
    by_md5: dict[str, int] = {}
    by_norm: dict[str, int] = {}

    def _register_keys(
        idx: int,
        *,
        book_key: str = "",
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        matched_title: str = "",
        matched_author: str = "",
    ) -> None:
        ck = (book_key or "").strip()
        if ck and ck not in by_book_key:
            by_book_key[ck] = idx
        cm = (partial_md5 or "").strip().lower()
        if cm and cm not in by_md5:
            by_md5[cm] = idx
        for t, a in ((title, author), (matched_title, matched_author)):
            nk = db.normalize_book_key(t, a)
            if nk and nk not in by_norm:
                by_norm[nk] = idx

    def _find_idx(
        *,
        book_key: str = "",
        partial_md5: str = "",
        title: str = "",
        author: str = "",
    ) -> Optional[int]:
        ck = (book_key or "").strip()
        if ck and ck in by_book_key:
            return by_book_key[ck]
        cm = (partial_md5 or "").strip().lower()
        if cm:
            if cm in by_md5:
                return by_md5[cm]
            if cm in by_book_key:
                return by_book_key[cm]
        nk = db.normalize_book_key(title, author)
        if nk and nk in by_norm:
            return by_norm[nk]
        return None

    # 1. Seed from Goodreads mappings
    for m in mappings:
        title = str(m.get("title") or m.get("matched_title") or "").strip()
        author = str(m.get("author") or m.get("matched_author") or "").strip()
        md5 = str(m.get("partial_md5") or "").strip().lower()
        bkey = str(m.get("book_key") or md5 or db.normalize_book_key(title, author)).strip()
        gr_bid = str(m.get("goodreads_book_id") or "").strip()
        idx = len(records)
        records.append({
            "book_key": bkey,
            "partial_md5": md5,
            "title": title,
            "author": author,
            "matched_title": str(m.get("matched_title") or "").strip(),
            "matched_author": str(m.get("matched_author") or "").strip(),
            "matched_edition": str(m.get("matched_edition") or "").strip(),
            "matched_pages": int(m.get("matched_pages") or 0),
            "matched_year": str(m.get("matched_year") or "").strip(),
            "matched_cover_url": str(m.get("matched_cover_url") or "").strip(),
            "isbn13": str(m.get("isbn13") or "").strip(),
            "goodreads_book_id": gr_bid,
            "has_bound_edition": bool(gr_bid),
            "mapping_status": str(m.get("status") or "").strip(),
            "last_synced_pct": float(m.get("last_synced_pct") or 0.0),
            "last_synced_shelf": str(m.get("last_synced_shelf") or "").strip(),
            "started_at": str(m.get("started_at") or "").strip(),
            "finished_at": str(m.get("finished_at") or "").strip(),
            "rating": int(m.get("rating") or 0),
            "is_reread": bool(m.get("is_reread")),
            "candidates": m.get("candidates") or [],
            "crosspoint_document": "",
            "filename": "",
            "reader_pct": None,
            "reader_status": "",
            "device": "",
            "source": "",
            "remote_timestamp": 0,
            "reader_updated_at": 0,
            "last_sync_at": int(m.get("last_sync_at") or 0),
            "mapping_updated_at": int(m.get("updated_at") or 0),
        })
        _register_keys(
            idx,
            book_key=bkey,
            partial_md5=md5,
            title=title,
            author=author,
            matched_title=str(m.get("matched_title") or ""),
            matched_author=str(m.get("matched_author") or ""),
        )

    # 2. Merge CrossPoint Sync snapshots
    for snap in cp_snapshots:
        doc = str(snap.get("document") or "").strip().lower()
        title = str(snap.get("title") or "").strip()
        author = str(snap.get("authors") or "").strip()
        fn = str(snap.get("filename") or "").strip()
        snap_ts = int(snap.get("remote_timestamp") or snap.get("updated_at") or 0)
        idx = _find_idx(book_key=doc, partial_md5=doc, title=title, author=author)
        if idx is None:
            bkey = doc or db.normalize_book_key(title or fn, author)
            if not bkey:
                continue
            idx = len(records)
            records.append({
                "book_key": bkey,
                "partial_md5": doc,
                "title": title or fn or doc,
                "author": author,
                "matched_title": "",
                "matched_author": "",
                "matched_edition": "",
                "matched_pages": 0,
                "matched_year": "",
                "matched_cover_url": "",
                "isbn13": "",
                "goodreads_book_id": "",
                "has_bound_edition": False,
                "mapping_status": "",
                "last_synced_pct": 0.0,
                "last_synced_shelf": "",
                "started_at": "",
                "finished_at": "",
                "rating": 0,
                "is_reread": False,
                "candidates": [],
                "crosspoint_document": "",
                "filename": "",
                "reader_pct": None,
                "reader_status": "",
                "device": "",
                "source": "",
                "remote_timestamp": 0,
                "reader_updated_at": 0,
                "last_sync_at": 0,
                "mapping_updated_at": 0,
            })
        rec = records[idx]
        if not rec["partial_md5"] and doc:
            rec["partial_md5"] = doc
        if not rec["title"] and (title or fn):
            rec["title"] = title or fn
        if not rec["author"] and author:
            rec["author"] = author
        rec["crosspoint_document"] = doc
        rec["filename"] = fn or rec["filename"]
        rec["reader_pct"] = float(snap.get("percentage") or 0.0)
        rec["reader_status"] = str(snap.get("status") or "reading").strip().lower()
        rec["device"] = str(snap.get("device") or "CrossPoint").strip()
        rec["source"] = "CrossPoint Sync"
        rec["remote_timestamp"] = int(snap.get("remote_timestamp") or 0)
        rec["reader_updated_at"] = snap_ts
        _register_keys(
            idx,
            book_key=rec["book_key"],
            partial_md5=rec["partial_md5"],
            title=rec["title"],
            author=rec["author"],
        )

    # 3. Merge KOReader / local reading_progress
    for prog in reading_progress:
        md5 = str(prog.get("partial_md5") or "").strip().lower()
        pkey = str(prog.get("book_key") or md5).strip()
        title = str(prog.get("title") or "").strip()
        author = str(prog.get("author") or "").strip()
        prog_ts = int(prog.get("updated_at") or 0)
        prog_pct = float(prog.get("percentage") or 0.0)
        prog_dev = str(prog.get("device_name") or "KOReader").strip()
        idx = _find_idx(book_key=pkey, partial_md5=md5, title=title, author=author)
        if idx is None:
            bkey = pkey or db.normalize_book_key(title, author)
            if not bkey:
                continue
            idx = len(records)
            records.append({
                "book_key": bkey,
                "partial_md5": md5,
                "title": title or bkey,
                "author": author,
                "matched_title": "",
                "matched_author": "",
                "matched_edition": "",
                "matched_pages": 0,
                "matched_year": "",
                "matched_cover_url": "",
                "isbn13": "",
                "goodreads_book_id": "",
                "has_bound_edition": False,
                "mapping_status": "",
                "last_synced_pct": 0.0,
                "last_synced_shelf": "",
                "started_at": "",
                "finished_at": "",
                "rating": 0,
                "is_reread": False,
                "candidates": [],
                "crosspoint_document": "",
                "filename": "",
                "reader_pct": None,
                "reader_status": "",
                "device": "",
                "source": "",
                "remote_timestamp": 0,
                "reader_updated_at": 0,
                "last_sync_at": 0,
                "mapping_updated_at": 0,
            })
        rec = records[idx]
        if not rec["partial_md5"] and md5:
            rec["partial_md5"] = md5
        if not rec["title"] and title:
            rec["title"] = title
        if not rec["author"] and author:
            rec["author"] = author

        is_cp_mirror = (
            bool(rec["crosspoint_document"])
            and prog_dev == rec["device"]
            and rec["reader_pct"] is not None
            and abs(float(rec["reader_pct"]) - prog_pct) < 0.05
        )
        if rec["reader_pct"] is None or (prog_ts > rec["reader_updated_at"] and not is_cp_mirror):
            rec["reader_pct"] = prog_pct
            rec["reader_status"] = "finished" if prog_pct >= finish_thresh else "reading"
            rec["device"] = prog_dev
            rec["source"] = "KOReader"
            rec["reader_updated_at"] = prog_ts
        _register_keys(
            idx,
            book_key=rec["book_key"],
            partial_md5=rec["partial_md5"],
            title=rec["title"],
            author=rec["author"],
        )

    # 4. Classify into one clear lifecycle section & compute Danish reasons
    out: list[dict] = []
    for rec in records:
        status = rec["mapping_status"]
        shelf = rec["last_synced_shelf"]
        last_pct = rec["last_synced_pct"]
        reader_pct = float(rec["reader_pct"] if rec["reader_pct"] is not None else last_pct)
        is_in_wtr = bool(
            goodreads_service._match_in_want_to_read(
                wtr_items,
                isbn13=rec["isbn13"],
                title=rec["title"] or rec["matched_title"],
                author=rec["author"] or rec["matched_author"],
            )
        )

        if status == "ignored":
            ui_section = "ignored"
        elif status == "needs_review":
            ui_section = "needs_review"
        elif status == "matched" and shelf == "read":
            ui_section = "finished"
        elif status == "matched" and (shelf == "currently-reading" or last_pct > 0):
            ui_section = "reading"
        else:
            ui_section = "local"

        reason_code = ""
        reason_label = ""
        if ui_section == "local":
            is_finished_reader = rec["reader_status"] in ("finished", "completed", "read") or reader_pct >= finish_thresh
            rem_ts = int(rec["remote_timestamp"] or 0)
            is_old_finished = is_finished_reader and rem_ts > 0 and (current_ts - rem_ts) > (7 * 86400)
            if is_old_finished:
                reason_code = "old_baseline"
                reason_label = "Ældre bog (>7 dage) · synkes kun manuelt"
            else:
                eligible, r_code, r_label = evaluate_auto_sync_eligibility(
                    percentage=reader_pct,
                    cfg=cfg,
                    finished=is_finished_reader,
                    is_in_wtr=is_in_wtr,
                    already_active_on_goodreads=False,
                )
                if not eligible:
                    reason_code = r_code
                    reason_label = r_label
                elif not cfg.get("enabled"):
                    reason_code = "gr_disabled"
                    reason_label = "Goodreads-synk er sat på pause"
                else:
                    reason_code = "awaiting_sync"
                    reason_label = "Afventer næste synk"

        last_activity_at = max(
            int(rec["remote_timestamp"] or 0),
            int(rec["reader_updated_at"] or 0),
            int(rec["last_sync_at"] or 0),
            int(rec["mapping_updated_at"] or 0),
        )
        display_pct = round(rec["reader_pct"] if rec["reader_pct"] is not None else last_pct, 1)

        out.append({
            **rec,
            "ui_section": ui_section,
            "reason_code": reason_code,
            "reason_label": reason_label,
            "in_want_to_read": is_in_wtr,
            "display_pct": display_pct,
            "last_activity_at": last_activity_at,
        })

    out.sort(key=lambda x: (int(x.get("last_activity_at") or 0), str(x.get("title") or "").lower()), reverse=True)
    return out


@router.get("/api/v1/goodreads/status")
def get_goodreads_status_admin():
    """Return Goodreads sync configuration (cookie masked), unified books, mappings, queue, and Want-to-Read summary."""
    with Database() as db:
        cfg = db.get_goodreads_config()
        wtr = db.list_goodreads_want_to_read(limit=500)
        mappings = db.list_goodreads_mappings(limit=200)
        queue = db.list_goodreads_queue(limit=100)
        cp_snapshots = db.list_crosspoint_snapshots(limit=100)
        reading_progress = db.list_reading_progress(limit=200)
        unified_books = _build_unified_books(db, cfg, mappings, cp_snapshots, reading_progress, wtr)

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

    start_thresh = float(cfg.get("start_threshold_pct", 10.0))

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
            "start_threshold_pct": start_thresh,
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
        "smart_sync_rules": {
            "start_threshold_pct": start_thresh,
            "wtr_start_threshold_pct": min(WTR_START_THRESHOLD_PCT, start_thresh),
            "session_start_threshold_pct": min(SESSION_START_THRESHOLD_PCT, start_thresh),
            "min_session_minutes": MIN_SESSION_SECONDS // 60,
            "finish_threshold_pct": float(cfg.get("finish_threshold_pct", 98.0)),
        },
        "want_to_read_count": len(wtr),
        "needs_review_count": sum(1 for b in unified_books if b["ui_section"] == "needs_review"),
        "reading_count": sum(1 for b in unified_books if b["ui_section"] == "reading"),
        "local_count": sum(1 for b in unified_books if b["ui_section"] == "local"),
        "finished_count": sum(1 for b in unified_books if b["ui_section"] == "finished"),
        "ignored_count": sum(1 for b in unified_books if b["ui_section"] == "ignored"),
        "pending_queue_count": sum(
            1 for q in queue if q.get("status") in ("pending", "needs_auth", "needs_match")
        ),
        "books": unified_books,
        "mappings": mappings,
        "queue": queue,
        "crosspoint_books": cp_snapshots,
    }


@router.post("/api/v1/goodreads/config")
async def save_goodreads_config_admin(payload: GoodreadsConfigPayload):
    """Save Goodreads settings/cookie, optionally verify session, refresh Want-to-Read, and flush queue."""
    if payload.notify_webhook_url is not None and payload.notify_webhook_url.strip():
        is_real_client = httpx.AsyncClient is _REAL_HTTPX_ASYNC_CLIENT
        try:
            validate_outbound_url(payload.notify_webhook_url.strip(), resolve_dns=is_real_client)
        except SSRFError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    cleaned_cookie: Optional[str] = None
    if payload.cookie_header is not None and payload.cookie_header.strip() != "":
        cleaned_cookie = extract_cookie_header_from_input(payload.cookie_header)

    with Database() as db:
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
    with Database() as db:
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
    with Database() as db:
        cfg = db.get_goodreads_config()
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
    with Database() as db:
        existing = db.get_goodreads_mapping(book_key=book_key)
        if not existing:
            raise HTTPException(status_code=404, detail="Bog-mapping ikke fundet.")
        updated = db.upsert_goodreads_mapping({"book_key": book_key, "status": "ignored"})
        db.clear_goodreads_queue_for_book(book_key)
    return {"status": "ok", "mapping": updated}


@router.post("/api/v1/goodreads/books/sync")
async def sync_unified_book_admin(payload: GoodreadsBookActionPayload):
    """Force-sync any book from the unified overview (CrossPoint, KOReader, or mapping) to Goodreads."""
    with Database() as db:
        existing = db.get_goodreads_mapping(
            book_key=payload.book_key,
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
        )
        if existing and existing.get("status") == "ignored":
            if str(existing.get("goodreads_book_id") or "").strip():
                db.upsert_goodreads_mapping({"book_key": existing["book_key"], "status": "matched"})
            else:
                db.delete_goodreads_mapping(existing["book_key"])
            existing = db.get_goodreads_mapping(book_key=existing["book_key"])

        md5 = (payload.partial_md5 or (existing or {}).get("partial_md5") or "").strip().lower()
        snap = db.get_crosspoint_snapshot(md5 or payload.book_key) if (md5 or payload.book_key) else None
        prog = db.find_reading_progress(partial_md5=md5, title=payload.title, author=payload.author)
        finish_thresh = float(db.get_goodreads_config().get("finish_threshold_pct", 98.0))

    title = payload.title or (existing or {}).get("title") or (snap or {}).get("title") or (prog or {}).get("title") or ""
    author = payload.author or (existing or {}).get("author") or (snap or {}).get("authors") or (prog or {}).get("author") or ""
    if not md5 and not title:
        raise HTTPException(status_code=400, detail="Mangler partial_md5 eller bogtitel.")

    if payload.percentage is not None:
        pct = float(payload.percentage)
    elif snap is not None:
        pct = float(snap.get("percentage") or 0.0)
    elif prog is not None:
        pct = float(prog.get("percentage") or 0.0)
    else:
        pct = float((existing or {}).get("last_synced_pct") or 0.0)

    cp_status = str((snap or {}).get("status") or "").lower()
    is_finished = (
        bool(payload.finished)
        if payload.finished is not None
        else (cp_status in ("finished", "completed", "read") or pct >= finish_thresh)
    )
    ts = parse_crosspoint_timestamp(payload.remote_timestamp or (snap or {}).get("remote_timestamp"))
    event_date = format_utc_date_from_timestamp(ts)

    res = await goodreads_service.sync_reading_event(
        partial_md5=md5,
        title=title,
        author=author,
        percentage=100.0 if is_finished and pct < finish_thresh else pct,
        is_close=True,
        finished=is_finished,
        force=True,
        event_date=event_date,
    )
    if res.get("status") == "synced" and snap:
        with Database() as db:
            db.upsert_crosspoint_snapshot({**snap, "synced_to_goodreads": 1})
    try:
        res["hardcover"] = await hardcover_sync_service.sync_reading_event(
            partial_md5=md5,
            title=title,
            author=author,
            percentage=100.0 if is_finished and pct < finish_thresh else pct,
            is_close=True,
            finished=is_finished,
            force=True,
            event_date=event_date,
        )
    except Exception as exc:
        res["hardcover"] = {"status": "error", "detail": str(exc)[:200]}
    return res


@router.post("/api/v1/goodreads/books/ignore")
def ignore_unified_book_admin(payload: GoodreadsBookActionPayload):
    """Ignore any book (already mapped or local-only) so it never auto-syncs to Goodreads."""
    with Database() as db:
        existing = db.get_goodreads_mapping(
            book_key=payload.book_key,
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
        )
        if not existing and not payload.book_key.strip() and not payload.partial_md5.strip() and not payload.title.strip():
            raise HTTPException(status_code=400, detail="Mangler bog-identifikator.")
        upsert_data = {
            "book_key": (existing or {}).get("book_key") or payload.book_key,
            "partial_md5": payload.partial_md5 or (existing or {}).get("partial_md5", ""),
            "title": payload.title or (existing or {}).get("title", ""),
            "author": payload.author or (existing or {}).get("author", ""),
            "status": "ignored",
        }
        updated = db.upsert_goodreads_mapping(upsert_data)
        db.clear_goodreads_queue_for_book(updated["book_key"])
    return {"status": "ok", "mapping": updated}


@router.post("/api/v1/goodreads/books/restore")
def restore_unified_book_admin(payload: GoodreadsBookActionPayload):
    """Restore an ignored book or cancel an edition switch back to its previous state."""
    with Database() as db:
        existing = db.get_goodreads_mapping(
            book_key=payload.book_key,
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
        )
        if not existing:
            raise HTTPException(status_code=404, detail="Bog-mapping ikke fundet.")
        if str(existing.get("goodreads_book_id") or "").strip():
            updated = db.upsert_goodreads_mapping({"book_key": existing["book_key"], "status": "matched"})
            return {"status": "ok", "restored_to": "matched", "mapping": updated}
        deleted = db.delete_goodreads_mapping(existing["book_key"])
    return {"status": "ok", "restored_to": "local", "deleted": deleted}


@router.delete("/api/v1/goodreads/mappings/{book_key}")
def delete_goodreads_mapping_admin(book_key: str):
    """Remove a Goodreads book mapping so it can be re-matched on next sync."""
    with Database() as db:
        deleted = db.delete_goodreads_mapping(book_key)
    return {"status": "ok", "deleted": deleted}


@router.get("/api/v1/goodreads/extension.zip")
def download_goodreads_extension_zip(request: Request):
    """Download a Manifest V3 browser extension ZIP for 1-click extraction of Goodreads HttpOnly cookies."""
    origin = _resolve_safe_base_url(request)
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
    with Database() as db:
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
                        poll_result = await crosspoint_service.poll_and_sync(
                            goodreads_service,
                            hardcover_service=hardcover_sync_service,
                        )

    return {
        "status": "ok",
        "verification": verification,
        "poll": poll_result,
    }


@router.post("/api/v1/goodreads/crosspoint/sync")
async def sync_crosspoint_now_admin(payload: Optional[CrossPointSyncPayload] = None):
    """Trigger an immediate pull from CrossPoint Sync (sync.crosspointreader.com) to Goodreads & Hardcover."""
    opts = payload or CrossPointSyncPayload()
    return await crosspoint_service.poll_and_sync(
        goodreads_service,
        hardcover_service=hardcover_sync_service,
        include_old_finished=opts.include_old_finished,
        force_all=opts.force_all,
    )


@router.post("/api/v1/goodreads/crosspoint/books/{document}/sync")
async def sync_single_crosspoint_book_admin(document: str):
    """Force-sync a single CrossPoint snapshot book to Goodreads."""
    with Database() as db:
        snap = db.get_crosspoint_snapshot(document)
        if not snap:
            raise HTTPException(status_code=404, detail="CrossPoint-bog ikke fundet.")
        gr_cfg = db.get_goodreads_config()

    finish_thresh = float(gr_cfg.get("finish_threshold_pct", 98.0))
    cp_status = str(snap.get("status") or "").lower()
    pct = float(snap.get("percentage") or 0.0)
    is_finished = cp_status in ("finished", "completed", "read") or pct >= finish_thresh
    ts = parse_crosspoint_timestamp(snap.get("remote_timestamp"))
    event_date = format_utc_date_from_timestamp(ts)

    res = await goodreads_service.sync_reading_event(
        partial_md5=snap["document"],
        title=snap.get("title", ""),
        author=snap.get("authors", ""),
        percentage=100.0 if is_finished and pct < finish_thresh else pct,
        is_close=True,
        finished=is_finished,
        force=True,
        event_date=event_date,
    )
    if res.get("status") == "synced":
        with Database() as db:
            db.upsert_crosspoint_snapshot({**snap, "synced_to_goodreads": 1})
    try:
        res["hardcover"] = await hardcover_sync_service.sync_reading_event(
            partial_md5=snap["document"],
            title=snap.get("title", ""),
            author=snap.get("authors", ""),
            percentage=100.0 if is_finished and pct < finish_thresh else pct,
            is_close=True,
            finished=is_finished,
            force=True,
            event_date=event_date,
        )
    except Exception as exc:
        res["hardcover"] = {"status": "error", "detail": str(exc)[:200]}
    return res
