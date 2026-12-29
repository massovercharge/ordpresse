"""Strict-match automatic archive fetching for top Opdag and Bog-jagt recommendations."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import logging
from typing import Any, Awaitable, Callable, Literal, Optional

from ordpresse.db import Database
from ordpresse.services.discovery.hunts import _METADATA_ONLY_TASTE_REASON
from ordpresse.services.discovery.store import (
    _archive_title_norm,
    _author_tokens_match,
    _is_job_actively_queued,
    _split_title_subtitle,
    build_archive_index,
    find_archive_book_match,
    get_auto_fetch_map,
    get_discovery_config,
    get_hunt_feed,
    get_queued_auto_fetch_norm_keys,
    get_recommendation_feed,
    normalize_lang_code,
    record_auto_fetch_attempt,
    titles_represent_same_work,
)

logger = logging.getLogger(__name__)

# Process-wide lock preventing concurrent auto-fetch runs from exceeding max_per_run or double-queueing
auto_fetch_lock = asyncio.Lock()

AUTO_FETCH_RETRY_COOLDOWN_DAYS = 14
AUTO_FETCH_ERROR_COOLDOWN_HOURS = 1
_METADATA_ONLY_HUNT_REASON = "Metadata-match (tilføj LLM-nøgle for smagsscoring)"
_SOURCE_PRIORITY = {
    "libgen": 0,
    "welib": 1,
    "annas": 2,
    "gutenberg": 3,
    "archive": 4,
}
_SUMMARY_NOISE_PATTERNS = (
    "summary of",
    "summary:",
    "study guide",
    "workbook",
    "reading guide",
    "book summary",
    "companion to",
    "analysis of",
    "key takeaways",
    "trivia",
    "quiz",
    "coloring book",
    "abridged",
    "box set",
    "boxed set",
    "boxset",
    "omnibus",
    "trilogy",
    "complete series",
    "complete collection",
    "anthology",
    "2-in-1",
    "3-in-1",
    "books 1-",
)


def _allowed_formats_for_cfg(fmt_setting: str) -> list[str]:
    if str(fmt_setting or "").strip().lower() == "epub_or_pdf":
        return ["epub", "pdf"]
    return ["epub"]


def _is_within_cooldown(
    attempted_at: str,
    *,
    cooldown_days: int = 0,
    cooldown_hours: int = 0,
) -> bool:
    raw = str(attempted_at or "").strip()
    if not raw:
        return False
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = timedelta(days=cooldown_days, hours=cooldown_hours)
        return (datetime.now(timezone.utc) - dt) < delta
    except ValueError:
        return False


def _is_metadata_only_item(item: dict[str, Any], feed_type: str) -> bool:
    if feed_type == "hunt":
        reason = str(item.get("taste_match_reason") or "").strip()
        return (
            reason == _METADATA_ONLY_TASTE_REASON
            or reason.startswith("Baseret på metadata")
            or reason == _METADATA_ONLY_HUNT_REASON
        )
    return str(item.get("match_reason") or "").strip().startswith("Metadata-forslag")


def _build_clean_search_query(title: str, author: str) -> str:
    """Strip parentheticals and very long subtitles so shadow-library search gets hits."""
    main, sub = _split_title_subtitle(title)
    if main and len(sub) > 55:
        clean_title = main
    elif main and sub:
        clean_title = f"{main} {sub}".strip()
    else:
        clean_title = main or str(title or "").strip()
    return f"{clean_title} {str(author or '').strip()}".strip()


def _all_sources_unavailable(search_res: Optional[dict[str, Any]], raw_results: list[dict[str, Any]]) -> bool:
    if raw_results or not isinstance(search_res, dict):
        return False
    source_status = search_res.get("source_status")
    if not isinstance(source_status, dict) or not source_status:
        return False
    return not any(str(v or "").strip().lower() == "ok" for v in source_status.values())


def pick_best_search_match(
    candidate: dict[str, Any],
    results: list[dict[str, Any]],
    *,
    allowed_formats: list[str],
) -> Optional[dict[str, Any]]:
    """Select the single strictest matching edition from mirror_prober results, or None."""
    cand_title = str(candidate.get("title") or "").strip()
    cand_author = str(candidate.get("author") or "").strip()
    cand_lang = normalize_lang_code(str(candidate.get("language") or ""))
    cand_title_low = cand_title.lower()
    allowed = {f.strip().lstrip(".").lower() for f in allowed_formats if f and f.strip()}
    if not cand_title or not allowed:
        return None

    cand_core = _archive_title_norm(cand_title)
    best_rank: Optional[tuple[int, float, int]] = None
    best_item: Optional[dict[str, Any]] = None

    for res in results or []:
        if not isinstance(res, dict):
            continue
        md5 = str(res.get("md5") or "").strip().lower()
        if not md5:
            continue
        fmt = str(res.get("format") or res.get("extension") or "").strip().lstrip(".").lower()
        if fmt not in allowed:
            continue

        res_title = str(res.get("title") or "").strip()
        res_author = str(res.get("author") or "").strip()
        if not res_title:
            continue

        res_title_low = res_title.lower()
        if any(pat in res_title_low and pat not in cand_title_low for pat in _SUMMARY_NOISE_PATTERNS):
            continue

        res_lang = normalize_lang_code(str(res.get("language") or res.get("lang") or ""))
        if cand_lang and res_lang and res_lang != cand_lang:
            continue

        if not titles_represent_same_work(cand_title, res_title, min_ratio=0.88):
            continue

        if cand_author:
            if not res_author or not _author_tokens_match(cand_author, res_author):
                continue

        res_core = _archive_title_norm(res_title)
        title_sim = 1.0 if (cand_core and cand_core == res_core) else SequenceMatcher(None, cand_core, res_core).ratio()
        author_sim = 1.0 if cand_author else 0.0
        fmt_rank = 0 if fmt == "epub" else 1
        combined_sim = (title_sim * 0.7 + author_sim * 0.3) if cand_author else title_sim
        src_rank = _SOURCE_PRIORITY.get(str(res.get("source") or "").strip().lower(), 9)
        rank = (fmt_rank, -combined_sim, src_rank)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_item = {
                **res,
                "md5": md5,
                "format": fmt,
                "match_similarity": round(combined_sim, 3),
            }

    return best_item


async def _run_auto_fetch_unlocked(
    db: Database,
    *,
    feed_type: Literal["for_you", "tbr", "hunt"],
    hunt_id: Optional[int],
    search_fn: Callable[..., Awaitable[dict[str, Any]]],
    enqueue_fn: Callable[..., Any],
    cfg: Optional[dict[str, Any]],
    active_jobs: Optional[list[dict[str, Any]]],
    max_per_run_override: Optional[int],
    max_checks_override: Optional[int],
    progress_cb: Optional[Callable[[int, str], None]],
) -> dict[str, Any]:
    eff_cfg = cfg or get_discovery_config(db, include_secrets=False)
    enabled = bool(eff_cfg.get("auto_fetch_enabled"))
    allowed_feeds = set(eff_cfg.get("auto_fetch_feeds") or [])
    if not enabled or feed_type not in allowed_feeds:
        return {
            "enabled": enabled,
            "feed_type": feed_type,
            "checked": 0,
            "queued": 0,
            "not_found": 0,
            "skipped_in_archive": 0,
            "jobs": [],
            "items": [],
        }

    min_score = float(eff_cfg.get("auto_fetch_min_score", 85.0))
    if max_per_run_override is not None:
        max_per_run = max(0, int(max_per_run_override))
    else:
        max_per_run = max(1, int(eff_cfg.get("auto_fetch_max_per_run", 2)))
    if max_per_run == 0:
        return {
            "enabled": True,
            "feed_type": feed_type,
            "checked": 0,
            "queued": 0,
            "not_found": 0,
            "skipped_in_archive": 0,
            "jobs": [],
            "items": [],
        }

    allowed_formats = _allowed_formats_for_cfg(str(eff_cfg.get("auto_fetch_format") or "epub"))
    max_checks = max(0, int(max_checks_override)) if max_checks_override is not None else max(max_per_run * 3, 6)
    if max_checks == 0:
        return {
            "enabled": True,
            "feed_type": feed_type,
            "checked": 0,
            "queued": 0,
            "not_found": 0,
            "skipped_in_archive": 0,
            "jobs": [],
            "items": [],
        }

    if feed_type == "hunt":
        if hunt_id is None:
            return {
                "enabled": True,
                "feed_type": feed_type,
                "checked": 0,
                "queued": 0,
                "not_found": 0,
                "skipped_in_archive": 0,
                "jobs": [],
                "items": [],
            }
        feed_items = get_hunt_feed(db, hunt_id, min_concept_score=60.0, limit=60, active_jobs=active_jobs)
    else:
        feed_items = get_recommendation_feed(db, feed_type, limit=60, active_jobs=active_jobs)

    attempts = get_auto_fetch_map(db)
    queued_norm_keys = get_queued_auto_fetch_norm_keys(db)
    archive_index = build_archive_index(db, active_jobs=active_jobs)
    downloaded_only_index = build_archive_index(db)

    eligible: list[tuple[float, dict[str, Any]]] = []
    skipped_in_archive = 0
    for item in feed_items:
        cid = int(item["id"])
        prev = attempts.get(cid)
        prev_md5 = str(prev.get("md5") or "") if prev else ""
        if item.get("in_archive") or find_archive_book_match(
            archive_index,
            md5=prev_md5,
            title=str(item.get("title") or ""),
            author=str(item.get("author") or ""),
        ) is not None:
            skipped_in_archive += 1
            continue
        if _is_metadata_only_item(item, feed_type):
            continue
        score = float(
            item.get("combined_score", item.get("rerank_score", 0.0))
            if feed_type == "hunt"
            else item.get("rerank_score", 0.0)
        )
        if score < min_score:
            continue
        nk = str(item.get("normalized_key") or "").strip()
        if prev:
            prev_status = str(prev.get("status") or "")
            if prev_status == "downloaded":
                skipped_in_archive += 1
                continue
            if prev_status == "queued":
                in_downloaded = (
                    find_archive_book_match(
                        downloaded_only_index,
                        md5=prev_md5,
                        title=str(item.get("title") or ""),
                        author=str(item.get("author") or ""),
                    )
                    is not None
                )
                if in_downloaded:
                    skipped_in_archive += 1
                    continue
                if _is_job_actively_queued(prev, active_jobs):
                    continue
                # Orphaned 'queued' row (not in archive & not in active_jobs) -> 1h cooldown before retry
                if _is_within_cooldown(prev.get("attempted_at", ""), cooldown_hours=AUTO_FETCH_ERROR_COOLDOWN_HOURS):
                    continue
            elif prev_status == "not_found":
                if _is_within_cooldown(prev.get("attempted_at", ""), cooldown_days=AUTO_FETCH_RETRY_COOLDOWN_DAYS):
                    continue
            elif prev_status in ("error", "failed"):
                if _is_within_cooldown(prev.get("attempted_at", ""), cooldown_hours=AUTO_FETCH_ERROR_COOLDOWN_HOURS):
                    continue
        if nk and nk in queued_norm_keys:
            # Skip only if the row still corresponds to an active job or archived book
            matching_prev = next((a for a in attempts.values() if a.get("normalized_key") == nk and a.get("status") == "queued"), None)
            if matching_prev and _is_job_actively_queued(matching_prev, active_jobs):
                continue
        if nk and any(a.get("normalized_key") == nk and a.get("status") == "downloaded" for a in attempts.values()):
            skipped_in_archive += 1
            continue
        eligible.append((score, item))

    checked = 0
    queued = 0
    not_found = 0
    jobs: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    feed_source = f"hunt:{hunt_id}" if feed_type == "hunt" and hunt_id is not None else feed_type

    for score, cand in eligible[:max_checks]:
        if queued >= max_per_run:
            break
        cid = int(cand["id"])
        title = str(cand.get("title") or "").strip()
        author = str(cand.get("author") or "").strip()
        nk = str(cand.get("normalized_key") or "").strip()
        lang = normalize_lang_code(str(cand.get("language") or ""))
        query = _build_clean_search_query(title, author)
        if not query:
            continue

        checked += 1
        if progress_cb:
            progress_cb(min(98, 90 + checked), f"Auto-hent: søger efter '{title}'...")

        try:
            search_res = await search_fn(
                query=query,
                category="all_books",
                languages=[lang] if lang else None,
                formats=allowed_formats,
            )
            raw_results = list((search_res or {}).get("results") or [])
            # One fallback search without language filter if mirrors answered ok with 0 hits
            if lang and not raw_results and not _all_sources_unavailable(search_res, raw_results):
                search_res = await search_fn(
                    query=query,
                    category="all_books",
                    languages=None,
                    formats=allowed_formats,
                )
                raw_results = list((search_res or {}).get("results") or [])
        except Exception as exc:
            logger.warning("Auto-fetch search failed for '%s': %s", query, exc)
            record_auto_fetch_attempt(
                db,
                candidate_id=cid,
                normalized_key=nk,
                feed_source=feed_source,
                score=score,
                status="error",
                note=str(exc)[:240],
            )
            outcomes.append({"candidate_id": cid, "title": title, "status": "error", "error": str(exc)[:240]})
            continue

        if _all_sources_unavailable(search_res, raw_results):
            record_auto_fetch_attempt(
                db,
                candidate_id=cid,
                normalized_key=nk,
                feed_source=feed_source,
                score=score,
                status="error",
                note="Spejle midlertidigt utilgængelige — prøver igen senere",
            )
            outcomes.append({"candidate_id": cid, "title": title, "status": "error", "error": "mirrors_unavailable"})
            continue

        match = pick_best_search_match(cand, raw_results, allowed_formats=allowed_formats)
        if match is None:
            not_found += 1
            record_auto_fetch_attempt(
                db,
                candidate_id=cid,
                normalized_key=nk,
                feed_source=feed_source,
                score=score,
                status="not_found",
                note=f"Intet strengt {'/'.join(allowed_formats).upper()}-match fundet",
            )
            outcomes.append({"candidate_id": cid, "title": title, "status": "not_found"})
            continue

        matched_fmt = str(match.get("format") or "epub").strip().lower()
        md5 = str(match.get("md5") or "").strip().lower()
        # Post-search guard: ensure matched edition MD5 or normalized title/author is not already archived/queued
        if find_archive_book_match(
            archive_index,
            md5=md5,
            title=str(match.get("title") or title),
            author=str(match.get("author") or author),
        ) is not None:
            skipped_in_archive += 1
            outcomes.append({"candidate_id": cid, "title": title, "status": "already_in_archive"})
            continue

        try:
            job = enqueue_fn(
                md5=md5,
                title=title,
                author=author,
                target_format=matched_fmt,
            )
            job_dict = job.to_dict() if hasattr(job, "to_dict") else (dict(job) if isinstance(job, dict) else {})
            job_id = str(job_dict.get("id") or "")
        except Exception as exc:
            logger.warning("Auto-fetch enqueue failed for '%s' (%s): %s", title, md5, exc)
            record_auto_fetch_attempt(
                db,
                candidate_id=cid,
                normalized_key=nk,
                feed_source=feed_source,
                score=score,
                status="error",
                md5=md5,
                matched_title=str(match.get("title") or ""),
                matched_author=str(match.get("author") or ""),
                matched_format=matched_fmt,
                note=str(exc)[:240],
            )
            outcomes.append({"candidate_id": cid, "title": title, "status": "error", "error": str(exc)[:240]})
            continue

        record_auto_fetch_attempt(
            db,
            candidate_id=cid,
            normalized_key=nk,
            feed_source=feed_source,
            score=score,
            status="queued",
            md5=md5,
            job_id=job_id,
            matched_title=str(match.get("title") or ""),
            matched_author=str(match.get("author") or ""),
            matched_format=matched_fmt,
            note=f"Sim {match.get('match_similarity', '')}",
        )
        if nk:
            queued_norm_keys.add(nk)
        archive_index["md5s"].add(md5)
        if nk:
            archive_index["norm_keys"].add(nk)
        archive_index["entries"].append(
            {
                "md5": md5,
                "title": title,
                "author": author,
                "filename": "",
                "format": matched_fmt,
                "norm_title": _archive_title_norm(title),
                "source": "active_job",
            }
        )
        queued += 1
        if job_dict:
            jobs.append(job_dict)
        outcomes.append(
            {
                "candidate_id": cid,
                "title": title,
                "author": author,
                "status": "queued",
                "md5": md5,
                "format": matched_fmt,
                "job_id": job_id,
            }
        )

    return {
        "enabled": True,
        "feed_type": feed_type,
        "checked": checked,
        "queued": queued,
        "not_found": not_found,
        "skipped_in_archive": skipped_in_archive,
        "jobs": jobs,
        "items": outcomes,
    }


async def run_auto_fetch_for_feed(
    db: Database,
    *,
    feed_type: Literal["for_you", "tbr", "hunt"],
    hunt_id: Optional[int] = None,
    search_fn: Callable[..., Awaitable[dict[str, Any]]],
    enqueue_fn: Callable[..., Any],
    cfg: Optional[dict[str, Any]] = None,
    active_jobs: Optional[list[dict[str, Any]]] = None,
    max_per_run_override: Optional[int] = None,
    max_checks_override: Optional[int] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> dict[str, Any]:
    """Process-locked wrapper around _run_auto_fetch_unlocked."""
    async with auto_fetch_lock:
        return await _run_auto_fetch_unlocked(
            db,
            feed_type=feed_type,
            hunt_id=hunt_id,
            search_fn=search_fn,
            enqueue_fn=enqueue_fn,
            cfg=cfg,
            active_jobs=active_jobs,
            max_per_run_override=max_per_run_override,
            max_checks_override=max_checks_override,
            progress_cb=progress_cb,
        )


async def run_auto_fetch_across_feeds(
    db: Database,
    *,
    targets: list[tuple[Literal["for_you", "tbr", "hunt"], Optional[int]]],
    search_fn: Callable[..., Awaitable[dict[str, Any]]],
    enqueue_fn: Callable[..., Any],
    cfg: Optional[dict[str, Any]] = None,
    active_jobs: Optional[list[dict[str, Any]]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> dict[str, Any]:
    """Atomically run Auto-hent across multiple feeds/hunts under one lock and global caps."""
    async with auto_fetch_lock:
        eff_cfg = cfg or get_discovery_config(db, include_secrets=False)
        max_per_run = max(1, int(eff_cfg.get("auto_fetch_max_per_run", 2)))
        remaining_queued = max_per_run
        remaining_checks = max(max_per_run * 4, 8)
        total_checked = 0
        total_queued = 0
        total_not_found = 0
        total_skipped = 0
        per_feed: list[dict[str, Any]] = []

        effective_active_jobs: Optional[list[dict[str, Any]]] = (
            list(active_jobs) if active_jobs is not None else None
        )
        for feed_kind, hid in targets:
            if remaining_queued <= 0 or remaining_checks <= 0:
                break
            af = await _run_auto_fetch_unlocked(
                db,
                feed_type=feed_kind,
                hunt_id=hid,
                search_fn=search_fn,
                enqueue_fn=enqueue_fn,
                cfg=eff_cfg,
                active_jobs=effective_active_jobs,
                max_per_run_override=remaining_queued,
                max_checks_override=remaining_checks,
                progress_cb=progress_cb,
            )
            if effective_active_jobs is not None:
                seen_job_ids = {str(j.get("id") or "") for j in effective_active_jobs if isinstance(j, dict) and j.get("id")}
                for j in af.get("jobs") or []:
                    if isinstance(j, dict):
                        jid = str(j.get("id") or "")
                        entry = dict(j)
                        entry.setdefault("job_type", "download")
                        entry.setdefault("status", "queued")
                        if not jid or jid not in seen_job_ids:
                            effective_active_jobs.append(entry)
                            if jid:
                                seen_job_ids.add(jid)
                for it in af.get("items") or []:
                    if isinstance(it, dict) and it.get("status") == "queued":
                        jid = str(it.get("job_id") or "")
                        if not jid or jid not in seen_job_ids:
                            effective_active_jobs.append(
                                {
                                    "id": jid,
                                    "job_type": "download",
                                    "status": "queued",
                                    "md5": str(it.get("md5") or "").strip().lower(),
                                    "title": str(it.get("title") or ""),
                                    "author": str(it.get("author") or ""),
                                    "target_format": str(it.get("format") or "epub"),
                                }
                            )
                            if jid:
                                seen_job_ids.add(jid)
            checked_i = int(af.get("checked") or 0)
            queued_i = int(af.get("queued") or 0)
            total_checked += checked_i
            total_queued += queued_i
            total_not_found += int(af.get("not_found") or 0)
            total_skipped += int(af.get("skipped_in_archive") or 0)
            remaining_queued = max(0, remaining_queued - queued_i)
            remaining_checks = max(0, remaining_checks - checked_i)
            per_feed.append(af)

        return {
            "enabled": True,
            "checked": total_checked,
            "queued": total_queued,
            "not_found": total_not_found,
            "skipped_in_archive": total_skipped,
            "feeds": per_feed,
        }
