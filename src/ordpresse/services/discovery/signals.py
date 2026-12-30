"""Harvest explicit Goodreads ratings and implicit CrossPoint/KOReader DNF signals."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import logging
import re
import time
from typing import Any, Optional

import httpx

from ordpresse.db import Database
from ordpresse.services.discovery.enrichment import fetch_hardcover_user_library
from ordpresse.services.discovery.store import (
    get_discovery_config,
    get_signal_counts,
    list_signals,
    upsert_book_candidate,
    upsert_signal,
)
from ordpresse.services.goodreads_sync import parse_goodreads_avg_rating

logger = logging.getLogger(__name__)

DNF_MIN_PCT = 15.0
DNF_MAX_PCT = 35.0
DNF_STAGNANT_DAYS = 60


def _rating_to_signal(rating: int) -> tuple[str, float] | None:
    if rating >= 5:
        return "favorite", 2.0
    if rating == 4:
        return "like", 1.0
    if rating in (1, 2):
        return "dislike", -1.0
    if rating == 3:
        return "neutral", 0.0
    return None


def _float_rating_to_signal(rating: Any) -> tuple[str, float, int] | None:
    """Map integer (1-5) or half-star (0.5-5.0, e.g. Hardcover) ratings to (signal_type, weight, int_rating)."""
    if rating in (None, "", 0, "0"):
        return None
    try:
        r = float(rating)
    except (TypeError, ValueError):
        return None
    if r <= 0:
        return None
    if r >= 4.5:
        return "favorite", 2.0, 5
    if r >= 3.5:
        return "like", 1.0, 4
    if r <= 2.5:
        return "dislike", -1.0, 1 if r <= 1.5 else 2
    return "neutral", 0.0, 3


def _clean_goodreads_csv_isbn(raw: str) -> str:
    """Clean Goodreads Excel-escaped ISBN fields like '="9781234567890"'."""
    s = str(raw or "").strip()
    if s.startswith('="') and s.endswith('"'):
        s = s[2:-1]
    elif s.startswith("="):
        s = s.lstrip("=").strip().strip('"')
    return re.sub(r"[^0-9Xx]", "", s)


def _iso_date_from_ts(ts: int) -> str:
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return ""


_DA_HINT_WORDS = re.compile(r"\b(?:og|det|den|med|til|fra|som|af|på|ikke|en|et|i|om)\b", re.IGNORECASE)
_EN_HINT_WORDS = re.compile(r"\b(?:the|and|of|to|in|with|for|from|that|this|into)\b", re.IGNORECASE)
_LINGUA_DETECTOR = None


def _get_lingua_detector():
    global _LINGUA_DETECTOR
    if _LINGUA_DETECTOR is False:
        return None
    if _LINGUA_DETECTOR is None:
        try:
            from lingua import Language, LanguageDetectorBuilder

            _LINGUA_DETECTOR = (
                LanguageDetectorBuilder.from_languages(
                    Language.DANISH,
                    Language.ENGLISH,
                    Language.BOKMAL,
                    Language.SWEDISH,
                    Language.GERMAN,
                    Language.FRENCH,
                    Language.SPANISH,
                )
                .with_minimum_relative_distance(0.25)
                .build()
            )
        except Exception:
            _LINGUA_DETECTOR = False
            return None
    return _LINGUA_DETECTOR


def infer_language_hint(title: str, text: str = "") -> str:
    """Detect language ('da', 'en', ...) via lingua for longer text, with fast title fallback."""
    sample = f"{title} {text}".strip()
    if not sample:
        return ""
    if any(ch in sample.lower() for ch in ("æ", "ø", "å")):
        return "da"
    if len(sample) >= 25:
        det = _get_lingua_detector()
        if det is not None:
            try:
                lang = det.detect_language_of(sample)
                if lang is not None and lang.iso_code_639_1 is not None:
                    return lang.iso_code_639_1.name.lower()
            except Exception:
                pass
    da_hits = len(_DA_HINT_WORDS.findall(sample))
    en_hits = len(_EN_HINT_WORDS.findall(sample))
    if da_hits > en_hits and da_hits >= 1:
        return "da"
    if en_hits > da_hits and en_hits >= 1:
        return "en"
    return ""


async def sync_discovery_signals(
    db: Database,
    goodreads_service: Any,
    *,
    fetch_remote: bool = True,
    now_ts: Optional[int] = None,
    hardcover_transport: Optional[httpx.AsyncBaseTransport] = None,
) -> dict[str, Any]:
    """Harvest Hardcover (primary) + Goodreads (secondary) ratings, implicit DNF, and Want-to-Read TBR pool."""
    current_ts = int(now_ts if now_ts is not None else time.time())
    stagnant_cutoff = current_ts - (DNF_STAGNANT_DAYS * 86400)

    hc_username = ""
    hc_warning = ""
    hc_status = "not_configured"
    hc_items: list[dict[str, Any]] = []
    if fetch_remote:
        disc_cfg = get_discovery_config(db, include_secrets=True)
        hc_token = str(disc_cfg.get("hardcover_api_token") or "").strip()
        if hc_token:
            hc_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(15.0, connect=8.0), "follow_redirects": True}
            if hardcover_transport is not None:
                hc_kwargs["transport"] = hardcover_transport
            async with httpx.AsyncClient(**hc_kwargs) as hc_client:
                hc_res = await fetch_hardcover_user_library(hc_client, hc_token, max_books=500)
            hc_status = str(hc_res.get("status") or "error")
            hc_username = str(hc_res.get("username") or "")
            hc_items = list(hc_res.get("items") or [])
            if hc_status == "error":
                hc_warning = str(hc_res.get("error") or "Kunne ikke hente Hardcover-bibliotek.")
                logger.warning("Discovery signal sync: Hardcover library failed: %s", hc_warning)

    remote_read_items: list[dict[str, Any]] = []
    wtr_remote_refreshed = False
    goodreads_warning = ""
    if fetch_remote and goodreads_service is not None:
        try:
            remote_read_items = await goodreads_service.fetch_read_shelf(max_pages=3)
            gr_warn = str(getattr(goodreads_service, "last_shelf_warning", "") or "").strip()
            if gr_warn:
                goodreads_warning = gr_warn
        except Exception as exc:
            goodreads_warning = str(exc)
            logger.warning("Discovery signal sync: Goodreads read shelf failed: %s", exc)
        try:
            await goodreads_service.refresh_want_to_read(force=True)
            gr_cfg = db.get_goodreads_config()
            wtr_remote_refreshed = bool(
                str(gr_cfg.get("cookie_header") or "").strip()
                and str(gr_cfg.get("user_id") or "").strip()
            )
        except Exception as exc:
            if not goodreads_warning:
                goodreads_warning = str(exc)
            logger.warning("Discovery signal sync: Goodreads WTR refresh failed: %s", exc)

    existing_signals = {s["signal_key"]: s for s in list_signals(db, limit=2000)}
    existing_signals_by_norm: dict[str, dict[str, Any]] = {}
    read_gr_ids: set[str] = set()
    read_norm_keys: set[str] = set()
    for s in existing_signals.values():
        nk = str(s.get("normalized_key") or "").strip()
        if nk:
            existing_signals_by_norm[nk] = s
        if s.get("signal_type") in ("favorite", "like", "dislike", "neutral", "read", "reading"):
            if s.get("goodreads_id"):
                read_gr_ids.add(str(s["goodreads_id"]).strip())
            if nk:
                read_norm_keys.add(nk)

    new_signals = 0
    rated_synced = 0
    read_excluded_synced = 0
    dnf_synced = 0
    tbr_synced = 0

    def _record_rating(
        *,
        goodreads_id: str = "",
        hardcover_id: str = "",
        title: str,
        author: str,
        rating: Any,
        review_text: str,
        signal_date: str,
        source: str,
        isbn13: str = "",
        pages: int = 0,
        pub_year: Any = None,
        cover_url: str = "",
        moods: Optional[list[str]] = None,
        tags: Optional[list[str]] = None,
    ) -> None:
        nonlocal new_signals, rated_synced
        title = (title or "").strip()
        if not title:
            return
        gr_id = str(goodreads_id or "").strip()
        hc_id = str(hardcover_id or "").strip()
        norm_key = db.normalize_book_key(title, author)
        if gr_id:
            read_gr_ids.add(gr_id)
        if norm_key:
            read_norm_keys.add(norm_key)

        mapped = _float_rating_to_signal(rating)
        if mapped is None:
            return
        sig_type, weight, int_rating = mapped
        # Only keep 3-star neutral signals when there is review nuance text
        if sig_type == "neutral" and not (review_text or "").strip():
            return

        existing_norm = existing_signals_by_norm.get(norm_key) if norm_key else None
        if existing_norm is not None:
            sig_key = existing_norm["signal_key"]
        elif gr_id:
            sig_key = f"gr:{gr_id}"
        elif hc_id:
            sig_key = f"hc:{hc_id}"
        else:
            sig_key = f"norm:{norm_key}"
        prior_sig = existing_signals.get(sig_key)
        if prior_sig is None or prior_sig.get("signal_type") in ("read", "reading"):
            new_signals += 1

        raw_ctx: dict[str, Any] = {}
        if review_text:
            raw_ctx["user_review"] = review_text
        if moods:
            raw_ctx["moods"] = moods
        if tags:
            raw_ctx["tags"] = tags

        cand = upsert_book_candidate(
            db,
            {
                "goodreads_id": gr_id,
                "hardcover_id": hc_id,
                "isbn13": isbn13,
                "title": title,
                "author": author,
                "language": infer_language_hint(title, review_text),
                "pages": pages,
                "pub_year": pub_year,
                "cover_url": cover_url,
                "source": "signal",
                "raw_context": raw_ctx or None,
            },
        )
        sig = upsert_signal(
            db,
            signal_key=sig_key,
            goodreads_id=gr_id,
            title=title,
            author=author,
            signal_type=sig_type,
            weight=weight,
            rating=int_rating,
            review_text=review_text,
            source=source,
            signal_date=signal_date,
            candidate_id=cand["id"],
        )
        existing_signals[sig_key] = sig
        if norm_key:
            existing_signals_by_norm[norm_key] = sig
        rated_synced += 1

    # 1a. Primary: Hardcover user library (status_id: 1=TBR, 2=reading, 3=read, 5=DNF)
    current_hc_tbr_ids: set[str] = set()
    for item in hc_items:
        hc_id = str(item.get("hardcover_id") or "").strip()
        title = str(item.get("title") or "").strip()
        author = str(item.get("author") or "").strip()
        if not title:
            continue
        status_id = int(item.get("status_id") or 0)
        rating = item.get("rating")
        review_text = str(item.get("review_text") or "")
        sig_date = str(item.get("signal_date") or "")
        isbn13 = str(item.get("isbn13") or "")
        pages = int(item.get("pages") or 0)
        pub_year = item.get("pub_year")
        cover_url = str(item.get("cover_url") or "")
        moods = list(item.get("moods") or [])
        tags = list(item.get("tags") or [])
        norm_key = db.normalize_book_key(title, author)
        raw_ctx: dict[str, Any] = {}
        if moods:
            raw_ctx["moods"] = moods
        if tags:
            raw_ctx["tags"] = tags

        if status_id == 1:
            if norm_key and norm_key in read_norm_keys:
                continue
            if hc_id:
                current_hc_tbr_ids.add(hc_id)
            upsert_book_candidate(
                db,
                {
                    "hardcover_id": hc_id,
                    "isbn13": isbn13,
                    "title": title,
                    "author": author,
                    "language": infer_language_hint(title),
                    "pages": pages,
                    "pub_year": pub_year,
                    "cover_url": cover_url,
                    "source": "tbr",
                    "raw_context": raw_ctx or None,
                },
            )
            tbr_synced += 1
        elif status_id == 5:
            sig_key = f"hc:{hc_id}" if hc_id else f"norm:{norm_key}"
            existing = existing_signals.get(sig_key) or existing_signals_by_norm.get(norm_key)
            if existing is not None and (
                existing["dnf_overridden"]
                or existing["signal_type"] in ("favorite", "like", "dislike", "neutral")
            ):
                continue
            if existing is not None:
                sig_key = existing["signal_key"]
            if existing is None or existing.get("signal_type") in ("read", "reading"):
                new_signals += 1
            cand = upsert_book_candidate(
                db,
                {
                    "hardcover_id": hc_id,
                    "isbn13": isbn13,
                    "title": title,
                    "author": author,
                    "language": infer_language_hint(title, review_text),
                    "pages": pages,
                    "pub_year": pub_year,
                    "cover_url": cover_url,
                    "source": "signal",
                    "raw_context": raw_ctx or None,
                },
            )
            sig = upsert_signal(
                db,
                signal_key=sig_key,
                title=title,
                author=author,
                signal_type="dnf",
                weight=-1.0,
                review_text=review_text,
                source="hardcover_dnf",
                signal_date=sig_date,
                candidate_id=cand["id"],
            )
            existing_signals[sig_key] = sig
            if norm_key:
                existing_signals_by_norm[norm_key] = sig
                read_norm_keys.add(norm_key)
            dnf_synced += 1
        elif status_id == 3 or (rating is not None and float(rating or 0) > 0):
            if norm_key:
                read_norm_keys.add(norm_key)
            if rating is not None and float(rating or 0) > 0:
                _record_rating(
                    hardcover_id=hc_id,
                    title=title,
                    author=author,
                    rating=rating,
                    review_text=review_text,
                    signal_date=sig_date,
                    source="hardcover_read",
                    isbn13=isbn13,
                    pages=pages,
                    pub_year=pub_year,
                    cover_url=cover_url,
                    moods=moods,
                    tags=tags,
                )
            else:
                sig_key = f"hc:{hc_id}" if hc_id else f"norm:{norm_key}"
                existing = existing_signals.get(sig_key) or existing_signals_by_norm.get(norm_key)
                if existing is None or existing.get("signal_type") == "reading":
                    if existing is not None:
                        sig_key = existing["signal_key"]
                    cand = upsert_book_candidate(
                        db,
                        {
                            "hardcover_id": hc_id,
                            "isbn13": isbn13,
                            "title": title,
                            "author": author,
                            "language": infer_language_hint(title),
                            "pages": pages,
                            "pub_year": pub_year,
                            "cover_url": cover_url,
                            "source": "signal",
                            "raw_context": raw_ctx or None,
                        },
                    )
                    sig = upsert_signal(
                        db,
                        signal_key=sig_key,
                        title=title,
                        author=author,
                        signal_type="read",
                        weight=0.0,
                        source="hardcover_read",
                        signal_date=sig_date,
                        candidate_id=cand["id"],
                    )
                    existing_signals[sig_key] = sig
                    if norm_key:
                        existing_signals_by_norm[norm_key] = sig
                    read_excluded_synced += 1
        elif status_id == 2:
            if norm_key:
                read_norm_keys.add(norm_key)
            sig_key = f"hc:{hc_id}" if hc_id else f"norm:{norm_key}"
            existing = existing_signals.get(sig_key) or existing_signals_by_norm.get(norm_key)
            if existing is None:
                cand = upsert_book_candidate(
                    db,
                    {
                        "hardcover_id": hc_id,
                        "isbn13": isbn13,
                        "title": title,
                        "author": author,
                        "language": infer_language_hint(title),
                        "pages": pages,
                        "pub_year": pub_year,
                        "cover_url": cover_url,
                        "source": "signal",
                        "raw_context": raw_ctx or None,
                    },
                )
                sig = upsert_signal(
                    db,
                    signal_key=sig_key,
                    title=title,
                    author=author,
                    signal_type="reading",
                    weight=0.0,
                    source="hardcover_reading",
                    signal_date=sig_date,
                    candidate_id=cand["id"],
                )
                existing_signals[sig_key] = sig
                if norm_key:
                    existing_signals_by_norm[norm_key] = sig
                read_excluded_synced += 1

    # Demote stale Hardcover TBR rows when remote Hardcover library succeeded.
    # If Goodreads WTR wasn't freshly refreshed (e.g. HTTP 202), Hardcover is authoritative even for rows that also carry a CSV goodreads_id.
    if hc_status == "ok":
        gr_guard = "AND (goodreads_id IS NULL OR goodreads_id = '')" if wtr_remote_refreshed else ""
        with db._write_lock:
            with db.cache_conn:
                if current_hc_tbr_ids:
                    placeholders = ",".join("?" for _ in current_hc_tbr_ids)
                    db.cache_conn.execute(
                        f"""
                        UPDATE book_candidates
                        SET source = 'cf'
                        WHERE source = 'tbr'
                          AND hardcover_id IS NOT NULL
                          AND hardcover_id != ''
                          {gr_guard}
                          AND hardcover_id NOT IN ({placeholders})
                        """,
                        list(current_hc_tbr_ids),
                    )
                else:
                    db.cache_conn.execute(
                        f"""
                        UPDATE book_candidates
                        SET source = 'cf'
                        WHERE source = 'tbr'
                          AND hardcover_id IS NOT NULL
                          AND hardcover_id != ''
                          {gr_guard}
                        """
                    )

    # 1b. Secondary: Remote Goodreads 'read' shelf
    for item in remote_read_items:
        _record_rating(
            goodreads_id=str(item.get("goodreads_book_id") or ""),
            title=str(item.get("title") or ""),
            author=str(item.get("author") or ""),
            rating=int(item.get("rating") or 0),
            review_text=str(item.get("review_text") or ""),
            signal_date=str(item.get("date_read") or item.get("date_updated") or ""),
            source="goodreads_read",
            isbn13=str(item.get("isbn13") or ""),
            pages=int(item.get("num_pages") or 0),
            pub_year=item.get("pub_year"),
            cover_url=str(item.get("cover_url") or ""),
        )

    # 1b. Local Goodreads mappings (ratings + read status)
    for m in db.list_goodreads_mappings():
        gr_id = str(m.get("goodreads_book_id") or "").strip()
        title = str(m.get("matched_title") or m.get("title") or "").strip()
        author = str(m.get("matched_author") or m.get("author") or "").strip()
        shelf = str(m.get("last_synced_shelf") or "").strip().lower()
        rating = int(m.get("rating") or 0)
        norm_key = db.normalize_book_key(title, author)
        if shelf == "read":
            if gr_id:
                read_gr_ids.add(gr_id)
            if norm_key:
                read_norm_keys.add(norm_key)
        if rating > 0:
            _record_rating(
                goodreads_id=gr_id,
                title=title,
                author=author,
                rating=rating,
                review_text="",
                signal_date=str(m.get("finished_at") or ""),
                source="goodreads_mapping",
                isbn13=str(m.get("isbn13") or ""),
                pages=int(m.get("matched_pages") or 0),
                pub_year=m.get("matched_year"),
                cover_url=str(m.get("matched_cover_url") or ""),
            )

    # 2. Implicit DNF detection from CrossPoint & KOReader (aggregated across devices)
    progress_candidates: list[dict[str, Any]] = []
    for snap in db.list_crosspoint_snapshots(limit=500):
        progress_candidates.append({
            "title": str(snap.get("title") or snap.get("filename") or "").strip(),
            "author": str(snap.get("authors") or "").strip(),
            "pct": float(snap.get("percentage") or 0.0),
            "status": str(snap.get("status") or "").strip().lower(),
            "ts": int(snap.get("remote_timestamp") or snap.get("updated_at") or 0),
            "source": "crosspoint_dnf",
        })
    for prog in db.list_reading_progress(limit=500):
        progress_candidates.append({
            "title": str(prog.get("title") or "").strip(),
            "author": str(prog.get("author") or "").strip(),
            "pct": float(prog.get("percentage") or 0.0),
            "status": "",
            "ts": int(prog.get("updated_at") or 0),
            "source": "koreader_dnf",
        })

    aggregated: dict[str, dict[str, Any]] = {}
    for pc in progress_candidates:
        title = pc["title"]
        if not title:
            continue
        author = pc["author"]
        norm_key = db.normalize_book_key(title, author)
        if not norm_key:
            continue
        pct = pc["pct"]
        ts = pc["ts"]
        is_fin = pc["status"] in ("finished", "completed", "read") or pct > DNF_MAX_PCT
        agg = aggregated.get(norm_key)
        if agg is None:
            aggregated[norm_key] = {
                "title": title,
                "author": author,
                "source": pc["source"],
                "max_pct": pct,
                "max_ts": ts,
                "is_finished": is_fin,
                "rep_ts": ts,
                "rep_pct": pct,
            }
        else:
            agg["max_pct"] = max(agg["max_pct"], pct)
            agg["max_ts"] = max(agg["max_ts"], ts)
            if is_fin:
                agg["is_finished"] = True
            if (ts > agg["rep_ts"]) or (ts == agg["rep_ts"] and pct > agg["rep_pct"]):
                agg["title"] = title
                agg["author"] = author
                agg["source"] = pc["source"]
                agg["rep_ts"] = ts
                agg["rep_pct"] = pct

    stale_dnf_norms: set[str] = set(read_norm_keys)
    for norm_key, agg in aggregated.items():
        if norm_key in read_norm_keys or agg["is_finished"] or agg["max_ts"] > stagnant_cutoff:
            stale_dnf_norms.add(norm_key)
            continue
        pct = agg["max_pct"]
        ts = agg["max_ts"]
        if not (DNF_MIN_PCT <= pct <= DNF_MAX_PCT):
            continue
        if ts <= 0:
            continue

        sig_key = f"norm:{norm_key}"
        existing = existing_signals.get(sig_key) or existing_signals_by_norm.get(norm_key)
        if existing is not None:
            if existing["dnf_overridden"] or existing["signal_type"] in ("favorite", "like", "dislike", "neutral", "read", "reading"):
                continue
        else:
            new_signals += 1

        cand = upsert_book_candidate(
            db,
            {
                "title": agg["title"],
                "author": agg["author"],
                "language": infer_language_hint(agg["title"]),
                "source": "signal",
            },
        )
        sig = upsert_signal(
            db,
            signal_key=sig_key,
            title=agg["title"],
            author=agg["author"],
            signal_type="dnf",
            weight=-1.0,
            source=agg["source"],
            progress_pct=round(pct, 1),
            signal_date=_iso_date_from_ts(ts),
            candidate_id=cand["id"],
        )
        existing_signals[sig_key] = sig
        existing_signals_by_norm[norm_key] = sig
        dnf_synced += 1

    # Remove stale implicit DNF signals for books that have since been resumed, progressed past 35%, or finished
    if stale_dnf_norms:
        placeholders = ",".join("?" for _ in stale_dnf_norms)
        with db._write_lock:
            with db.cache_conn:
                db.cache_conn.execute(
                    f"""
                    DELETE FROM discovery_signals
                    WHERE signal_type = 'dnf'
                      AND source IN ('crosspoint_dnf', 'koreader_dnf')
                      AND normalized_key IN ({placeholders})
                    """,
                    list(stale_dnf_norms),
                )

    # 3. Sync Want-to-Read (TBR) shelf into book_candidates
    current_wtr_gr_ids: set[str] = set()
    wtr_rows = db.list_goodreads_want_to_read()
    for wtr in wtr_rows:
        gid = str(wtr.get("goodreads_book_id") or "").strip()
        title = str(wtr.get("title") or "").strip()
        author = str(wtr.get("author") or "").strip()
        if not title:
            continue
        if gid and gid.isdigit():
            current_wtr_gr_ids.add(gid)
        norm_key = db.normalize_book_key(title, author)
        if (gid and gid in read_gr_ids) or (norm_key and norm_key in read_norm_keys):
            continue
        clean_gid = gid if gid and not gid.startswith("local:") else ""
        upsert_book_candidate(
            db,
            {
                "goodreads_id": clean_gid,
                "isbn13": str(wtr.get("isbn13") or ""),
                "title": title,
                "author": author,
                "language": infer_language_hint(title),
                "pages": int(wtr.get("num_pages") or 0),
                "pub_year": wtr.get("pub_year"),
                "cover_url": str(wtr.get("cover_url") or ""),
                "goodreads_rating": parse_goodreads_avg_rating(wtr.get("avg_rating")),
                "goodreads_ratings_count": int(wtr.get("ratings_count") or 0),
                "source": "tbr",
            },
        )
        tbr_synced += 1

    # Demote stale Goodreads-backed TBR rows only when remote WTR was genuinely refreshed
    if wtr_remote_refreshed:
        with db._write_lock:
            with db.cache_conn:
                if current_wtr_gr_ids:
                    placeholders = ",".join("?" for _ in current_wtr_gr_ids)
                    db.cache_conn.execute(
                        f"""
                        UPDATE book_candidates
                        SET source = 'cf'
                        WHERE source = 'tbr'
                          AND goodreads_id IS NOT NULL
                          AND goodreads_id != ''
                          AND goodreads_id NOT IN ({placeholders})
                        """,
                        list(current_wtr_gr_ids),
                    )
                else:
                    db.cache_conn.execute(
                        """
                        UPDATE book_candidates
                        SET source = 'cf'
                        WHERE source = 'tbr'
                          AND goodreads_id IS NOT NULL
                          AND goodreads_id != ''
                        """
                    )

    counts = get_signal_counts(db)
    return {
        "status": "ok",
        "rated_synced": rated_synced,
        "read_excluded_synced": read_excluded_synced,
        "dnf_synced": dnf_synced,
        "tbr_synced": tbr_synced,
        "new_signals": new_signals,
        "hardcover_username": hc_username,
        "hardcover_warning": hc_warning,
        "goodreads_warning": goodreads_warning,
        "counts": counts,
    }


def import_goodreads_csv(db: Database, csv_text: str) -> dict[str, Any]:
    """Import an official goodreads_library_export.csv directly into discovery signals, candidates, and WTR cache."""
    cleaned = (csv_text or "").lstrip("\ufeff")
    if not cleaned.strip():
        return {
            "status": "error",
            "rows_parsed": 0,
            "rated_synced": 0,
            "read_excluded": 0,
            "tbr_synced": 0,
            "new_signals": 0,
            "counts": get_signal_counts(db),
        }

    reader = csv.DictReader(io.StringIO(cleaned))
    fieldnames = {str(f or "").strip() for f in (reader.fieldnames or [])}
    if "Title" not in fieldnames and "Book Id" not in fieldnames:
        return {
            "status": "error",
            "rows_parsed": 0,
            "rated_synced": 0,
            "read_excluded": 0,
            "tbr_synced": 0,
            "new_signals": 0,
            "counts": get_signal_counts(db),
        }

    existing_signals = {s["signal_key"]: s for s in list_signals(db, limit=5000)}
    existing_signals_by_norm = {
        str(s.get("normalized_key") or "").strip(): s
        for s in existing_signals.values()
        if str(s.get("normalized_key") or "").strip()
    }
    rows_parsed = 0
    rated_synced = 0
    read_excluded = 0
    tbr_synced = 0
    new_signals = 0
    now_ts = int(time.time())

    def _remove_wtr_if_present(book_id: str) -> None:
        if book_id and book_id.isdigit():
            with db._write_lock:
                with db.cache_conn:
                    db.cache_conn.execute(
                        "DELETE FROM goodreads_want_to_read WHERE goodreads_book_id = ?",
                        (book_id,),
                    )

    for row in reader:
        title = str(row.get("Title") or "").strip()
        if not title:
            continue
        rows_parsed += 1
        gr_id = str(row.get("Book Id") or "").strip()
        author = str(row.get("Author") or "").strip()
        shelf = str(row.get("Exclusive Shelf") or "").strip().lower()
        review_text = str(row.get("My Review") or "").strip()[:2000]
        isbn13 = _clean_goodreads_csv_isbn(row.get("ISBN13") or "")
        isbn10 = _clean_goodreads_csv_isbn(row.get("ISBN") or "")
        try:
            pages = int(float(str(row.get("Number of Pages") or "0").strip() or 0))
        except (TypeError, ValueError):
            pages = 0
        pub_year_raw = str(row.get("Original Publication Year") or row.get("Year Published") or "").strip()
        sig_date = str(row.get("Date Read") or row.get("Date Added") or "").strip().replace("/", "-")
        avg_rating = parse_goodreads_avg_rating(row.get("Average Rating"))
        raw_rating = str(row.get("My Rating") or "0").strip()
        mapped = _float_rating_to_signal(raw_rating)
        norm_key = db.normalize_book_key(title, author)
        existing_norm = existing_signals_by_norm.get(norm_key) if norm_key else None
        if existing_norm is not None:
            sig_key = existing_norm["signal_key"]
        else:
            sig_key = f"gr:{gr_id}" if gr_id else f"norm:{norm_key}"

        if mapped is not None:
            sig_type, weight, int_rating = mapped
            _remove_wtr_if_present(gr_id)
            if sig_type != "neutral" or review_text:
                if sig_key not in existing_signals:
                    new_signals += 1
                cand = upsert_book_candidate(
                    db,
                    {
                        "goodreads_id": gr_id,
                        "isbn13": isbn13,
                        "title": title,
                        "author": author,
                        "language": infer_language_hint(title, review_text),
                        "pages": pages,
                        "pub_year": pub_year_raw or None,
                        "goodreads_rating": avg_rating,
                        "source": "signal",
                        "raw_context": {"user_review": review_text} if review_text else None,
                    },
                )
                sig = upsert_signal(
                    db,
                    signal_key=sig_key,
                    goodreads_id=gr_id,
                    title=title,
                    author=author,
                    signal_type=sig_type,
                    weight=weight,
                    rating=int_rating,
                    review_text=review_text,
                    source="goodreads_csv",
                    signal_date=sig_date,
                    candidate_id=cand["id"],
                )
                existing_signals[sig_key] = sig
                if norm_key:
                    existing_signals_by_norm[norm_key] = sig
                rated_synced += 1
                continue

        if shelf in ("read", "currently-reading"):
            _remove_wtr_if_present(gr_id)
            sig_type = "read" if shelf == "read" else "reading"
            if sig_key not in existing_signals:
                cand = upsert_book_candidate(
                    db,
                    {
                        "goodreads_id": gr_id,
                        "isbn13": isbn13,
                        "title": title,
                        "author": author,
                        "language": infer_language_hint(title),
                        "pages": pages,
                        "pub_year": pub_year_raw or None,
                        "goodreads_rating": avg_rating,
                        "source": "signal",
                    },
                )
                sig = upsert_signal(
                    db,
                    signal_key=sig_key,
                    goodreads_id=gr_id,
                    title=title,
                    author=author,
                    signal_type=sig_type,
                    weight=0.0,
                    source="goodreads_csv",
                    signal_date=sig_date,
                    candidate_id=cand["id"],
                )
                existing_signals[sig_key] = sig
                if norm_key:
                    existing_signals_by_norm[norm_key] = sig
            read_excluded += 1
        elif shelf == "to-read":
            upsert_book_candidate(
                db,
                {
                    "goodreads_id": gr_id,
                    "isbn13": isbn13,
                    "title": title,
                    "author": author,
                    "language": infer_language_hint(title),
                    "pages": pages,
                    "pub_year": pub_year_raw or None,
                    "goodreads_rating": avg_rating,
                    "source": "tbr",
                },
            )
            if gr_id and gr_id.isdigit():
                with db._write_lock:
                    with db.cache_conn:
                        db.cache_conn.execute(
                            """
                            INSERT INTO goodreads_want_to_read (
                                goodreads_book_id, work_id, title, author, norm_key, isbn13, isbn10,
                                num_pages, pub_year, edition_format, cover_url, ratings_count, avg_rating, review_id, fetched_at
                            ) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, '', '', 0, ?, '', ?)
                            ON CONFLICT(goodreads_book_id) DO UPDATE SET
                                title = excluded.title,
                                author = excluded.author,
                                norm_key = excluded.norm_key,
                                isbn13 = COALESCE(NULLIF(excluded.isbn13, ''), goodreads_want_to_read.isbn13),
                                num_pages = CASE WHEN excluded.num_pages > 0 THEN excluded.num_pages ELSE goodreads_want_to_read.num_pages END,
                                pub_year = COALESCE(NULLIF(excluded.pub_year, ''), goodreads_want_to_read.pub_year),
                                avg_rating = COALESCE(excluded.avg_rating, goodreads_want_to_read.avg_rating),
                                fetched_at = excluded.fetched_at
                            """,
                            (
                                gr_id,
                                title,
                                author,
                                norm_key,
                                isbn13,
                                isbn10,
                                pages,
                                pub_year_raw,
                                avg_rating,
                                now_ts,
                            ),
                        )
            tbr_synced += 1

    counts = get_signal_counts(db)
    return {
        "status": "ok",
        "rows_parsed": rows_parsed,
        "rated_synced": rated_synced,
        "read_excluded": read_excluded,
        "tbr_synced": tbr_synced,
        "new_signals": new_signals,
        "counts": counts,
    }
