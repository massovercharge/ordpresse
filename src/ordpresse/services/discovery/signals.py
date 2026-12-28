"""Harvest explicit Goodreads ratings and implicit CrossPoint/KOReader DNF signals."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import time
from typing import Any, Optional

from ordpresse.db import Database
from ordpresse.services.discovery.store import (
    get_signal_counts,
    list_signals,
    upsert_book_candidate,
    upsert_signal,
)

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
                    Language.NORWEGIAN,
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
) -> dict[str, Any]:
    """Harvest Goodreads ratings, implicit DNF (15-35% stagnant >= 60d), and Want-to-Read TBR pool."""
    current_ts = int(now_ts if now_ts is not None else time.time())
    stagnant_cutoff = current_ts - (DNF_STAGNANT_DAYS * 86400)

    remote_read_items: list[dict[str, Any]] = []
    wtr_remote_refreshed = False
    if fetch_remote and goodreads_service is not None:
        try:
            remote_read_items = await goodreads_service.fetch_read_shelf(max_pages=3)
        except Exception as exc:
            logger.warning("Discovery signal sync: Goodreads read shelf failed: %s", exc)
        try:
            await goodreads_service.refresh_want_to_read(force=True)
            gr_cfg = db.get_goodreads_config()
            wtr_remote_refreshed = bool(
                str(gr_cfg.get("cookie_header") or "").strip()
                and str(gr_cfg.get("user_id") or "").strip()
            )
        except Exception as exc:
            logger.warning("Discovery signal sync: Goodreads WTR refresh failed: %s", exc)

    existing_signals = {s["signal_key"]: s for s in list_signals(db, limit=2000)}
    existing_signals_by_norm: dict[str, dict[str, Any]] = {}
    read_gr_ids: set[str] = set()
    read_norm_keys: set[str] = set()
    for s in existing_signals.values():
        nk = str(s.get("normalized_key") or "").strip()
        if nk:
            existing_signals_by_norm[nk] = s
        if s.get("signal_type") in ("favorite", "like", "dislike", "neutral"):
            if s.get("goodreads_id"):
                read_gr_ids.add(str(s["goodreads_id"]).strip())
            if nk:
                read_norm_keys.add(nk)

    new_signals = 0
    rated_synced = 0
    dnf_synced = 0
    tbr_synced = 0

    def _record_rating(
        *,
        goodreads_id: str,
        title: str,
        author: str,
        rating: int,
        review_text: str,
        signal_date: str,
        source: str,
        isbn13: str = "",
        pages: int = 0,
        pub_year: Any = None,
        cover_url: str = "",
    ) -> None:
        nonlocal new_signals, rated_synced
        title = (title or "").strip()
        if not title:
            return
        gr_id = str(goodreads_id or "").strip()
        norm_key = db.normalize_book_key(title, author)
        if gr_id:
            read_gr_ids.add(gr_id)
        if norm_key:
            read_norm_keys.add(norm_key)

        mapped = _rating_to_signal(int(rating or 0))
        if mapped is None:
            return
        sig_type, weight = mapped
        # Only keep 3-star neutral signals when there is review nuance text
        if sig_type == "neutral" and not (review_text or "").strip():
            return

        sig_key = f"gr:{gr_id}" if gr_id else f"norm:{norm_key}"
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
                "pub_year": pub_year,
                "cover_url": cover_url,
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
            rating=rating,
            review_text=review_text,
            source=source,
            signal_date=signal_date,
            candidate_id=cand["id"],
        )
        existing_signals[sig_key] = sig
        if norm_key:
            existing_signals_by_norm[norm_key] = sig
        rated_synced += 1

    # 1a. Remote Goodreads 'read' shelf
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
            if existing["dnf_overridden"] or existing["signal_type"] in ("favorite", "like", "dislike", "neutral"):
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
        "dnf_synced": dnf_synced,
        "tbr_synced": tbr_synced,
        "new_signals": new_signals,
        "counts": counts,
    }
