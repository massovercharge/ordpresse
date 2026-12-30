"""LAN-protected FastAPI router for Opdag AI book recommendation engine."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any, Literal, Optional

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
import httpx

from ordpresse.db import Database
from ordpresse.services.discovery.autofetch import run_auto_fetch_across_feeds, run_auto_fetch_for_feed
from ordpresse.services.discovery.enrichment import (
    add_hardcover_want_to_read,
    enrich_candidates_goodreads_ratings,
)
from ordpresse.services.discovery.hunts import run_book_hunt
from ordpresse.services.discovery.llm_client import LLMRateLimitError, validate_llm_base_url
from ordpresse.services.discovery.pipeline import run_discovery_pipeline
from ordpresse.services.discovery.schemas import (
    CalibrationRespondBatch,
    CalibrationRespondItem,
    CandidateMarkReadPayload,
    DiscoveryConfigPatchPayload,
    GoodreadsRatingsLookupPayload,
    HuntCreatePayload,
    HuntPatchPayload,
    SignalKeyPatchPayload,
    SignalPatchPayload,
    TasteSummaryPatchPayload,
)
from ordpresse.services.discovery.signals import import_goodreads_csv, sync_discovery_signals
from ordpresse.services.discovery.store import (
    clear_auto_fetch_not_found,
    create_hunt,
    delete_hunt,
    delete_recommendation_for_candidate,
    get_book_candidate,
    get_discovery_config,
    get_hunt,
    get_hunt_feed,
    get_recommendation_feed,
    get_signal_counts,
    list_auto_fetch_history,
    list_hunts,
    list_signals,
    promote_candidate_to_tbr,
    save_discovery_config,
    set_signal_dnf_override,
    update_hunt,
    upsert_signal,
    validate_preferred_languages_input,
)
from ordpresse.services.discovery.taste import (
    apply_hypothesis_action,
    ensure_signal_profiles,
    generate_calibration_questions,
    get_taste_summary_state,
    is_taste_summary_stale,
    save_calibration_responses,
    synthesize_taste_summary,
    taste_recompute_lock as _taste_recompute_lock,
)
from ordpresse.services.hardcover_sync import mark_hardcover_book_read
from ordpresse.web.state import book_job_queue, goodreads_service, hardcover_sync_service, mirror_prober

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/discovery", tags=["discovery"])


# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------


@router.get("/config")
def api_get_discovery_config():
    with Database() as db:
        return get_discovery_config(db, include_secrets=False)


@router.patch("/config")
def api_patch_discovery_config(payload: DiscoveryConfigPatchPayload):
    with Database() as db:
        updates: dict[str, Any] = {}
        if payload.llm_api_base_url is not None:
            try:
                updates["llm_api_base_url"] = validate_llm_base_url(
                    payload.llm_api_base_url,
                    resolve_dns=True,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if payload.clear_llm_api_key:
            updates["llm_api_key"] = ""
            updates["llm_disabled"] = True
        elif payload.llm_api_key is not None:
            updates["llm_api_key"] = payload.llm_api_key
            if payload.llm_api_key.strip():
                updates["llm_disabled"] = False
        if payload.llm_model is not None:
            updates["llm_model"] = payload.llm_model
        if payload.clear_hardcover_token:
            updates["hardcover_api_token"] = ""
            updates["hardcover_disabled"] = True
        elif payload.hardcover_api_token is not None:
            updates["hardcover_api_token"] = payload.hardcover_api_token
            if payload.hardcover_api_token.strip():
                updates["hardcover_disabled"] = False
        if payload.enable_time_decay_beta is not None:
            updates["enable_time_decay_beta"] = payload.enable_time_decay_beta
        if payload.blocked_authors is not None:
            updates["blocked_authors"] = payload.blocked_authors
        if payload.blocked_genres is not None:
            updates["blocked_genres"] = payload.blocked_genres
        if payload.preferred_languages is not None:
            try:
                updates["preferred_languages"] = validate_preferred_languages_input(payload.preferred_languages)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if payload.auto_fetch_enabled is not None:
            updates["auto_fetch_enabled"] = payload.auto_fetch_enabled
        if payload.auto_fetch_min_score is not None:
            updates["auto_fetch_min_score"] = payload.auto_fetch_min_score
        if payload.auto_fetch_max_per_run is not None:
            updates["auto_fetch_max_per_run"] = payload.auto_fetch_max_per_run
        if payload.auto_fetch_feeds is not None:
            updates["auto_fetch_feeds"] = payload.auto_fetch_feeds
        if payload.auto_fetch_format is not None:
            updates["auto_fetch_format"] = payload.auto_fetch_format
        save_discovery_config(db, **updates)
        return get_discovery_config(db, include_secrets=False)


@router.get("/auto-fetch/history")
def api_get_auto_fetch_history(limit: int = Query(default=50, ge=1, le=200)):
    with Database() as db:
        return {"items": list_auto_fetch_history(db, limit=limit, active_jobs=book_job_queue.list_jobs(limit=50))}


@router.delete("/auto-fetch/history")
def api_clear_auto_fetch_not_found():
    with Database() as db:
        return {"cleared": clear_auto_fetch_not_found(db, active_jobs=book_job_queue.list_jobs(limit=50))}


@router.post("/auto-fetch/run")
async def api_run_auto_fetch_manual(sync: bool = Query(default=False)):
    """Run Auto-hent across selected feeds without making any LLM/AI calls."""
    with Database() as db:
        cfg = get_discovery_config(db, include_secrets=False)
        if not cfg["auto_fetch_enabled"]:
            raise HTTPException(
                status_code=400,
                detail="Auto-hent er slået fra. Slå det til først for at køre manuelt.",
            )
        selected_feeds = list(cfg.get("auto_fetch_feeds") or [])
        if not selected_feeds:
            raise HTTPException(
                status_code=400,
                detail="Ingen feeds er valgt til Auto-hent.",
            )
        hunts = list_hunts(db) if "hunt" in selected_feeds else []

    async def _run_all(run_db: Database, progress_cb=None) -> dict[str, Any]:
        run_cfg = get_discovery_config(run_db, include_secrets=False)
        targets: list[tuple[Literal["for_you", "tbr", "hunt"], Optional[int]]] = []
        for f in ("for_you", "tbr"):
            if f in selected_feeds:
                targets.append((f, None))
        if "hunt" in selected_feeds:
            for h in hunts:
                targets.append(("hunt", int(h["id"])))

        af_summary = await run_auto_fetch_across_feeds(
            run_db,
            targets=targets,
            search_fn=mirror_prober.search_books,
            enqueue_fn=book_job_queue.enqueue_download,
            cfg=run_cfg,
            active_jobs=book_job_queue.list_jobs(limit=50),
            progress_cb=progress_cb,
        )
        return {"status": "completed", "auto_fetch": af_summary}

    if sync:
        with Database() as db:
            res = await _run_all(db)
            return {"status": "done", "result": res}

    async def _runner(job):
        def _cb(pct: int, msg: str) -> None:
            job.progress_pct = pct
            job.stage = msg

        with Database() as run_db:
            res = await _run_all(run_db, progress_cb=_cb)
        af = res.get("auto_fetch") or {}
        if int(af.get("queued") or 0) > 0:
            job.stage = f"Færdig — {af['queued']} sat i auto-hent (0 AI-kald)!"
        else:
            job.stage = f"Færdig — 0 nye hentet ({af.get('checked', 0)} tjekket, 0 AI-kald)."
        return res

    job = book_job_queue.enqueue_discovery("autofetch:manual", "Auto-hent fra Opdag", _runner)
    return JSONResponse(status_code=202, content={"status": "queued", "job": job.to_dict()})


# ---------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------


def _enqueue_taste_update_if_stale(db: Database) -> Optional[dict[str, Any]]:
    cfg = get_discovery_config(db, include_secrets=True)
    if not cfg["llm_configured"] or not is_taste_summary_stale(db) or _taste_recompute_lock.locked():
        return None

    async def _taste_runner(job):
        job.progress_pct = 20
        job.stage = "Opdaterer smagsprofil (1 AI-kald)..."
        if _taste_recompute_lock.locked():
            job.stage = "Smagsprofil opdateres allerede."
            return {"status": "busy"}
        async with _taste_recompute_lock:
            with Database() as run_db:
                run_cfg = get_discovery_config(run_db, include_secrets=True)
                try:
                    res = await synthesize_taste_summary(run_db, run_cfg, force_full=False, pre_profile=False)
                except LLMRateLimitError as exc:
                    job.stage = "LLM-kvote overskredet (HTTP 429) — skift model (fx gemini-3.5-flash-lite) eller prøv senere."
                    return {"status": "rate_limited", "error": str(exc)}
                except Exception as exc:
                    logger.warning("Taste auto-update failed: %s", exc)
                    job.stage = f"Smagsprofil-fejl: {exc}"
                    return {"status": "error", "error": str(exc)}
        job.progress_pct = 100
        job.stage = "Smagsprofil opdateret!" if res.get("status") == "completed" else f"Smagsprofil: {res.get('status', 'klar')}"
        return res

    job = book_job_queue.enqueue_discovery("discovery:taste", "Opdaterer smagsprofil", _taste_runner)
    return job.to_dict()


@router.post("/sync-signals")
async def api_sync_signals(fetch_remote: bool = Query(default=True)):
    with Database() as db:
        res = await sync_discovery_signals(db, goodreads_service, fetch_remote=fetch_remote)
        queued_job = _enqueue_taste_update_if_stale(db)
        res["taste_queued"] = queued_job is not None
        res["job"] = queued_job
        res["taste_update"] = None
        res["taste_state"] = get_taste_summary_state(db)
        return res


@router.post("/import-goodreads-csv")
async def api_import_goodreads_csv(file: UploadFile = File(...)):
    raw = await file.read(10 * 1024 * 1024 + 1)
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV-filen er for stor (maks. 10 MB).")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1", errors="replace")

    with Database() as db:
        res = import_goodreads_csv(db, text)
        if res.get("status") != "ok" or int(res.get("rows_parsed") or 0) == 0:
            raise HTTPException(
                status_code=400,
                detail="Filen ligner ikke en Goodreads CSV-eksport (mangler kolonnerne Title/Book Id).",
            )
        queued_job = _enqueue_taste_update_if_stale(db)
        res["taste_queued"] = queued_job is not None
        res["job"] = queued_job
        res["taste_update"] = None
        res["taste_state"] = get_taste_summary_state(db)
        return res


@router.get("/signals")
def api_list_signals(signal_type: Optional[str] = Query(default=None)):
    with Database() as db:
        types = [signal_type] if signal_type else None
        return {
            "signals": list_signals(db, signal_types=types, limit=300),
            "counts": get_signal_counts(db),
        }


@router.patch("/signals")
def api_patch_signal_body(payload: SignalKeyPatchPayload):
    """Proxy-safe signal override endpoint (avoids %2F issues when book titles contain '/')."""
    with Database() as db:
        updated = set_signal_dnf_override(db, payload.signal_key, payload.dnf_overridden)
        if updated is None:
            raise HTTPException(status_code=404, detail="Signal ikke fundet.")
        return {"signal": updated}


@router.patch("/signals/{signal_key:path}")
def api_patch_signal(signal_key: str, payload: SignalPatchPayload):
    with Database() as db:
        updated = set_signal_dnf_override(db, signal_key, payload.dnf_overridden)
        if updated is None:
            raise HTTPException(status_code=404, detail="Signal ikke fundet.")
        return {"signal": updated}


# ---------------------------------------------------------------------
# Discovery Run & Feeds
# ---------------------------------------------------------------------


@router.post("/run")
async def api_run_discovery(
    feed: Literal["for_you", "tbr"] = Query(default="for_you"),
    sync: bool = Query(default=False),
):
    if sync:
        with Database() as db:
            res = await run_discovery_pipeline(db, feed_type=feed)
            if (
                res.get("status") == "completed"
                and res.get("mode") == "llm"
                and get_discovery_config(db, include_secrets=False)["auto_fetch_enabled"]
            ):
                res["auto_fetch"] = await run_auto_fetch_for_feed(
                    db,
                    feed_type=feed,
                    search_fn=mirror_prober.search_books,
                    enqueue_fn=book_job_queue.enqueue_download,
                    active_jobs=book_job_queue.list_jobs(limit=50),
                )
            return {"status": "done", "result": res}

    title = "Opdag: Til dig" if feed == "for_you" else "Opdag: Rank Min TBR"

    async def _runner(job):
        def _cb(pct: int, msg: str) -> None:
            job.progress_pct = pct
            job.stage = msg

        with Database() as run_db:
            result = await run_discovery_pipeline(run_db, feed_type=feed, progress_cb=_cb)
            af_res = None
            if (
                result.get("status") == "completed"
                and result.get("mode") == "llm"
                and get_discovery_config(run_db, include_secrets=False)["auto_fetch_enabled"]
            ):
                af_res = await run_auto_fetch_for_feed(
                    run_db,
                    feed_type=feed,
                    search_fn=mirror_prober.search_books,
                    enqueue_fn=book_job_queue.enqueue_download,
                    active_jobs=book_job_queue.list_jobs(limit=50),
                    progress_cb=_cb,
                )
                result["auto_fetch"] = af_res
        if result.get("status") == "rate_limited":
            job.stage = "LLM-kvote overskredet (HTTP 429) — skift model (fx gemini-3.5-flash-lite) eller prøv senere."
        elif result.get("status") == "partial_error":
            job.stage = "Midlertidig LLM-fejl — eksisterende feed bevaret."
        elif result.get("mode") == "metadata_only":
            job.stage = f"Færdig (metadata-tilstand, {result.get('ranked', 0)} bøger)"
        elif result.get("status") == "no_candidates":
            job.stage = "Ingen nye kandidater fundet endnu."
        elif af_res and af_res.get("queued", 0) > 0:
            job.stage = f"Færdig — {result.get('ranked', 0)} anbefalinger · {af_res['queued']} sat i auto-hent!"
        elif feed == "for_you":
            if int(result.get("ranked") or 0) == 0:
                job.stage = "Færdig — ingen nye kandidater over kvalitetsgrænsen denne gang (prøv igen for flere)."
            else:
                job.stage = f"Færdig — {result.get('ranked', 0)} anbefalinger tilføjet!"
        else:
            job.stage = f"Færdig — {result.get('ranked', 0)} anbefalinger rangeret!"
        return result

    job = book_job_queue.enqueue_discovery(f"discovery:{feed}", title, _runner)
    return JSONResponse(status_code=202, content={"status": "queued", "job": job.to_dict()})


@router.get("/jobs")
def api_discovery_jobs():
    all_jobs = book_job_queue.list_jobs(limit=30)
    disc_jobs = [j for j in all_jobs if j.get("job_type") == "discovery"]
    active = sum(1 for j in disc_jobs if j.get("status") in ("queued", "running"))
    return {"jobs": disc_jobs, "active_count": active}


@router.get("/feed")
def api_get_discovery_feed(
    feed: Literal["for_you", "tbr"] = Query(default="for_you"),
    language: Optional[str] = Query(default=None),
    max_pages: Optional[int] = Query(default=None, ge=1, le=5000),
    limit: int = Query(default=100, ge=1, le=200),
):
    with Database() as db:
        cfg = get_discovery_config(db, include_secrets=False)
        items = get_recommendation_feed(
            db,
            feed,
            language=language,
            max_pages=max_pages,
            limit=limit,
            active_jobs=book_job_queue.list_jobs(limit=50),
        )
        return {
            "feed": feed,
            "mode": "llm" if cfg["llm_configured"] else "metadata_only",
            "llm_configured": cfg["llm_configured"],
            "preferred_languages": cfg["preferred_languages"],
            "auto_fetch_enabled": bool(cfg["auto_fetch_enabled"]),
            "auto_fetch_min_score": cfg["auto_fetch_min_score"],
            "count": len(items),
            "items": items,
        }


@router.post("/candidates/{candidate_id}/want-to-read")
async def api_candidate_want_to_read(candidate_id: int):
    with Database() as db:
        cand = get_book_candidate(db, candidate_id)
        if cand is None:
            raise HTTPException(status_code=404, detail="Bogkandidat ikke fundet.")
        disc_cfg = get_discovery_config(db, include_secrets=True)
        gr_cfg = db.get_goodreads_config()

    hc_token = str(disc_cfg.get("hardcover_api_token") or "").strip()
    gr_cookie = str(gr_cfg.get("cookie_header") or "").strip()

    hc_ok = False
    hc_id = str(cand.get("hardcover_id") or "").strip()
    hc_detail = ""
    if hc_token:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=6.0), follow_redirects=True) as client:
            hc_res = await add_hardcover_want_to_read(
                client,
                hc_token,
                hardcover_id=hc_id,
                title=cand.get("title") or "",
                author=cand.get("author") or "",
            )
        hc_ok = bool(hc_res.get("synced"))
        if hc_ok:
            hardcover_sync_service.reset_cache()
        if hc_res.get("hardcover_id"):
            hc_id = str(hc_res["hardcover_id"])
        hc_detail = str(hc_res.get("detail") or "")

    gr_ok = False
    gr_id = str(cand.get("goodreads_id") or "").strip()
    gr_detail = ""
    if gr_cookie or not hc_token:
        try:
            gr_res = await goodreads_service.add_to_want_to_read(
                goodreads_book_id=gr_id,
                title=cand.get("title") or "",
                author=cand.get("author") or "",
                isbn13=cand.get("isbn13") or "",
                num_pages=int(cand.get("pages") or 0),
                pub_year=str(cand.get("pub_year") or ""),
                cover_url=cand.get("cover_url") or "",
            )
            gr_ok = bool(gr_res.get("remote_synced"))
            if gr_res.get("goodreads_book_id"):
                gr_id = str(gr_res["goodreads_book_id"])
            gr_detail = str(gr_res.get("detail") or "")
        except Exception as exc:
            gr_detail = f"Goodreads-synk fejlede: {exc}"
            logger.warning("Best-effort Goodreads WTR failed for candidate %s: %s", candidate_id, exc)

    # Immediately promote candidate to local TBR pool (no synthetic IDs in goodreads_want_to_read)
    with Database() as db:
        promote_candidate_to_tbr(db, candidate_id, goodreads_id=gr_id, hardcover_id=hc_id)

    remote_synced = hc_ok or gr_ok
    if hc_ok and gr_ok:
        detail = "Tilføjet til både Hardcover og Goodreads Want-to-Read!"
    elif hc_ok:
        detail = "Tilføjet til Hardcover Want-to-Read!"
    elif gr_ok:
        detail = "Tilføjet til Goodreads Want-to-Read!"
    else:
        detail = hc_detail or gr_detail or "Gemt lokalt på Want-to-Read."

    return {
        "status": "synced" if remote_synced else "local_only",
        "remote_synced": remote_synced,
        "hardcover_synced": hc_ok,
        "goodreads_synced": gr_ok,
        "hardcover_id": hc_id,
        "goodreads_book_id": gr_id,
        "detail": detail,
    }


@router.post("/candidates/{candidate_id}/dismiss")
def api_candidate_dismiss(candidate_id: int):
    with Database() as db:
        cand = get_book_candidate(db, candidate_id)
        if cand is None:
            raise HTTPException(status_code=404, detail="Bogkandidat ikke fundet.")
        gr_id = cand.get("goodreads_id") or ""
        norm_key = cand.get("normalized_key") or db.normalize_book_key(cand["title"], cand["author"])
        sig_key = f"gr:{gr_id}" if gr_id else f"norm:{norm_key}"
        sig = upsert_signal(
            db,
            signal_key=sig_key,
            goodreads_id=gr_id,
            title=cand["title"],
            author=cand.get("author") or "",
            signal_type="dismissed",
            weight=-1.0,
            source="user_dismiss",
            candidate_id=cand["id"],
        )
        return {"status": "dismissed", "signal": sig}


def _validate_iso_date(raw: Optional[str], label: str) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", clean):
        raise HTTPException(status_code=400, detail=f"Ugyldig {label} (brug ÅÅÅÅ-MM-DD).")
    try:
        datetime.strptime(clean, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Ugyldig {label}.") from exc
    return clean


def _resolve_mark_read_dates(payload: CandidateMarkReadPayload, today_str: str) -> dict[str, Any]:
    mode = payload.date_mode
    if mode == "unknown":
        return {
            "signal_date": "",
            "gr_started_at": "",
            "gr_finished_at": "",
            "hc_started_at": None,
            "hc_finished_at": None,
            "hc_precision": None,
        }
    if mode == "today":
        return {
            "signal_date": today_str,
            "gr_started_at": "",
            "gr_finished_at": today_str,
            "hc_started_at": None,
            "hc_finished_at": today_str,
            "hc_precision": None,
        }
    if mode == "year":
        if payload.year is None:
            raise HTTPException(status_code=400, detail="Angiv et årstal.")
        y_str = f"{int(payload.year):04d}"
        return {
            "signal_date": y_str,
            "gr_started_at": "",
            "gr_finished_at": y_str,
            "hc_started_at": None,
            "hc_finished_at": f"{y_str}-01-01",
            "hc_precision": None,
        }
    if mode == "month":
        if payload.year is None or payload.month is None:
            raise HTTPException(status_code=400, detail="Angiv både år og måned.")
        ym_str = f"{int(payload.year):04d}-{int(payload.month):02d}"
        return {
            "signal_date": ym_str,
            "gr_started_at": "",
            "gr_finished_at": ym_str,
            "hc_started_at": None,
            "hc_finished_at": f"{ym_str}-01",
            "hc_precision": None,
        }
    if mode == "date":
        fin = _validate_iso_date(payload.finished_at, "slutdato")
        if not fin:
            raise HTTPException(status_code=400, detail="Vælg en slutdato.")
        return {
            "signal_date": fin,
            "gr_started_at": "",
            "gr_finished_at": fin,
            "hc_started_at": None,
            "hc_finished_at": fin,
            "hc_precision": None,
        }
    # mode == "range"
    start = _validate_iso_date(payload.started_at, "startdato")
    fin = _validate_iso_date(payload.finished_at, "slutdato")
    if not fin:
        raise HTTPException(status_code=400, detail="Vælg en slutdato.")
    if start and start > fin:
        raise HTTPException(status_code=400, detail="Startdato må ikke være efter slutdato.")
    return {
        "signal_date": fin,
        "gr_started_at": start,
        "gr_finished_at": fin,
        "hc_started_at": start or None,
        "hc_finished_at": fin,
        "hc_precision": None,
    }


@router.post("/candidates/{candidate_id}/mark-read")
async def api_candidate_mark_read(candidate_id: int, payload: CandidateMarkReadPayload):
    today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
    dates = _resolve_mark_read_dates(payload, today_str)

    with Database() as db:
        cand = get_book_candidate(db, candidate_id)
        if cand is None:
            raise HTTPException(status_code=404, detail="Bogkandidat ikke fundet.")
        disc_cfg = get_discovery_config(db, include_secrets=True)
        gr_cfg = db.get_goodreads_config()

    hc_token = str(disc_cfg.get("hardcover_api_token") or "").strip()
    gr_enabled = bool(gr_cfg.get("enabled"))
    gr_cookie = str(gr_cfg.get("cookie_header") or "").strip()

    hc_ok = False
    hc_date_ok = True
    hc_id = str(cand.get("hardcover_id") or "").strip()
    hc_detail = ""
    if hc_token:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0), follow_redirects=True) as client:
            hc_res = await mark_hardcover_book_read(
                client,
                hc_token,
                hardcover_id=hc_id,
                title=cand.get("title") or "",
                author=cand.get("author") or "",
                rating=float(payload.rating) if payload.rating is not None else None,
                started_at=dates["hc_started_at"],
                finished_at=dates["hc_finished_at"],
                finished_at_precision=dates["hc_precision"],
            )
        hc_ok = bool(hc_res.get("synced"))
        hc_date_ok = hc_res.get("date_synced") is not False
        if hc_ok:
            hardcover_sync_service.reset_cache()
        if hc_res.get("hardcover_id"):
            hc_id = str(hc_res["hardcover_id"])
        hc_detail = str(hc_res.get("detail") or "")

    gr_ok = False
    gr_id = str(cand.get("goodreads_id") or "").strip()
    gr_detail = ""
    if gr_enabled and gr_cookie:
        try:
            gr_res = await goodreads_service.mark_book_read(
                goodreads_book_id=gr_id,
                title=cand.get("title") or "",
                author=cand.get("author") or "",
                isbn13=cand.get("isbn13") or "",
                rating=payload.rating,
                started_at=dates["gr_started_at"],
                finished_at=dates["gr_finished_at"],
            )
            gr_ok = bool(gr_res.get("remote_synced"))
            if gr_res.get("goodreads_book_id"):
                gr_id = str(gr_res["goodreads_book_id"])
            gr_detail = str(gr_res.get("detail") or "")
        except Exception as exc:
            gr_detail = f"Goodreads-synk fejlede: {exc}"
            logger.warning("Best-effort Goodreads mark-read failed for candidate %s: %s", candidate_id, exc)

    if payload.rating == 5:
        sig_type, weight, int_rating = "favorite", 2.0, 5
    elif payload.rating == 4:
        sig_type, weight, int_rating = "like", 1.0, 4
    elif payload.rating in (1, 2):
        sig_type, weight, int_rating = "dislike", -1.0, int(payload.rating)
    else:
        sig_type, weight, int_rating = "read", 0.0, int(payload.rating or 0)

    with Database() as db:
        norm_key = cand.get("normalized_key") or db.normalize_book_key(cand["title"], cand.get("author") or "")
        safe_gr = gr_id if (gr_id and gr_id.isdigit()) else ""
        if safe_gr:
            other = db.cache_conn.execute(
                "SELECT id FROM book_candidates WHERE goodreads_id = ? AND id != ?",
                (safe_gr, int(cand["id"])),
            ).fetchone()
            if other is not None:
                safe_gr = ""
        existing_sig = db.cache_conn.execute(
            "SELECT signal_key FROM discovery_signals WHERE candidate_id = ? OR (normalized_key != '' AND normalized_key = ?) ORDER BY updated_at DESC LIMIT 1",
            (int(cand["id"]), norm_key),
        ).fetchone()
        sig_key = (
            str(existing_sig["signal_key"])
            if existing_sig is not None
            else (f"gr:{safe_gr}" if safe_gr else (f"hc:{hc_id}" if hc_id else f"norm:{norm_key}"))
        )
        sig = upsert_signal(
            db,
            signal_key=sig_key,
            goodreads_id=safe_gr,
            title=cand["title"],
            author=cand.get("author") or "",
            signal_type=sig_type,
            weight=weight,
            rating=int_rating,
            source="user_mark_read",
            signal_date=dates["signal_date"],
            candidate_id=cand["id"],
        )
        # Keep external IDs, demote TBR entries out of the TBR pool, and clear stale local WTR cache
        with db._write_lock:
            with db.cache_conn:
                db.cache_conn.execute(
                    """
                    UPDATE book_candidates SET
                        source = CASE WHEN source = 'tbr' THEN 'signal' ELSE source END,
                        hardcover_id = CASE WHEN ? != '' THEN ? ELSE hardcover_id END,
                        goodreads_id = COALESCE(NULLIF(goodreads_id, ''), NULLIF(?, ''))
                    WHERE id = ?
                    """,
                    (hc_id, hc_id, safe_gr, int(cand["id"])),
                )
                if safe_gr:
                    db.cache_conn.execute(
                        "DELETE FROM goodreads_want_to_read WHERE goodreads_book_id = ?",
                        (safe_gr,),
                    )
                if norm_key:
                    db.cache_conn.execute(
                        "DELETE FROM goodreads_want_to_read WHERE norm_key = ?",
                        (norm_key,),
                    )
        delete_recommendation_for_candidate(db, "for_you", int(cand["id"]))
        delete_recommendation_for_candidate(db, "tbr", int(cand["id"]))
        queued_job = _enqueue_taste_update_if_stale(db) if payload.rating is not None else None

    remote_synced = hc_ok or gr_ok
    warnings_list: list[str] = []
    if hc_ok and not hc_date_ok and hc_detail:
        warnings_list.append(hc_detail)
    if gr_ok and gr_detail:
        warnings_list.append(gr_detail)

    if hc_ok and gr_ok:
        detail = "Markeret som læst på både Hardcover og Goodreads!"
    elif hc_ok:
        detail = "Markeret som læst på Hardcover!"
    elif gr_ok:
        detail = "Markeret som læst på Goodreads!"
    else:
        detail = hc_detail or gr_detail or "Markeret som læst lokalt i Ordpresse."

    if warnings_list:
        detail = f"{detail} ({' · '.join(warnings_list)})"

    return {
        "status": "synced" if remote_synced else "local_only",
        "remote_synced": remote_synced,
        "hardcover_synced": hc_ok,
        "goodreads_synced": gr_ok,
        "hardcover_id": hc_id,
        "goodreads_book_id": gr_id,
        "signal": sig,
        "signal_date": dates["signal_date"],
        "taste_queued": queued_job is not None,
        "has_warning": bool(warnings_list),
        "job": queued_job,
        "detail": detail,
    }


# ---------------------------------------------------------------------
# Taste Summary & A/B Calibration
# ---------------------------------------------------------------------


@router.get("/taste-summary")
def api_get_taste_summary():
    with Database() as db:
        return get_taste_summary_state(db)


@router.patch("/taste-summary")
async def api_patch_taste_summary(payload: TasteSummaryPatchPayload):
    may_recompute = (
        bool(payload.recompute)
        or payload.enable_time_decay_beta is not None
        or (payload.hypothesis is not None and payload.hypothesis.action in ("reject", "edit"))
    )

    def _apply_mutations() -> bool:
        with Database() as db:
            should_recompute = bool(payload.recompute)
            if payload.enable_time_decay_beta is not None:
                prev = get_discovery_config(db, include_secrets=False)["enable_time_decay_beta"]
                save_discovery_config(db, enable_time_decay_beta=payload.enable_time_decay_beta)
                if prev != payload.enable_time_decay_beta:
                    should_recompute = True
            if payload.hypothesis is not None:
                try:
                    _, changed = apply_hypothesis_action(
                        db,
                        hypothesis_id=payload.hypothesis.id,
                        action=payload.hypothesis.action,
                        statement=payload.hypothesis.statement,
                    )
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if changed and payload.hypothesis.action in ("reject", "edit"):
                    should_recompute = True
            return should_recompute

    recompute_result: Optional[dict[str, Any]] = None
    if may_recompute:
        if _taste_recompute_lock.locked():
            raise HTTPException(
                status_code=409,
                detail="Smagsprofilen genberegnes allerede — vent et øjeblik.",
            )
        async with _taste_recompute_lock:
            should_recompute = _apply_mutations()
            if should_recompute:
                with Database() as db:
                    cfg = get_discovery_config(db, include_secrets=True)
                    if cfg["llm_configured"]:
                        try:
                            recompute_result = await synthesize_taste_summary(
                                db, cfg, force_full=True, pre_profile=False
                            )
                        except LLMRateLimitError as exc:
                            logger.warning("Full taste recompute rate-limited: %s", exc)
                            recompute_result = {"status": "rate_limited", "updated": False, "error": str(exc)}
                        except Exception as exc:
                            logger.warning("Full taste recompute failed: %s", exc)
                            recompute_result = {"status": "error", "updated": False, "error": str(exc)}
                    else:
                        recompute_result = {"status": "not_configured", "updated": False}
    else:
        _apply_mutations()

    with Database() as db:
        state = get_taste_summary_state(db)
    if recompute_result is not None:
        state["recompute_result"] = recompute_result
    return state


@router.post("/calibration/generate")
async def api_calibration_generate():
    with Database() as db:
        cfg = get_discovery_config(db, include_secrets=True)
        if not cfg["llm_configured"]:
            return {"status": "not_configured", "questions": []}
        try:
            return await generate_calibration_questions(db, cfg)
        except LLMRateLimitError as exc:
            raise HTTPException(
                status_code=429,
                detail="LLM-kvote overskredet (HTTP 429) — skift model (fx gemini-3.5-flash-lite) eller prøv senere.",
            ) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Kunne ikke generere A/B-kort: {exc}") from exc


@router.post("/calibration/respond")
async def api_calibration_respond(payload: CalibrationRespondBatch | CalibrationRespondItem):
    with Database() as db:
        items = (
            [it.model_dump() for it in payload.responses]
            if isinstance(payload, CalibrationRespondBatch)
            else [payload.model_dump()]
        )
        res = save_calibration_responses(db, items)
        queued_job = _enqueue_taste_update_if_stale(db)
        res["taste_queued"] = queued_job is not None
        res["job"] = queued_job
        res["taste_update"] = None
        return res


# ---------------------------------------------------------------------
# Concept Hunters ("Bog-Jagter")
# ---------------------------------------------------------------------


@router.get("/hunts")
def api_list_hunts():
    with Database() as db:
        return {"hunts": list_hunts(db)}


@router.post("/hunts", status_code=201)
def api_create_hunt(payload: HuntCreatePayload):
    langs = payload.languages
    if langs:
        try:
            langs = validate_preferred_languages_input(langs)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Ingen understøttede sprogkoder fundet (brug fx da, en, no, sv, de, fr, es).",
            ) from exc
    with Database() as db:
        return create_hunt(
            db,
            name=payload.name,
            description=payload.description,
            seed_authors=payload.seed_authors,
            seed_shelves=payload.seed_shelves,
            languages=langs,
        )


@router.patch("/hunts/{hunt_id}")
def api_update_hunt(hunt_id: int, payload: HuntPatchPayload):
    langs = payload.languages
    if langs:
        try:
            langs = validate_preferred_languages_input(langs)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Ingen understøttede sprogkoder fundet (brug fx da, en, no, sv, de, fr, es).",
            ) from exc
    with Database() as db:
        hunt = update_hunt(
            db,
            hunt_id,
            name=payload.name,
            description=payload.description,
            seed_authors=payload.seed_authors,
            seed_shelves=payload.seed_shelves,
            languages=langs,
        )
        if hunt is None:
            raise HTTPException(status_code=404, detail="Bog-jagt blev ikke fundet.")
        return hunt


@router.delete("/hunts/{hunt_id}")
def api_delete_hunt(hunt_id: int):
    with Database() as db:
        if not delete_hunt(db, hunt_id):
            raise HTTPException(status_code=404, detail="Bog-jagt blev ikke fundet.")
        return {"deleted": True}


@router.post("/hunts/{hunt_id}/run")
async def api_run_hunt(
    hunt_id: int,
    sync: bool = Query(default=False),
    force: bool = Query(default=False),
):
    with Database() as db:
        hunt = get_hunt(db, hunt_id)
        if hunt is None:
            raise HTTPException(status_code=404, detail="Bog-jagt blev ikke fundet.")
        if sync:
            res = await run_book_hunt(db, hunt_id, force=force)
            if (
                res.get("status") == "completed"
                and res.get("mode") == "llm"
                and int(res.get("matches_above_gate") or 0) > 0
                and get_discovery_config(db, include_secrets=False)["auto_fetch_enabled"]
            ):
                res["auto_fetch"] = await run_auto_fetch_for_feed(
                    db,
                    feed_type="hunt",
                    hunt_id=hunt_id,
                    search_fn=mirror_prober.search_books,
                    enqueue_fn=book_job_queue.enqueue_download,
                    active_jobs=book_job_queue.list_jobs(limit=50),
                )
            return {"status": "done", "result": res}

    async def _runner(job):
        def _cb(pct: int, msg: str) -> None:
            job.progress_pct = pct
            job.stage = msg

        with Database() as run_db:
            res = await run_book_hunt(run_db, hunt_id, force=force, progress_cb=_cb)
            af_res = None
            if (
                res.get("status") == "completed"
                and res.get("mode") == "llm"
                and int(res.get("matches_above_gate") or 0) > 0
                and get_discovery_config(run_db, include_secrets=False)["auto_fetch_enabled"]
            ):
                af_res = await run_auto_fetch_for_feed(
                    run_db,
                    feed_type="hunt",
                    hunt_id=hunt_id,
                    search_fn=mirror_prober.search_books,
                    enqueue_fn=book_job_queue.enqueue_download,
                    active_jobs=book_job_queue.list_jobs(limit=50),
                    progress_cb=_cb,
                )
                res["auto_fetch"] = af_res
        if res.get("status") == "rate_limited":
            job.stage = "LLM-kvote overskredet (HTTP 429) — skift model (fx gemini-3.5-flash-lite) eller prøv senere."
        elif res.get("status") == "partial_error":
            job.stage = "Midlertidig LLM-fejl — prøv igen senere."
        elif af_res and af_res.get("queued", 0) > 0:
            job.stage = f"Færdig — {res.get('matches_above_gate', 0)} matches i '{hunt['name']}' · {af_res['queued']} sat i auto-hent!"
        else:
            job.stage = f"Færdig — {res.get('matches_above_gate', 0)} matches i '{hunt['name']}'"
        return res

    job = book_job_queue.enqueue_discovery(f"hunt:{hunt_id}", f"Jagt: {hunt['name']}", _runner)
    return JSONResponse(status_code=202, content={"status": "queued", "job": job.to_dict()})


@router.get("/hunts/{hunt_id}/feed")
def api_get_hunt_feed(
    hunt_id: int,
    language: Optional[str] = Query(default=None),
    max_pages: Optional[int] = Query(default=None, ge=1, le=5000),
    min_concept_score: float = Query(default=60.0, ge=0.0, le=100.0),
    limit: int = Query(default=100, ge=1, le=200),
):
    with Database() as db:
        hunt = get_hunt(db, hunt_id)
        if hunt is None:
            raise HTTPException(status_code=404, detail="Bog-jagt blev ikke fundet.")
        cfg = get_discovery_config(db, include_secrets=False)
        items = get_hunt_feed(
            db,
            hunt_id,
            language=language,
            max_pages=max_pages,
            min_concept_score=min_concept_score,
            limit=limit,
            active_jobs=book_job_queue.list_jobs(limit=50),
        )
        return {
            "hunt": hunt,
            "preferred_languages": cfg["preferred_languages"],
            "auto_fetch_enabled": bool(cfg["auto_fetch_enabled"]),
            "auto_fetch_min_score": cfg["auto_fetch_min_score"],
            "count": len(items),
            "items": items,
        }


@router.post("/goodreads-ratings")
async def api_lookup_goodreads_ratings(payload: GoodreadsRatingsLookupPayload):
    with Database() as db:
        return await enrich_candidates_goodreads_ratings(
            db,
            payload.candidate_ids,
            force=payload.force,
        )
