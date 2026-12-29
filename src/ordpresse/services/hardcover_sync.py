"""Outbound Hardcover.app GraphQL sync for reading progress and 'mark as read' actions."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from difflib import SequenceMatcher
import logging
import re
import time
from typing import Any, Optional

import httpx

from ordpresse.db import Database
from ordpresse.services.discovery.enrichment import (
    _UA,
    _author_match_score,
    _extract_hardcover_author,
    fetch_hardcover_book,
)
from ordpresse.services.discovery.store import (
    _author_tokens_match,
    _extract_title_ordinals,
    _fold_text,
    _has_distinct_subtitle,
    get_discovery_config,
)

logger = logging.getLogger(__name__)

HARDCOVER_GRAPHQL_URL = "https://api.hardcover.app/v1/graphql"
_LIBRARY_CACHE_TTL_SEC = 60.0
_NOT_FOUND_COOLDOWN_SEC = 86400.0


def _auth_header(token: str) -> str:
    clean = (token or "").strip()
    return clean if clean.lower().startswith("bearer ") else f"Bearer {clean}"


def _norm_title_cmp(title: str) -> str:
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(title or ""))
    if ":" in s:
        main, sub = s.split(":", 1)
        s = f"{main.strip()} {sub.strip()}" if _has_distinct_subtitle(sub.strip()) else main.strip()
    return _fold_text(s)


def _match_in_user_library(
    library_items: list[dict[str, Any]],
    title: str,
    author: str = "",
) -> Optional[dict[str, Any]]:
    """Fuzzy-match a local book against the user's Hardcover library (checks both book & edition title)."""
    target_full = _fold_text(title)
    target_core = _norm_title_cmp(title)
    if not target_core and not target_full:
        return None
    target_ordinals = _extract_title_ordinals(title)
    target_author = (author or "").strip()

    best_score: tuple[float, int] = (0.0, 0)
    best_item: Optional[dict[str, Any]] = None
    status_pref = {2: 3, 1: 2, 3: 1}

    for ub in library_items:
        book = ub.get("book") or {}
        if not isinstance(book, dict):
            continue
        ed = ub.get("edition") or {}
        cand_titles = [str(book.get("title") or "").strip()]
        if isinstance(ed, dict) and ed.get("title"):
            cand_titles.append(str(ed["title"]).strip())

        best_t_sim = 0.0
        for ct in cand_titles:
            if not ct:
                continue
            cand_ordinals = _extract_title_ordinals(ct)
            if (target_ordinals or cand_ordinals) and target_ordinals != cand_ordinals:
                continue
            cf = _fold_text(ct)
            cc = _norm_title_cmp(ct)
            if target_full and cf and target_full == cf:
                best_t_sim = 1.0
                break
            if target_core and cc and target_core == cc:
                best_t_sim = max(best_t_sim, 0.96)
                continue
            if target_core and cc:
                best_t_sim = max(best_t_sim, SequenceMatcher(None, target_core, cc).ratio())
            if target_full and cf:
                best_t_sim = max(best_t_sim, SequenceMatcher(None, target_full, cf).ratio())

        if best_t_sim < 0.78:
            continue

        hc_author = _extract_hardcover_author(book.get("cached_contributors"))
        if target_author and hc_author:
            if not _author_tokens_match(target_author, hc_author) and _author_match_score(target_author, hc_author) < 0.55:
                continue
            a_bonus = 0.15
        else:
            a_bonus = 0.0

        sid = int(ub.get("status_id") or 0)
        rank = (best_t_sim + a_bonus, status_pref.get(sid, 0))
        if rank > best_score:
            best_score = rank
            best_item = ub

    return best_item


def _extract_pages(ub: dict[str, Any]) -> int:
    ed = ub.get("edition") if isinstance(ub.get("edition"), dict) else {}
    book = ub.get("book") if isinstance(ub.get("book"), dict) else {}
    def_ed = book.get("default_physical_edition") if isinstance(book.get("default_physical_edition"), dict) else {}
    for raw in (ed.get("pages"), book.get("pages"), def_ed.get("pages")):
        try:
            p = int(raw or 0)
            if p > 0:
                return p
        except (TypeError, ValueError):
            continue
    return 0


def _extract_edition_id(ub: dict[str, Any]) -> Optional[int]:
    book = ub.get("book") if isinstance(ub.get("book"), dict) else {}
    def_ed = book.get("default_physical_edition") if isinstance(book.get("default_physical_edition"), dict) else {}
    for raw in (ub.get("edition_id"), def_ed.get("id")):
        try:
            eid = int(raw or 0)
            if eid > 0:
                return eid
        except (TypeError, ValueError):
            continue
    return None


async def _gql_post(
    client: httpx.AsyncClient,
    token: str,
    query: str,
    variables: dict[str, Any],
    *,
    timeout: float = 12.0,
) -> dict[str, Any]:
    resp = await client.post(
        HARDCOVER_GRAPHQL_URL,
        json={"query": query, "variables": variables},
        headers={
            "Authorization": _auth_header(token),
            "Content-Type": "application/json",
            "User-Agent": _UA,
        },
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Hardcover API svarede HTTP {resp.status_code}.")
    payload = resp.json() or {}
    errors = payload.get("errors")
    if errors:
        msg = str(errors[0].get("message") if isinstance(errors[0], dict) else errors[0])
        raise RuntimeError(msg[:200])
    return payload.get("data") or {}


async def _fetch_user_library_for_sync(
    client: httpx.AsyncClient,
    token: str,
    *,
    limit: int = 500,
) -> list[dict[str, Any]]:
    query = """
    query MeUserBooksForSync($limit: Int!) {
      me {
        user_books(where: {status_id: {_in: [1, 2, 3]}}, limit: $limit, order_by: [{updated_at: desc}, {id: asc}]) {
          id
          status_id
          rating
          edition_id
          edition { id title pages }
          book {
            id
            title
            pages
            cached_contributors
            default_physical_edition { id pages }
          }
          user_book_reads(order_by: [{id: desc}]) {
            id
            started_at
            finished_at
            progress
            progress_pages
            edition_id
          }
        }
      }
    }
    """
    data = await _gql_post(client, token, query, {"limit": int(limit)}, timeout=15.0)
    raw_me = data.get("me")
    me_obj = raw_me[0] if isinstance(raw_me, list) and raw_me else (raw_me if isinstance(raw_me, dict) else None)
    if not isinstance(me_obj, dict):
        return []
    ubs = me_obj.get("user_books") or []
    return [u for u in ubs if isinstance(u, dict)]


async def _fetch_single_user_book(
    client: httpx.AsyncClient,
    token: str,
    book_id: int,
) -> Optional[dict[str, Any]]:
    query = """
    query MeUserBookById($bookId: Int!) {
      me {
        user_books(where: {book_id: {_eq: $bookId}}, limit: 1) {
          id
          status_id
          rating
          edition_id
          edition { id title pages }
          book {
            id
            title
            pages
            cached_contributors
            default_physical_edition { id pages }
          }
          user_book_reads(order_by: [{id: desc}]) {
            id
            started_at
            finished_at
            progress
            progress_pages
            edition_id
          }
        }
      }
    }
    """
    data = await _gql_post(client, token, query, {"bookId": int(book_id)}, timeout=12.0)
    raw_me = data.get("me")
    me_obj = raw_me[0] if isinstance(raw_me, list) and raw_me else (raw_me if isinstance(raw_me, dict) else None)
    if not isinstance(me_obj, dict):
        return None
    ubs = me_obj.get("user_books") or []
    return ubs[0] if ubs and isinstance(ubs[0], dict) else None


async def mark_hardcover_book_read(
    client: httpx.AsyncClient,
    token: str,
    *,
    hardcover_id: str = "",
    title: str = "",
    author: str = "",
    rating: Optional[float] = None,
    started_at: Optional[str] = None,
    finished_at: Optional[str] = None,
    finished_at_precision: Optional[int] = None,
) -> dict[str, Any]:
    """Mark a book as Read (status_id=3) on Hardcover with optional rating and read dates."""
    clean_tok = (token or "").strip()
    if not clean_tok:
        return {"synced": False, "hardcover_id": "", "detail": "Hardcover-token ikke konfigureret."}

    resolved_id = str(hardcover_id or "").strip()
    existing_ub: Optional[dict[str, Any]] = None

    try:
        if not resolved_id.isdigit() or int(resolved_id) <= 0:
            lib = await _fetch_user_library_for_sync(client, clean_tok, limit=500)
            matched = _match_in_user_library(lib, title, author)
            if matched and isinstance(matched.get("book"), dict) and matched["book"].get("id"):
                existing_ub = matched
                resolved_id = str(matched["book"]["id"])
            else:
                found = await fetch_hardcover_book(client, clean_tok, title, author, strict_match=True)
                resolved_id = str(found.get("hardcover_id") or "").strip()

        if not resolved_id.isdigit() or int(resolved_id) <= 0:
            return {"synced": False, "hardcover_id": "", "detail": "Kunne ikke finde bogen på Hardcover."}

        book_id_int = int(resolved_id)
        if existing_ub is None:
            existing_ub = await _fetch_single_user_book(client, clean_tok, book_id_int)

        was_already_read = bool(existing_ub and int(existing_ub.get("status_id") or 0) == 3)

        ub_obj: dict[str, Any] = {"status_id": 3}
        if rating is not None:
            ub_obj["rating"] = float(rating)

        if existing_ub and existing_ub.get("id"):
            ub_id = int(existing_ub["id"])
            upd_q = """
            mutation UpdateHardcoverBookRead($id: Int!, $object: UserBookUpdateInput!) {
              update_user_book(id: $id, object: $object) {
                id
                error
              }
            }
            """
            res_data = await _gql_post(client, clean_tok, upd_q, {"id": ub_id, "object": ub_obj})
            mut_res = res_data.get("update_user_book") or {}
            if mut_res.get("error"):
                return {"synced": False, "hardcover_id": str(book_id_int), "detail": str(mut_res["error"])[:200]}
        else:
            ins_obj = {"book_id": book_id_int, **ub_obj}
            ins_q = """
            mutation InsertHardcoverBookRead($object: UserBookCreateInput!) {
              insert_user_book(object: $object) {
                id
                error
              }
            }
            """
            res_data = await _gql_post(client, clean_tok, ins_q, {"object": ins_obj})
            mut_res = res_data.get("insert_user_book") or {}
            if mut_res.get("error"):
                return {"synced": False, "hardcover_id": str(book_id_int), "detail": str(mut_res["error"])[:200]}
            ub_id = int(mut_res.get("id") or 0)

        date_error = ""
        if ub_id > 0 and (started_at or finished_at):
            if not was_already_read:
                refetched = await _fetch_single_user_book(client, clean_tok, book_id_int)
                if refetched is not None:
                    existing_ub = refetched
            read_obj: dict[str, Any] = {"progress": 100.0}
            if started_at:
                read_obj["started_at"] = started_at
            if finished_at:
                read_obj["finished_at"] = finished_at
            if finished_at_precision is not None:
                read_obj["finished_at_precision"] = int(finished_at_precision)
            if existing_ub:
                ed_id = _extract_edition_id(existing_ub)
                pages = _extract_pages(existing_ub)
                if ed_id:
                    read_obj["edition_id"] = ed_id
                if pages > 0:
                    read_obj["progress_pages"] = pages

            reads = (existing_ub or {}).get("user_book_reads") or []
            open_read = next((r for r in reads if isinstance(r, dict) and not r.get("finished_at")), None)
            if open_read and open_read.get("id"):
                upd_r_q = """
                mutation UpdateReadDates($id: Int!, $object: DatesReadInput!) {
                  update_user_book_read(id: $id, object: $object) {
                    id
                    error
                  }
                }
                """
                r_data = await _gql_post(client, clean_tok, upd_r_q, {"id": int(open_read["id"]), "object": read_obj})
                r_err = (r_data.get("update_user_book_read") or {}).get("error")
                if r_err:
                    date_error = str(r_err)[:200]
                    logger.warning("Hardcover update_user_book_read fejl: %s", date_error)
            else:
                ins_r_q = """
                mutation InsertReadDates($ubId: Int!, $read: DatesReadInput!) {
                  insert_user_book_read(user_book_id: $ubId, user_book_read: $read) {
                    id
                    error
                  }
                }
                """
                r_data = await _gql_post(client, clean_tok, ins_r_q, {"ubId": ub_id, "read": read_obj})
                r_err = (r_data.get("insert_user_book_read") or {}).get("error")
                if r_err:
                    date_error = str(r_err)[:200]
                    logger.warning("Hardcover insert_user_book_read fejl: %s", date_error)

        return {
            "synced": True,
            "date_synced": not bool(date_error),
            "hardcover_id": str(book_id_int),
            "user_book_id": ub_id,
            "detail": f"Markeret som læst, men læsedato kunne ikke gemmes på Hardcover: {date_error}" if date_error else "",
        }
    except Exception as exc:
        return {"synced": False, "hardcover_id": resolved_id, "detail": str(exc)[:200]}


class HardcoverProgressSyncService:
    """Sync reading progress (status, %, pages, start/finish dates) outbound to Hardcover.app."""

    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._explicit_db = db
        self._default_db: Optional[Database] = None
        self.transport = transport
        self._library_cache: Optional[list[dict[str, Any]]] = None
        self._library_cache_ts: float = 0.0
        self._sync_lock: Optional[asyncio.Lock] = None
        self._sync_lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._sync_lock is None or self._sync_lock_loop is not loop:
            self._sync_lock = asyncio.Lock()
            self._sync_lock_loop = loop
        return self._sync_lock

    @property
    def db(self) -> Database:
        if self._explicit_db is not None:
            return self._explicit_db
        if self._default_db is None:
            self._default_db = Database()
        return self._default_db

    def reset_cache(self) -> None:
        self._library_cache = None
        self._library_cache_ts = 0.0

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(15.0, connect=8.0),
            "follow_redirects": True,
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(**kwargs)

    @staticmethod
    def _today_str() -> str:
        return datetime.now().astimezone().strftime("%Y-%m-%d")

    @staticmethod
    def _book_key(partial_md5: str, title: str, author: str) -> str:
        clean_md5 = (partial_md5 or "").strip().lower()
        if clean_md5:
            return clean_md5
        return Database.normalize_book_key(title, author)

    @staticmethod
    def _parse_iso_ts(raw: str) -> float:
        s = (raw or "").strip()
        if not s:
            return 0.0
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0

    def _get_token(self) -> str:
        return str(get_discovery_config(self.db, include_secrets=True).get("hardcover_api_token") or "").strip()

    def needs_sync(
        self,
        *,
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        percentage: float = 0.0,
        finished: bool = False,
        cfg: Optional[dict[str, Any]] = None,
    ) -> bool:
        if not self._get_token():
            return False
        gr_cfg = cfg or self.db.get_goodreads_config()
        finish_thresh = float(gr_cfg.get("finish_threshold_pct", 98.0))
        min_delta = float(gr_cfg.get("min_progress_delta", 5.0))
        pct = max(0.0, min(100.0, float(percentage or 0.0)))
        row = self.db.get_hardcover_progress_sync(
            book_key=self._book_key(partial_md5, title, author),
            title=title,
            author=author,
        )
        if row is None:
            return True
        if str(row.get("last_error") or "") == "not_found":
            last_ts = self._parse_iso_ts(str(row.get("last_synced_at") or ""))
            if (time.time() - last_ts) < _NOT_FOUND_COOLDOWN_SEC and not finished and abs(pct - float(row.get("last_synced_pct") or 0.0)) < 10.0:
                return False
            return True
        target_status = 3 if (finished or pct >= finish_thresh) else 2
        prev_status = int(row.get("last_synced_status_id") or 0)
        if prev_status == 3 and target_status == 2:
            return False
        if target_status != prev_status:
            return True
        if target_status == 2 and abs(pct - float(row.get("last_synced_pct") or 0.0)) >= min_delta:
            return True
        return False

    async def _get_library(self, client: httpx.AsyncClient, token: str) -> list[dict[str, Any]]:
        now = time.monotonic()
        if self._library_cache is not None and (now - self._library_cache_ts) < _LIBRARY_CACHE_TTL_SEC:
            return self._library_cache
        items = await _fetch_user_library_for_sync(client, token, limit=500)
        self._library_cache = items
        self._library_cache_ts = now
        return items

    async def sync_reading_event(
        self,
        *,
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        isbn: str = "",
        percentage: float = 0.0,
        session_seconds: int = 0,
        is_close: bool = False,
        finished: bool = False,
        rating: Optional[int] = None,
        force: bool = False,
        event_date: Optional[str] = None,
    ) -> dict[str, Any]:
        async with self._get_lock():
            return await self._sync_reading_event_locked(
                partial_md5=partial_md5,
                title=title,
                author=author,
                isbn=isbn,
                percentage=percentage,
                session_seconds=session_seconds,
                is_close=is_close,
                finished=finished,
                rating=rating,
                force=force,
                event_date=event_date,
            )

    async def _sync_reading_event_locked(
        self,
        *,
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        isbn: str = "",
        percentage: float = 0.0,
        session_seconds: int = 0,
        is_close: bool = False,
        finished: bool = False,
        rating: Optional[int] = None,
        force: bool = False,
        event_date: Optional[str] = None,
    ) -> dict[str, Any]:
        token = self._get_token()
        if not token:
            return {"status": "disabled"}

        book_key = self._book_key(partial_md5, title, author)
        if not book_key and not title:
            return {"status": "skipped", "action": "missing_key"}

        existing_gr = self.db.get_goodreads_mapping(
            partial_md5=partial_md5,
            title=title,
            author=author,
        )
        if existing_gr and existing_gr.get("status") == "ignored":
            return {"status": "ignored"}

        gr_cfg = self.db.get_goodreads_config()
        start_thresh = float(gr_cfg.get("start_threshold_pct", 10.0))
        finish_thresh = float(gr_cfg.get("finish_threshold_pct", 98.0))
        min_delta = float(gr_cfg.get("min_progress_delta", 5.0))
        pct = max(0.0, min(100.0, float(percentage or 0.0)))
        today = (event_date or "").strip() or self._today_str()
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        cached = self.db.get_hardcover_progress_sync(book_key=book_key, title=title, author=author)
        if (
            not force
            and cached is not None
            and str(cached.get("last_error") or "") == "not_found"
            and not finished
            and abs(pct - float(cached.get("last_synced_pct") or 0.0)) < 10.0
            and (time.time() - self._parse_iso_ts(str(cached.get("last_synced_at") or ""))) < _NOT_FOUND_COOLDOWN_SEC
        ):
            return {"status": "skipped", "action": "not_found_cooldown"}

        try:
            async with self._build_client() as client:
                lib = await self._get_library(client, token)
                matched_ub: Optional[dict[str, Any]] = None
                book_id_int: int = 0

                if cached and str(cached.get("hardcover_book_id") or "").isdigit():
                    cid_str = str(cached["hardcover_book_id"])
                    book_id_int = int(cid_str)
                    matched_ub = next(
                        (u for u in lib if isinstance(u.get("book"), dict) and str(u["book"].get("id") or "") == cid_str),
                        None,
                    )

                if matched_ub is None:
                    matched_ub = _match_in_user_library(lib, title, author)
                    if matched_ub and isinstance(matched_ub.get("book"), dict) and matched_ub["book"].get("id"):
                        book_id_int = int(matched_ub["book"]["id"])

                already_active = bool(matched_ub and int(matched_ub.get("status_id") or 0) == 2)
                if not already_active and not force and not finished and pct < start_thresh and rating is None:
                    return {"status": "skipped", "action": "debounced", "percentage": round(pct, 1)}

                if book_id_int <= 0 and (force or finished or pct >= start_thresh or rating is not None):
                    found = await fetch_hardcover_book(client, token, title, author, strict_match=True)
                    hc_id_str = str(found.get("hardcover_id") or "").strip()
                    if hc_id_str.isdigit() and int(hc_id_str) > 0:
                        book_id_int = int(hc_id_str)
                        matched_ub = next(
                            (u for u in lib if isinstance(u.get("book"), dict) and str(u["book"].get("id") or "") == hc_id_str),
                            None,
                        )

                if book_id_int <= 0:
                    self.db.upsert_hardcover_progress_sync({
                        "book_key": book_key,
                        "title": title,
                        "author": author,
                        "last_synced_status_id": int((cached or {}).get("last_synced_status_id") or 0),
                        "last_synced_pct": pct,
                        "last_synced_at": now_iso,
                        "last_error": "not_found",
                    })
                    return {"status": "not_found", "title": title}

                target_status = 3 if (finished or pct >= finish_thresh) else 2
                effective_pct = 100.0 if target_status == 3 else round(pct, 1)
                reads = (matched_ub or {}).get("user_book_reads") or []
                open_read = next((r for r in reads if isinstance(r, dict) and not r.get("finished_at")), None)
                remote_progress = float(open_read["progress"]) if (open_read and open_read.get("progress") is not None) else None

                # Already finished remotely -> never downgrade to Currently Reading or duplicate read
                if (
                    matched_ub
                    and int(matched_ub.get("status_id") or 0) == 3
                    and target_status == 2
                    and not force
                ):
                    total_pages = _extract_pages(matched_ub)
                    self.db.upsert_hardcover_progress_sync({
                        "book_key": book_key,
                        "title": title,
                        "author": author,
                        "hardcover_book_id": str(book_id_int),
                        "hardcover_user_book_id": str(matched_ub.get("id") or ""),
                        "hardcover_edition_id": str(_extract_edition_id(matched_ub) or ""),
                        "hardcover_pages": total_pages,
                        "last_synced_status_id": 3,
                        "last_synced_pct": 100.0,
                        "last_synced_at": now_iso,
                        "last_error": "",
                    })
                    return {"status": "synced", "action": "already_read", "hardcover_book_id": str(book_id_int)}

                # Already finished remotely -> cache & skip (avoid duplicate read)
                if (
                    matched_ub
                    and int(matched_ub.get("status_id") or 0) == 3
                    and target_status == 3
                    and rating is None
                    and not force
                ):
                    total_pages = _extract_pages(matched_ub)
                    self.db.upsert_hardcover_progress_sync({
                        "book_key": book_key,
                        "title": title,
                        "author": author,
                        "hardcover_book_id": str(book_id_int),
                        "hardcover_user_book_id": str(matched_ub.get("id") or ""),
                        "hardcover_edition_id": str(_extract_edition_id(matched_ub) or ""),
                        "hardcover_pages": total_pages,
                        "last_synced_status_id": 3,
                        "last_synced_pct": 100.0,
                        "last_synced_at": now_iso,
                        "last_error": "",
                    })
                    return {"status": "synced", "action": "already_finished", "hardcover_book_id": str(book_id_int)}

                # Debounce unchanged in-progress book ONLY when remote already has matching progress
                if (
                    not force
                    and target_status == 2
                    and rating is None
                    and cached is not None
                    and int(cached.get("last_synced_status_id") or 0) == 2
                    and abs(effective_pct - float(cached.get("last_synced_pct") or 0.0)) < min_delta
                    and remote_progress is not None
                    and remote_progress > 0.0
                    and abs(effective_pct - remote_progress) < min_delta
                ):
                    return {"status": "synced", "action": "debounced", "hardcover_book_id": str(book_id_int), "percentage": effective_pct}

                # Ensure user_book exists with target status (+ rating if given)
                ub_id = int(matched_ub["id"]) if (matched_ub and matched_ub.get("id")) else 0
                if ub_id > 0:
                    need_ub_update = int(matched_ub.get("status_id") or 0) != target_status or rating is not None
                    if need_ub_update:
                        upd_obj: dict[str, Any] = {"status_id": target_status}
                        if rating is not None:
                            upd_obj["rating"] = float(rating)
                        upd_q = """
                        mutation UpdateHardcoverUserBook($id: Int!, $object: UserBookUpdateInput!) {
                          update_user_book(id: $id, object: $object) { id error }
                        }
                        """
                        res_data = await _gql_post(client, token, upd_q, {"id": ub_id, "object": upd_obj})
                        err = (res_data.get("update_user_book") or {}).get("error")
                        if err:
                            raise RuntimeError(str(err))
                        matched_ub["status_id"] = target_status
                        if rating is not None:
                            matched_ub["rating"] = float(rating)
                else:
                    ins_obj: dict[str, Any] = {"book_id": book_id_int, "status_id": target_status}
                    if rating is not None:
                        ins_obj["rating"] = float(rating)
                    ins_q = """
                    mutation InsertHardcoverUserBook($object: UserBookCreateInput!) {
                      insert_user_book(object: $object) { id error }
                    }
                    """
                    res_data = await _gql_post(client, token, ins_q, {"object": ins_obj})
                    ins_res = res_data.get("insert_user_book") or {}
                    if ins_res.get("error"):
                        raise RuntimeError(str(ins_res["error"]))
                    ub_id = int(ins_res.get("id") or 0)
                    matched_ub = await _fetch_single_user_book(client, token, book_id_int) or {"id": ub_id, "status_id": target_status, "book": {"id": book_id_int}, "user_book_reads": []}
                    if self._library_cache is not None:
                        self._library_cache.append(matched_ub)

                total_pages = _extract_pages(matched_ub) if matched_ub else 0
                ed_id = _extract_edition_id(matched_ub) if matched_ub else None
                if target_status == 3:
                    progress_pages = total_pages if total_pages > 0 else None
                elif total_pages > 0 and effective_pct > 0:
                    progress_pages = max(1, min(total_pages, int(round(total_pages * effective_pct / 100.0))))
                else:
                    progress_pages = None

                read_obj: dict[str, Any] = {"progress": effective_pct}
                if ed_id:
                    read_obj["edition_id"] = ed_id
                if progress_pages is not None:
                    read_obj["progress_pages"] = progress_pages

                reads = (matched_ub or {}).get("user_book_reads") or []
                open_read = next((r for r in reads if isinstance(r, dict) and not r.get("finished_at")), None)
                if open_read and open_read.get("id"):
                    if not open_read.get("started_at"):
                        read_obj["started_at"] = today
                    if target_status == 3:
                        read_obj["finished_at"] = today
                    upd_r_q = """
                    mutation UpdateHardcoverReadProgress($id: Int!, $object: DatesReadInput!) {
                      update_user_book_read(id: $id, object: $object) { id error }
                    }
                    """
                    r_data = await _gql_post(client, token, upd_r_q, {"id": int(open_read["id"]), "object": read_obj})
                    r_err = (r_data.get("update_user_book_read") or {}).get("error")
                    if r_err:
                        raise RuntimeError(str(r_err))
                    open_read["progress"] = effective_pct
                    if progress_pages is not None:
                        open_read["progress_pages"] = progress_pages
                    if not open_read.get("started_at"):
                        open_read["started_at"] = today
                    if target_status == 3:
                        open_read["finished_at"] = today
                elif ub_id > 0:
                    read_obj["started_at"] = today
                    if target_status == 3:
                        read_obj["finished_at"] = today
                    ins_r_q = """
                    mutation InsertHardcoverReadProgress($ubId: Int!, $read: DatesReadInput!) {
                      insert_user_book_read(user_book_id: $ubId, user_book_read: $read) { id error }
                    }
                    """
                    r_data = await _gql_post(client, token, ins_r_q, {"ubId": ub_id, "read": read_obj})
                    ins_r_res = r_data.get("insert_user_book_read") or {}
                    if ins_r_res.get("error"):
                        raise RuntimeError(str(ins_r_res["error"]))
                    new_read_id = int(ins_r_res.get("id") or 0)
                    if matched_ub is not None:
                        matched_ub.setdefault("user_book_reads", []).insert(0, {
                            "id": new_read_id,
                            "started_at": today,
                            "finished_at": today if target_status == 3 else None,
                            "progress": effective_pct,
                            "progress_pages": progress_pages,
                            "edition_id": ed_id,
                        })

                self.db.upsert_hardcover_progress_sync({
                    "book_key": book_key,
                    "title": title,
                    "author": author,
                    "hardcover_book_id": str(book_id_int),
                    "hardcover_user_book_id": str(ub_id),
                    "hardcover_edition_id": str(ed_id or ""),
                    "hardcover_pages": total_pages,
                    "last_synced_status_id": target_status,
                    "last_synced_pct": effective_pct,
                    "last_synced_at": now_iso,
                    "last_error": "",
                })
                return {
                    "status": "synced",
                    "action": "finished" if target_status == 3 else "progress",
                    "hardcover_book_id": str(book_id_int),
                    "percentage": effective_pct,
                    "progress_pages": progress_pages,
                }
        except Exception as exc:
            logger.warning("Hardcover progress sync fejl for '%s': %s", title, exc)
            self.db.upsert_hardcover_progress_sync({
                "book_key": book_key,
                "title": title,
                "author": author,
                "last_synced_status_id": int((cached or {}).get("last_synced_status_id") or 0),
                "last_synced_pct": float((cached or {}).get("last_synced_pct") or 0.0),
                "last_synced_at": now_iso,
                "last_error": str(exc)[:240],
            })
            return {"status": "error", "detail": str(exc)[:200]}
