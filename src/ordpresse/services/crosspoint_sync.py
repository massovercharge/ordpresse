"""Client and poller for CrossPoint Reader Sync (https://sync.crosspointreader.com)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import logging
import math
from pathlib import Path
import re
import time
from typing import Any, Optional

import httpx

from ordpresse.db import Database
from ordpresse.net_security import SSRFError, validate_outbound_url
from ordpresse.services.goodreads_sync import (
    GoodreadsSyncService,
    evaluate_auto_sync_eligibility,
)

logger = logging.getLogger(__name__)

DEFAULT_CROSSPOINT_SYNC_URL = "https://sync.crosspointreader.com"


class CrossPointAuthError(Exception):
    """Raised when CrossPoint Sync rejects x-auth-user / x-auth-key credentials."""


class CrossPointSyncError(Exception):
    """Raised on HTTP or payload failures when polling CrossPoint Sync."""


def hash_kosync_password(password: str) -> str:
    """Compute the lowercase 32-char MD5 hex auth key expected by KOSync / CrossPoint Sync."""
    return hashlib.md5((password or "").encode("utf-8")).hexdigest().lower()


def normalize_crosspoint_percentage(raw_pct: Any) -> float:
    """Convert CrossPoint/KOSync percentage (0.0..1.0 or 0..100 or '48.5%') into 0.0..100.0."""
    if raw_pct is None or isinstance(raw_pct, bool):
        return 0.0
    if isinstance(raw_pct, str):
        raw_pct = raw_pct.strip().rstrip("%").strip()
        if not raw_pct:
            return 0.0
    try:
        val = float(raw_pct)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(val) or math.isinf(val) or val <= 0.0:
        return 0.0
    if val <= 1.0:
        return round(val * 100.0, 2)
    return round(min(100.0, val), 2)


def parse_crosspoint_timestamp(raw_ts: Any) -> int:
    """Parse seconds, millisecond timestamps (>1e11), or ISO-8601 strings into UTC seconds."""
    if raw_ts is None or isinstance(raw_ts, bool):
        return 0
    if isinstance(raw_ts, (int, float)):
        if math.isnan(raw_ts) or math.isinf(raw_ts) or raw_ts <= 0:
            return 0
        ts_val = int(raw_ts // 1000) if raw_ts > 1e11 else int(raw_ts)
        return ts_val if 0 < ts_val <= 32503680000 else 0
    s = str(raw_ts).strip()
    if not s:
        return 0
    try:
        num = float(s)
        return parse_crosspoint_timestamp(num)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts_val = int(dt.timestamp())
        return ts_val if 0 < ts_val <= 32503680000 else 0
    except Exception:
        return 0


def format_utc_date_from_timestamp(ts: int) -> Optional[str]:
    """Format positive Unix seconds into YYYY-MM-DD UTC string safely."""
    if ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return None


def extract_title_author_from_item(item: dict) -> tuple[str, str]:
    """Resolve clean (title, author) from CrossPoint Sync item metadata or filename fallback."""
    title = str(item.get("title") or "").strip()
    author = str(item.get("authors") or item.get("author") or "").strip()
    filename = str(item.get("filename") or "").strip()

    if not title and filename:
        stem = Path(filename).stem
        if " - " in stem:
            left, right = stem.split(" - ", 1)
            title = left.strip()
            author = author or right.strip()
        elif "_" in stem:
            parts = [p.strip() for p in stem.split("_") if p.strip()]
            if len(parts) >= 2:
                title = " ".join(parts[:-1])
                author = author or parts[-1]
            else:
                title = stem.replace("_", " ").strip()
        else:
            title = stem.strip()

    if "," in author and " and " not in author.lower() and "&" not in author:
        # Handle "Last, First" only when single author
        parts = [p.strip() for p in author.split(",", 1)]
        if len(parts) == 2 and parts[0] and parts[1] and " " not in parts[0]:
            author = f"{parts[1]} {parts[0]}"

    return title, author


class CrossPointSyncService:
    """Polls sync.crosspointreader.com /api/v1/progress and forwards updates to Goodreads & Ordpresse."""

    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self._explicit_db = db
        self._default_db: Optional[Database] = None
        self._poll_lock = asyncio.Lock()
        self.transport = transport

    @property
    def db(self) -> Database:
        if self._explicit_db is not None:
            return self._explicit_db
        from ordpresse import config as _cfg
        if (
            self._default_db is None
            or self._default_db.cache_path != _cfg.CACHE_DB_PATH
            or self._default_db.datasets_path != _cfg.DATASETS_DB_PATH
        ):
            if self._default_db is not None:
                self._default_db.close()
            self._default_db = Database()
        return self._default_db

    def _build_client(self, base_url: str, username: str, auth_key: str) -> httpx.AsyncClient:
        safe_base = validate_outbound_url(
            base_url or DEFAULT_CROSSPOINT_SYNC_URL,
            require_https=True,
            resolve_dns=(self.transport is None),
        ).rstrip("/")
        kwargs: dict[str, Any] = {
            "base_url": safe_base,
            "headers": {
                "x-auth-user": username.strip(),
                "x-auth-key": auth_key.strip().lower(),
                "Accept": "application/json",
                "User-Agent": "DenDanskeOrdpresse/1.6.0",
            },
            "follow_redirects": False,
            "timeout": httpx.Timeout(20.0, connect=10.0),
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(**kwargs)

    async def verify_connection(
        self,
        *,
        base_url: str = DEFAULT_CROSSPOINT_SYNC_URL,
        username: str = "",
        auth_key: str = "",
    ) -> dict:
        """Verify credentials against CrossPoint Sync /api/v1/progress."""
        if not username.strip() or not auth_key.strip():
            return {"valid": False, "error": "Brugernavn og adgangskode/nøgle mangler."}
        try:
            async with self._build_client(base_url, username, auth_key) as client:
                resp = await client.get("/api/v1/progress", params={"limit": 5})
                if resp.status_code in (401, 403):
                    return {"valid": False, "error": "CrossPoint Sync afviste brugernavn eller adgangskode."}
                if resp.status_code >= 400:
                    return {"valid": False, "error": f"CrossPoint Sync svarede med HTTP {resp.status_code}."}
                data = resp.json()
                items = data.get("items") if isinstance(data, dict) else None
                count = len(items) if isinstance(items, list) else 0
                return {"valid": True, "sample_count": count, "url": base_url.rstrip("/")}
        except SSRFError as exc:
            return {"valid": False, "error": str(exc)}
        except Exception as exc:
            logger.warning(f"CrossPoint Sync forbindelsesfejl: {exc}")
            return {"valid": False, "error": "Kunne ikke forbinde til CrossPoint Sync."}

    async def fetch_all_progress(
        self,
        *,
        base_url: str,
        username: str,
        auth_key: str,
        max_pages: int = 10,
    ) -> list[dict]:
        """Paginate GET /api/v1/progress from CrossPoint Sync."""
        all_items: list[dict] = []
        cursor: Optional[str] = None

        async with self._build_client(base_url, username, auth_key) as client:
            for _ in range(max_pages):
                params: dict[str, Any] = {"limit": 100}
                if cursor:
                    params["cursor"] = cursor
                resp = await client.get("/api/v1/progress", params=params)
                if resp.status_code in (401, 403):
                    raise CrossPointAuthError("CrossPoint Sync afviste brugernavn eller adgangskode (401).")
                if resp.status_code >= 400:
                    raise CrossPointSyncError(f"CrossPoint Sync HTTP {resp.status_code}")
                data = resp.json()
                if not isinstance(data, dict):
                    break
                items = data.get("items") or []
                if not isinstance(items, list) or not items:
                    break
                all_items.extend(it for it in items if isinstance(it, dict))
                next_cursor = data.get("next")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = str(next_cursor)

        return all_items

    async def poll_and_sync(
        self,
        goodreads_service: GoodreadsSyncService,
        *,
        hardcover_service: Optional[Any] = None,
        include_old_finished: bool = False,
        force_all: bool = False,
        now_ts: Optional[int] = None,
    ) -> dict:
        """
        Pull latest reading progress from CrossPoint Sync, update local Ordpresse progress,
        and forward changed/active books to Goodreads and (when configured) Hardcover.
        """
        async with self._poll_lock:
            return await self._poll_and_sync_locked(
                goodreads_service,
                hardcover_service=hardcover_service,
                include_old_finished=include_old_finished,
                force_all=force_all,
                now_ts=now_ts,
            )

    async def _poll_and_sync_locked(
        self,
        goodreads_service: GoodreadsSyncService,
        *,
        hardcover_service: Optional[Any] = None,
        include_old_finished: bool = False,
        force_all: bool = False,
        now_ts: Optional[int] = None,
    ) -> dict:
        cfg = self.db.get_goodreads_config()
        if not cfg.get("crosspoint_enabled"):
            return {"status": "disabled"}

        username = cfg.get("crosspoint_username", "").strip()
        auth_key = cfg.get("crosspoint_auth_key", "").strip()
        cp_url = cfg.get("crosspoint_url", DEFAULT_CROSSPOINT_SYNC_URL).strip() or DEFAULT_CROSSPOINT_SYNC_URL

        if not username or not auth_key:
            err = "CrossPoint Sync brugernavn eller adgangskode mangler."
            self.db.save_goodreads_config(crosspoint_last_error=err)
            return {"status": "missing_credentials", "detail": err}

        try:
            items = await self.fetch_all_progress(base_url=cp_url, username=username, auth_key=auth_key)
        except Exception as exc:
            self.db.save_goodreads_config(crosspoint_last_error=str(exc))
            return {"status": "error", "detail": str(exc)}

        current_ts = int(now_ts if now_ts is not None else time.time())
        finish_thresh = float(cfg.get("finish_threshold_pct", 98.0))
        gr_enabled = bool(cfg.get("enabled"))
        hc_enabled = False
        if hardcover_service is not None:
            from ordpresse.services.discovery.store import get_discovery_config

            hc_enabled = bool(get_discovery_config(self.db, include_secrets=True).get("hardcover_api_token"))

        synced_count = 0
        hc_synced_count = 0
        skipped_baseline = 0
        needs_review = 0
        needs_auth = 0
        errors = 0
        unchanged = 0
        queued_backoff_by_key: dict[str, dict[str, Any]] = {}
        for q_it in self.db.list_goodreads_queue(statuses=["pending", "needs_auth"], limit=200):
            qk = str(q_it.get("book_key") or "").strip()
            if qk:
                prev_q = queued_backoff_by_key.get(qk)
                if prev_q is None or int(q_it.get("created_at") or 0) > int(prev_q.get("created_at") or 0):
                    queued_backoff_by_key[qk] = q_it

        for item in items:
            try:
                doc = str(item.get("document") or "").strip().lower()
                if not doc:
                    continue

                title, author = extract_title_author_from_item(item)
                pct = normalize_crosspoint_percentage(item.get("percentage", 0.0))
                cp_status = str(item.get("status") or "").strip().lower()
                is_finished = cp_status in ("finished", "completed", "read") or pct >= finish_thresh
                remote_ts = parse_crosspoint_timestamp(item.get("timestamp"))
                device = str(item.get("device") or item.get("device_id") or "CrossPoint").strip()
                filename = str(item.get("filename") or "").strip()

                # Keep local Ordpresse reading_progress up to date for multi-device KOReader sync
                if title or doc:
                    try:
                        self.db.upsert_reading_progress(
                            partial_md5=doc,
                            title=title,
                            author=author,
                            percentage=pct,
                            xpointer=str(item.get("progress") or ""),
                            device_name=device,
                        )
                    except Exception as exc:
                        logger.warning(f"Kunne ikke opdatere reading_progress for '{doc}': {exc}")

                existing_snap = self.db.get_crosspoint_snapshot(doc)
                existing_mapping = self.db.get_goodreads_mapping(
                    partial_md5=doc,
                    title=title,
                    author=author,
                )
                is_ignored = bool(existing_mapping and existing_mapping.get("status") == "ignored")
                already_active = bool(
                    existing_mapping
                    and existing_mapping.get("status") == "matched"
                    and existing_mapping.get("last_synced_shelf") == "currently-reading"
                )
                is_in_wtr = goodreads_service.is_book_in_want_to_read_cache(
                    title=title,
                    author=author,
                )
                eligible, _, _ = evaluate_auto_sync_eligibility(
                    percentage=pct,
                    cfg=cfg,
                    finished=is_finished,
                    force=force_all,
                    is_in_wtr=is_in_wtr,
                    already_active_on_goodreads=already_active,
                )
                is_old_finished = (
                    not include_old_finished
                    and not force_all
                    and is_finished
                    and remote_ts > 0
                    and (current_ts - remote_ts) > (7 * 86400)
                )
                needs_initial_gr_sync = (
                    gr_enabled
                    and not is_ignored
                    and existing_snap is not None
                    and int(existing_snap.get("synced_to_goodreads") or 0) == 0
                    and not is_old_finished
                    and eligible
                )
                hc_needs_sync = (
                    hc_enabled
                    and not is_ignored
                    and not is_old_finished
                    and (eligible or pct >= 1.0)
                    and hardcover_service.needs_sync(
                        partial_md5=doc,
                        title=title,
                        author=author,
                        percentage=pct,
                        finished=is_finished,
                        cfg=cfg,
                    )
                )
                changed = (
                    force_all
                    or existing_snap is None
                    or needs_initial_gr_sync
                    or hc_needs_sync
                    or remote_ts > int(existing_snap.get("remote_timestamp") or 0)
                    or abs(pct - float(existing_snap.get("percentage") or 0.0)) >= 0.5
                    or cp_status != str(existing_snap.get("status") or "")
                )

                if not changed:
                    unchanged += 1
                    continue

                # Baseline protection: on first sight, avoid spamming Goodreads with >7-day-old finished books
                if existing_snap is None and is_old_finished:
                    self.db.upsert_crosspoint_snapshot({
                        "document": doc,
                        "title": title,
                        "authors": author,
                        "filename": filename,
                        "percentage": pct,
                        "status": cp_status or "finished",
                        "device": device,
                        "remote_timestamp": remote_ts,
                        "synced_to_goodreads": 0,
                    })
                    skipped_baseline += 1
                    continue

                gr_synced_flag = 0
                if is_ignored:
                    gr_synced_flag = 1
                elif gr_enabled and eligible:
                    # Backoff guard: avoid hammering Goodreads every poll cycle for unchanged failing books
                    gr_in_backoff = False
                    if not force_all and existing_snap is not None:
                        snap_unchanged = (
                            abs(pct - float(existing_snap.get("percentage") or 0.0)) < 0.5
                            and cp_status == str(existing_snap.get("status") or "")
                        )
                        q_key = (existing_mapping or {}).get("book_key") or doc
                        q_entry = queued_backoff_by_key.get(str(q_key)) or queued_backoff_by_key.get(doc)
                        if snap_unchanged and q_entry is not None:
                            q_attempts = int(q_entry.get("attempts") or 0)
                            q_created = int(q_entry.get("created_at") or 0)
                            backoff_sec = min(3600, 300 * (2 ** min(q_attempts, 4)))
                            if (current_ts - q_created) < backoff_sec:
                                gr_in_backoff = True
                    if gr_in_backoff and not hc_needs_sync:
                        unchanged += 1
                        continue
                    if gr_in_backoff:
                        gr_synced_flag = int(existing_snap.get("synced_to_goodreads") or 0)
                    else:
                        event_date = format_utc_date_from_timestamp(remote_ts)
                        gr_res = await goodreads_service.sync_reading_event(
                            partial_md5=doc,
                            title=title,
                            author=author,
                            percentage=100.0 if is_finished and pct < finish_thresh else pct,
                            is_close=True,
                            finished=is_finished,
                            force=force_all,
                            event_date=event_date,
                        )
                        st = gr_res.get("status")
                        if st == "synced":
                            if gr_res.get("action") != "debounced":
                                synced_count += 1
                            gr_synced_flag = 1
                        elif st == "needs_review":
                            needs_review += 1
                        elif st == "needs_auth":
                            needs_auth += 1
                        elif st == "ignored":
                            gr_synced_flag = 1
                        elif st == "skipped":
                            gr_synced_flag = 0
                        else:
                            errors += 1

                if hc_enabled and not is_ignored and (eligible or pct >= 1.0) and (not is_old_finished or force_all):
                    try:
                        hc_res = await hardcover_service.sync_reading_event(
                            partial_md5=doc,
                            title=title,
                            author=author,
                            percentage=100.0 if is_finished and pct < finish_thresh else pct,
                            is_close=True,
                            finished=is_finished,
                            force=force_all,
                            event_date=format_utc_date_from_timestamp(remote_ts),
                        )
                        if hc_res.get("status") == "synced" and hc_res.get("action") in ("progress", "finished"):
                            hc_synced_count += 1
                    except Exception as hc_exc:
                        logger.warning(f"Hardcover hook fejl for '{title}': {hc_exc}")

                self.db.upsert_crosspoint_snapshot({
                    "document": doc,
                    "title": title,
                    "authors": author,
                    "filename": filename,
                    "percentage": pct,
                    "status": cp_status or ("finished" if is_finished else "reading"),
                    "device": device,
                    "remote_timestamp": remote_ts,
                    "synced_to_goodreads": gr_synced_flag,
                })
            except Exception as item_exc:
                logger.warning(f"Fejl under behandling af CrossPoint-item {item.get('document')}: {item_exc}")
                errors += 1

        now_iso = datetime.now(timezone.utc).isoformat()
        self.db.save_goodreads_config(
            crosspoint_last_poll_at=now_iso,
            crosspoint_last_error="",
        )
        return {
            "status": "ok",
            "total_items": len(items),
            "synced_to_goodreads": synced_count,
            "synced_to_hardcover": hc_synced_count,
            "skipped_old_baseline": skipped_baseline,
            "unchanged": unchanged,
            "needs_review": needs_review,
            "needs_auth": needs_auth,
            "errors": errors,
            "polled_at": now_iso,
        }
