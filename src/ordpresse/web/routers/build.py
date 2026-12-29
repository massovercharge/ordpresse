"""Router for dictionary build pipeline, SSE progress streaming, and Lyn-Henter peer support."""

import asyncio
import json
import logging
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import List, Optional
import uuid

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse

from ordpresse.config import DEFAULT_BOOKNAME, OUTPUT_DIR
from ordpresse.db import Database
from ordpresse.net_security import safe_resolve_under
from ordpresse.pipeline import Pipeline
from ordpresse.services.opds_service import get_books_dir
from ordpresse.sources.ods_scraper import parse_ods_html
from ordpresse.sources.rate_limiter import coordinator
from ordpresse.web.state import ACTIVE_BUILDS, BuildJob, CacheSubmitPayload

logger = logging.getLogger(__name__)

router = APIRouter()


def _run_background_build(
    job: BuildJob,
    saved_epub_paths: List[Path],
    custom_words: List[str],
    bookname: str,
    full_dictionary: bool,
    allow_network: bool,
    temp_dir: Path,
    main_loop: asyncio.AbstractEventLoop,
    scrape_mode: str = "bookmarklet",
    compact_mode: bool = False,
    plain_eink: bool = False,
):
    """Worker function executed asynchronously to prevent Cloudflare 524 timeouts."""

    def sync_progress(msg: str, pct: int, telemetry: Optional[dict] = None):
        job.progress = pct
        job.message = msg
        payload = {"status": "progress", "percent": pct, "message": msg}
        if telemetry:
            payload["telemetry"] = telemetry
        data = json.dumps(payload)
        main_loop.call_soon_threadsafe(job.publish, data)

    try:
        if job.cancelled:
            raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.")
        job.status = "building"
        pipeline = Pipeline(
            output_dir=OUTPUT_DIR,
            bookname=bookname,
        )
        result = pipeline.run(
            epub_files=saved_epub_paths,
            custom_words=custom_words,
            include_seeds=True,
            full_dictionary=full_dictionary,
            allow_network=allow_network,
            progress_cb=sync_progress,
            is_cancelled=lambda: job.cancelled,
            build_id=job.build_id,
            loop=main_loop,
            scrape_mode=scrape_mode,
            compact_mode=compact_mode,
            plain_eink=plain_eink,
        )
        if job.cancelled:
            raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.")
        job.status = "done"
        job.result = result
        data = json.dumps(
            {
                "status": "done",
                "percent": 100,
                "message": "Færdig!",
                "entry_count": result.entry_count,
                "synonym_count": result.synonym_count,
                "coverage_report": result.coverage_report,
                "download_url": f"/api/download/{job.build_id}",
            }
        )
        main_loop.call_soon_threadsafe(job.publish, data)
    except Exception as exc:
        if job.cancelled:
            logger.info(f"Build {job.build_id} was cancelled by user")
            job.status = "cancelled"
            job.message = "Afbrudt af brugeren"
            data = json.dumps({
                "status": "cancelled",
                "percent": job.progress,
                "message": "Byggeprocessen blev afbrudt af brugeren.",
            })
            main_loop.call_soon_threadsafe(job.publish, data)
        else:
            logger.exception("Build failed")
            job.status = "error"
            job.error = str(exc)
            data = json.dumps({"status": "error", "error": str(exc)})
            main_loop.call_soon_threadsafe(job.publish, data)
    finally:
        # Cleanup temporary uploaded files
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass
        if "pipeline" in locals():
            pipeline.close()


@router.post("/api/build")
async def start_build(
    epub_files: List[UploadFile] = [],
    custom_words: str = Form(""),
    bookname: str = Form(DEFAULT_BOOKNAME),
    full_dictionary: bool = Form(False),
    allow_network: bool = Form(True),
    scrape_mode: str = Form("bookmarklet"),
    archive_book_md5s: str = Form(""),
    compact_mode: bool = Form(False),
    plain_eink: bool = Form(False),
):
    """Trigger an async build job."""
    if len(ACTIVE_BUILDS) > 50:
        finished = sorted(
            (j for j in ACTIVE_BUILDS.values() if j.status in ("done", "error", "cancelled")),
            key=lambda j: j.created_at,
        )
        for old_job in finished[: max(0, len(ACTIVE_BUILDS) - 50)]:
            ACTIVE_BUILDS.pop(old_job.build_id, None)

    build_id = uuid.uuid4().hex[:8]
    job = BuildJob(build_id=build_id)
    ACTIVE_BUILDS[build_id] = job

    # Save uploaded files into a temp directory
    temp_upload_dir = Path(tempfile.mkdtemp(prefix=f"ordpresse_upload_{build_id}_"))
    temp_upload_resolved = temp_upload_dir.resolve()
    saved_paths: List[Path] = []
    seen_paths: set[str] = set()

    try:
        for idx, upload in enumerate(epub_files):
            if not upload.filename:
                continue
            raw_name = Path(upload.filename.replace("\\", "/")).name
            if not raw_name or raw_name in (".", "..") or not raw_name.lower().endswith(".epub"):
                continue
            safe_tail = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)
            safe_name = f"{idx:03d}_{uuid.uuid4().hex[:8]}_{safe_tail}"
            dest = (temp_upload_dir / safe_name).resolve()
            if not dest.is_relative_to(temp_upload_resolved):
                raise HTTPException(status_code=400, detail="Ugyldigt filnavn.")
            content = await upload.read()
            dest.write_bytes(content)
            saved_paths.append(dest)
            seen_paths.add(str(dest))
    except Exception:
        shutil.rmtree(temp_upload_dir, ignore_errors=True)
        ACTIVE_BUILDS.pop(build_id, None)
        raise

    # Include selected books from the local archive without copying/deleting originals
    md5_list = [m.strip().lower() for m in archive_book_md5s.replace("\n", ",").split(",") if m.strip()]
    if md5_list:
        with _get_database() as db:
            archived = {str(b.get("md5") or "").lower(): b for b in db.list_downloaded_books()}
        books_dir = get_books_dir()
        for md5 in md5_list:
            book_rec = archived.get(md5)
            if not book_rec:
                continue
            arch_path = safe_resolve_under(books_dir, str(book_rec.get("filename") or ""))
            if arch_path is not None and arch_path.is_file() and str(arch_path.resolve()) not in seen_paths:
                saved_paths.append(arch_path)
                seen_paths.add(str(arch_path.resolve()))

    parsed_words = [w.strip() for w in custom_words.replace("\n", ",").split(",") if w.strip()]
    is_full = str(full_dictionary).strip().lower() in ("true", "1", "yes", "on")
    is_network = str(allow_network).strip().lower() in ("true", "1", "yes", "on")
    is_compact = str(compact_mode).strip().lower() in ("true", "1", "yes", "on")
    is_plain_eink = str(plain_eink).strip().lower() in ("true", "1", "yes", "on")

    # Run build in a background thread/task to avoid blocking FastAPI event loop
    loop = asyncio.get_running_loop()
    loop.run_in_executor(
        None,
        _run_background_build,
        job,
        saved_paths,
        parsed_words,
        bookname,
        is_full,
        is_network,
        temp_upload_dir,
        loop,
        scrape_mode,
        is_compact,
        is_plain_eink,
    )

    return {"build_id": build_id, "status": "started", "worker_token": job.worker_token}


@router.get("/api/build/events/{build_id}")
async def build_events(build_id: str):
    """Server-Sent Events (SSE) endpoint for live progress streaming."""
    if build_id not in ACTIVE_BUILDS:
        raise HTTPException(status_code=404, detail="Byggejob ikke fundet")

    job = ACTIVE_BUILDS[build_id]

    async def event_generator():
        q = job.subscribe()
        try:
            # Send initial status
            initial_payload = {
                "status": job.status,
                "percent": job.progress,
                "message": job.message,
            }
            if job.status == "done":
                initial_payload["download_url"] = f"/api/download/{job.build_id}"
                if job.result:
                    initial_payload["entry_count"] = job.result.entry_count
                    initial_payload["synonym_count"] = job.result.synonym_count
                    initial_payload["coverage_report"] = job.result.coverage_report
            elif job.status == "error":
                initial_payload["error"] = job.error or "Byggefejl"

            yield f"data: {json.dumps(initial_payload)}\n\n"

            # If job already completed, finish stream immediately
            if job.status in ("done", "error", "cancelled"):
                return

            while True:
                try:
                    # Wait for next event with a 15-second heartbeat ping to keep Cloudflare happy
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {msg}\n\n"
                    parsed = json.loads(msg)
                    if parsed.get("status") in ("done", "error", "cancelled"):
                        break
                except asyncio.TimeoutError:
                    # Cloudflare tunnel keepalive comment
                    yield ": keepalive-ping\n\n"
        finally:
            job.unsubscribe(q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/build/cancel/{build_id}")
async def cancel_build(build_id: str):
    """Cancel an active build job."""
    if build_id not in ACTIVE_BUILDS:
        raise HTTPException(status_code=404, detail="Byggejob ikke fundet")

    job = ACTIVE_BUILDS[build_id]
    if job.status in ("done", "error", "cancelled"):
        return {"status": job.status, "message": "Job er allerede afsluttet"}

    job.cancelled = True
    job.status = "cancelled"
    job.message = "Afbrudt af brugeren"
    coordinator.trigger_skip_remaining(build_id)
    data = json.dumps({
        "status": "cancelled",
        "percent": job.progress,
        "message": "Byggeprocessen blev afbrudt af brugeren.",
    })
    job.publish(data)
    return {"status": "cancelled", "build_id": build_id}


@router.api_route("/api/download/{build_id}", methods=["GET", "HEAD"])
async def download_dict(build_id: str):
    out_root = OUTPUT_DIR.resolve()
    if build_id == "latest":
        candidates = sorted(
            list(OUTPUT_DIR.glob("build_*/ordpresse.zip")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            cand = candidates[0].resolve()
            if cand.is_relative_to(out_root):
                return FileResponse(
                    path=str(cand),
                    filename="ordpresse.zip",
                    media_type="application/zip",
                )
        raise HTTPException(status_code=404, detail="Ingen ordbogsbyg fundet")

    if not re.fullmatch(r"[0-9a-f]{8}", build_id):
        raise HTTPException(status_code=400, detail="Ugyldigt build-ID.")

    target_dir = (out_root / f"build_{build_id}").resolve()
    zip_path = (target_dir / "ordpresse.zip").resolve()
    if not zip_path.is_relative_to(out_root):
        raise HTTPException(status_code=400, detail="Ugyldigt build-ID.")
    if not zip_path.exists():
        # Check active builds
        if build_id in ACTIVE_BUILDS and ACTIVE_BUILDS[build_id].result:
            active_zip = ACTIVE_BUILDS[build_id].result.zip_path
            if active_zip is not None:
                resolved_active = Path(active_zip).resolve()
                if resolved_active.is_relative_to(out_root):
                    zip_path = resolved_active

    if not zip_path or not zip_path.exists() or not zip_path.is_relative_to(out_root):
        raise HTTPException(status_code=404, detail="Ordbogsarkiv ikke fundet")

    return FileResponse(
        path=str(zip_path),
        filename="ordpresse.zip",
        media_type="application/zip",
    )


@router.get("/api/build/lookup-misses")
def get_lookup_misses(limit: int = 50):
    """Return unresolved KOReader live lookup queries for prioritized inclusion in next build."""
    with _get_database() as db:
        return {"items": db.list_lookup_misses(limit=limit)}


@router.delete("/api/build/lookup-misses/{word}")
def delete_lookup_miss(word: str):
    """Dismiss a word from lookup_misses."""
    with _get_database() as db:
        deleted = db.clear_lookup_miss(word)
    return {"status": "ok", "deleted": deleted}


@router.get("/api/build/{build_id}/missing-words")
@router.get("/api/jobs/{build_id}/missing-words")
async def get_missing_words(build_id: str, limit: Optional[int] = None):
    """Get currently pending words for a specific build awaiting resolution, optionally capped by limit."""
    pending_items = coordinator.get_pending_items(build_id)
    total_count = len(pending_items)
    resolved_count = coordinator.get_resolved_count(build_id)
    if limit is not None and limit > 0:
        pending_items = pending_items[:limit]
    words = [it["word"] for it in pending_items]
    return {
        "build_id": build_id,
        "missing_count": len(words),
        "total_pending": total_count,
        "resolved_count": resolved_count,
        "words": words,
        "items": pending_items,
    }


def _get_database():
    app_module = sys.modules.get("ordpresse.web.app")
    if app_module and hasattr(app_module, "Database"):
        return app_module.Database()
    return Database()


@router.post("/api/cache/submit")
async def submit_cache(payload: CacheSubmitPayload):
    """Receive scraped HTML from peer bookmarklet, parse, store in cache, and wake waiting builds."""
    word = payload.word.strip()
    html = payload.html.strip()
    build_id = payload.build_id.strip() if payload.build_id else None

    if not word or len(word) > 80:
        raise HTTPException(status_code=400, detail="Ugyldigt 'word'")
    if not html or len(html) > 500_000:
        raise HTTPException(status_code=400, detail="Ugyldigt 'html'")

    with _get_database() as db:
        fb_word = payload.fallback_word.strip().lower() if payload.fallback_word else None
        is_ddo_meta = (
            'content="ddo"' in html
            or "ordnet.dk/ddo/ordbog" in html
            or "/css/ddo_scheme" in html
        )
        is_ods_meta = (
            'content="ods"' in html
            or "ordnet.dk/ods/ordbog" in html
            or "/css/ods_scheme" in html
        )
        is_ods = is_ods_meta or ("ods/ordbog" in html and not is_ddo_meta)
        is_ddo = (
            is_ddo_meta
            or "ddo/ordbog" in html
            or "modern-definition" in html
            or "class=\"definitionBox\"" in html
        ) and not is_ods
        parsed = None
        if is_ddo:
            try:
                from ordpresse.sources.ddo_scraper import parse_ddo_html
                parsed = parse_ddo_html(word, html)
                if parsed:
                    syns = list(parsed.get("synonyms", []))
                    if fb_word and fb_word not in syns:
                        syns.append(fb_word)
                    db.set_cached(
                        word=word.lower(),
                        source="ddo",
                        headword=parsed["headword"],
                        html_content=parsed["html_content"],
                        synonyms=syns,
                    )
                    if parsed.get("definitions"):
                        db.update_cor_definition(word, parsed["definitions"][0])
            except Exception as e:
                logger.debug(f"parse_ddo_html failed: {e}")

        if not parsed:
            parsed = parse_ods_html(word, html)
            if parsed:
                syns = list(parsed.get("synonyms", []))
                if fb_word and fb_word not in syns:
                    syns.append(fb_word)
                db.set_cached(
                    word=word.lower(),
                    source="ods",
                    headword=parsed["headword"],
                    html_content=parsed["html_content"],
                    synonyms=syns,
                )
            elif not is_ddo:
                try:
                    from ordpresse.sources.ddo_scraper import parse_ddo_html
                    parsed = parse_ddo_html(word, html)
                    if parsed:
                        syns = list(parsed.get("synonyms", []))
                        if fb_word and fb_word not in syns:
                            syns.append(fb_word)
                        db.set_cached(
                            word=word.lower(),
                            source="ddo",
                            headword=parsed["headword"],
                            html_content=parsed["html_content"],
                            synonyms=syns,
                        )
                        if parsed.get("definitions"):
                            db.update_cor_definition(word, parsed["definitions"][0])
                except Exception as e:
                    logger.debug(f"parse_ddo_html fallback failed: {e}")

        if parsed:
            coordinator.mark_word_resolved(word, build_id)
        elif payload.final:
            # Negative cache: word was checked across primary/fallback and has no article
            w_low = word.lower().strip()
            db.set_not_found(word=w_low)
            if "aa" in w_low:
                db.set_not_found(word=w_low.replace("aa", "å"))
            elif "å" in w_low:
                db.set_not_found(word=w_low.replace("å", "aa"))
            coordinator.mark_word_resolved(word, build_id)

    remaining = len(coordinator.get_pending_words(build_id)) if build_id else 0
    return {
        "status": "ok",
        "word": word,
        "found": bool(parsed),
        "remaining": remaining,
    }


@router.post("/api/build/{build_id}/skip-queue")
@router.post("/api/jobs/{build_id}/skip-queue")
async def skip_queue(build_id: str):
    """Signal active build to skip remaining queue and finish compiling StarDict immediately."""
    coordinator.trigger_skip_remaining(build_id)
    return {
        "status": "skipping",
        "build_id": build_id,
    }


@router.post("/api/build/{build_id}/start-server-scrape")
@router.post("/api/jobs/{build_id}/start-server-scrape")
async def start_server_scrape(build_id: str):
    """Explicitly switch build mode to server token-bucket scrape upon user request."""
    coordinator.set_build_mode(build_id, "server")
    return {"status": "server_scraping", "build_id": build_id}


@router.post("/api/build/{build_id}/set-mode")
@router.post("/api/jobs/{build_id}/set-mode")
async def set_build_mode_endpoint(build_id: str, request: Request):
    """Update build scraping mode dynamically (server, bookmarklet, skip)."""
    content_type = request.headers.get("content-type", "")
    mode = "bookmarklet"
    if "application/json" in content_type:
        data = await request.json()
        mode = data.get("mode", "bookmarklet")
    else:
        form = await request.form()
        mode = form.get("mode", "bookmarklet")
    if mode not in ("server", "bookmarklet", "skip"):
        raise HTTPException(status_code=400, detail="Ugyldig mode. Tilladte: server, bookmarklet, skip")
    coordinator.set_build_mode(build_id, mode)
    return {"status": "ok", "build_id": build_id, "mode": mode}
