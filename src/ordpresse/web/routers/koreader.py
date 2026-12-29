"""Router for KOReader Online Lookup and Anna Fetch / Store Orchestration."""

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any, Optional
import uuid
import zipfile

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ordpresse.db import Database
from ordpresse.net_security import SSRFError, safe_httpx_open_stream, safe_resolve_under
from ordpresse.services.epub_laundry import LaundryOptions
from ordpresse.services.opds_service import (
    canonical_filename,
    get_books_dir,
    normalize_author_name,
    normalize_book_title,
)
from ordpresse.web.auth import extract_request_api_key, get_client_ip, verify_api_key
from ordpresse.web.lookup_service import perform_koreader_lookup
from ordpresse.web.plugin_store import (
    build_annas_fetch_zip,
    fetch_and_flatten_external_plugin,
    get_catalog_json,
    get_patch_bytes,
    get_plugin_by_id,
    get_plugin_zip,
)
from ordpresse.web.state import book_job_queue, goodreads_service, hardcover_sync_service, laundry_service, metadata_enricher, mirror_prober

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_KOREADER_UPLOAD_BYTES = 100 * 1024 * 1024


def _get_plugin_by_id(plugin_id: str):
    app_module = sys.modules.get("ordpresse.web.app")
    if app_module and hasattr(app_module, "get_plugin_by_id"):
        return app_module.get_plugin_by_id(plugin_id)
    return get_plugin_by_id(plugin_id)


@router.get("/api/v1/koreader/lookup")
async def koreader_lookup_endpoint(request: Request, q: str = "", action: Optional[str] = None):
    """
    Public KOReader Online Lookup Endpoint.
    Accessible externally through Cloudflare Tunnel or locally via LAN.
    Strictly authenticated via X-API-Key header.
    Supports in-app plugin updates via action=check_update and action=download_update.
    """
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

    if action == "check_update":
        from ordpresse.web.plugin_builder import PLUGIN_RELEASE_NOTES, PLUGIN_VERSION
        return {
            "latest_version": PLUGIN_VERSION,
            "release_notes": PLUGIN_RELEASE_NOTES,
        }
    elif action == "download_update":
        import hashlib
        from ordpresse.web.plugin_builder import BRIDGE_LUA, MAIN_LUA, META_LUA, PLUGIN_VERSION
        return {
            "version": PLUGIN_VERSION,
            "main_lua": MAIN_LUA,
            "meta_lua": META_LUA,
            "bridge_lua": BRIDGE_LUA,
            "sha256": hashlib.sha256(MAIN_LUA.encode("utf-8")).hexdigest(),
        }
    elif action == "annas_mirrors":
        refresh = request.query_params.get("refresh", "false").lower() in ("true", "1", "yes")
        payload = await mirror_prober.get_mirrors(force_refresh=refresh)
        return JSONResponse(content=payload)
    elif action == "annas_search":
        q = request.query_params.get("q") or request.query_params.get("query") or ""
        cat = request.query_params.get("category") or request.query_params.get("topics") or "all_books"
        langs = request.query_params.getlist("lang") or request.query_params.getlist("language")
        if not langs:
            single_lang = request.query_params.get("lang") or request.query_params.get("language")
            if single_lang:
                langs = [single_lang]
        sources = [
            s.strip().lower()
            for s in request.query_params.getlist("source")
            if s and s.strip().lower() != "all"
        ]
        raw_exts = request.query_params.getlist("ext") or request.query_params.getlist("format")
        exts = [
            p.strip().lstrip(".").lower()
            for raw in raw_exts
            for p in raw.split(",")
            if p.strip() and p.strip().lower() != "all"
        ]
        payload = await mirror_prober.search_books(
            q,
            category=cat,
            languages=langs,
            sources=sources or None,
            formats=exts or None,
        )
        return JSONResponse(content=payload)
    elif action == "annas_enrich":
        md5 = request.query_params.get("md5", "").strip()
        title = request.query_params.get("title", "").strip()
        author = request.query_params.get("author", "").strip()
        isbn = request.query_params.get("isbn", "").strip()
        year = request.query_params.get("year", "").strip()
        lang = (request.query_params.get("lang") or request.query_params.get("language") or "").strip()
        publisher = request.query_params.get("publisher", "").strip()
        pages = request.query_params.get("pages", "").strip()
        series = request.query_params.get("series", "").strip()
        refresh = request.query_params.get("refresh", "false").lower() in ("true", "1", "yes")
        with Database() as enrich_db:
            payload = await metadata_enricher.enrich_book(
                md5=md5,
                title=title,
                author=author,
                isbn=isbn,
                year=year,
                language=lang,
                publisher=publisher,
                pages=pages,
                series=series,
                force_refresh=refresh,
                db=enrich_db,
            )
        return JSONResponse(content=payload)
    elif action == "annas_cover":
        md5 = request.query_params.get("md5", "").strip()
        isbn = request.query_params.get("isbn", "").strip()
        cover_url = request.query_params.get("url", "").strip()
        title = request.query_params.get("title", "").strip()
        author = request.query_params.get("author", "").strip()
        with Database() as cover_db:
            jpeg = await metadata_enricher.fetch_cover_jpeg(
                md5=md5,
                isbn=isbn,
                cover_url=cover_url,
                title=title,
                author=author,
                db=cover_db,
            )
        if not jpeg:
            raise HTTPException(status_code=404, detail="Ingen forside fundet.")
        return Response(
            content=jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=604800"},
        )
    elif action == "annas_download_ticket":
        md5 = request.query_params.get("md5", "").strip()
        payload = await mirror_prober.resolve_download_ticket(md5)
        return JSONResponse(content=payload)
    elif action == "annas_queue_download":
        md5 = request.query_params.get("md5", "").strip().lower()
        if not re.match(r"^[0-9a-fA-F]{32}$", md5):
            raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")
        raw_title = request.query_params.get("title", "").strip()
        raw_author = request.query_params.get("author", "").strip()
        raw_fmt = request.query_params.get("format", "epub").strip().lower() or "epub"
        conv = request.query_params.get("convert_to", "").strip().lstrip(".").lower()
        if conv and conv not in ("pdf", "cbz"):
            raise HTTPException(status_code=400, detail="Konvertering skal være 'pdf' eller 'cbz'.")

        books_dir = get_books_dir()
        if conv:
            target_src = f"fxl_convert:{md5}"
            with Database() as q_db:
                all_books_q = q_db.list_downloaded_books()
                existing = q_db.get_downloaded_book(md5)
            for b in all_books_q:
                if (
                    str(b.get("download_source") or "").strip().lower() == target_src
                    and str(b.get("format") or "").strip().lower() == conv
                    and (books_dir / Path(str(b["filename"]).replace("\\", "/")).name).is_file()
                ):
                    return JSONResponse(
                        content={
                            "status": "already_exists",
                            "message": f"Bogen ({conv.upper()}) findes allerede i dit OPDS-arkiv.",
                            "book": b,
                        }
                    )
            if (
                existing
                and str(existing.get("format") or "epub").strip().lower() == "epub"
                and (books_dir / Path(str(existing["filename"]).replace("\\", "/")).name).is_file()
            ):
                job = book_job_queue.enqueue_convert(
                    md5=md5,
                    output_format=conv,
                    refetch_source=False,
                    title=str(existing.get("title") or raw_title or ""),
                    author=str(existing.get("author") or raw_author or ""),
                )
                return JSONResponse(
                    content={
                        "status": "queued",
                        "message": f"Konverteres til {conv.upper()} fra dit arkiv. Åbn OPDS om lidt.",
                        "job": job.to_dict(),
                    }
                )
            try:
                job = book_job_queue.enqueue_download(
                    md5=md5,
                    title=raw_title,
                    author=raw_author,
                    target_format=raw_fmt,
                    convert_to=conv,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse(
                content={
                    "status": "queued",
                    "message": f"Sat i download + {conv.upper()}-kø på serveren. Åbn OPDS-kataloget om lidt.",
                    "job": job.to_dict(),
                }
            )

        with Database() as q_db:
            existing = q_db.get_downloaded_book(md5)
        if existing and (books_dir / Path(str(existing["filename"]).replace("\\", "/")).name).is_file():
            return JSONResponse(
                content={
                    "status": "already_exists",
                    "message": "Bogen findes allerede i dit OPDS-arkiv.",
                    "book": existing,
                }
            )
        job = book_job_queue.enqueue_download(
            md5=md5,
            title=raw_title,
            author=raw_author,
            target_format=raw_fmt,
        )
        return JSONResponse(
            content={
                "status": "queued",
                "message": "Sat i download-kø på serveren. Åbn OPDS-kataloget om lidt.",
                "job": job.to_dict(),
            }
        )
    elif action == "annas_queue_status":
        return JSONResponse(
            content={
                "status": "ok",
                "active_count": book_job_queue.active_count(),
                "jobs": book_job_queue.list_jobs(limit=15),
            }
        )
    elif action == "annas_download":
        md5 = request.query_params.get("md5", "").strip().lower()
        if not re.match(r"^[0-9a-fA-F]{32}$", md5):
            raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

        raw_title = request.query_params.get("title", "").strip()
        raw_author = request.query_params.get("author", "").strip()
        raw_fn = request.query_params.get("filename", "").strip()

        books_dir = get_books_dir()

        # 1. Check if already cached in database and on disk
        with Database() as dl_db:
            existing = dl_db.get_downloaded_book(md5)
        if existing:
            target_path = safe_resolve_under(books_dir, str(existing.get("filename") or ""))
            if target_path is not None and target_path.is_file():
                return FileResponse(
                    target_path,
                    media_type="application/epub+zip",
                    filename=target_path.name,
                    headers={
                        "X-MD5": md5,
                        "Accept-Ranges": "bytes",
                        "Content-Disposition": f'attachment; filename="{target_path.name}"',
                    },
                )

        # 2. Determine standardized filename while preserving known book formats
        known_exts = {".epub", ".pdf", ".mobi", ".azw3", ".cbz", ".cbr", ".fb2", ".djvu", ".txt"}
        raw_suffix = Path(raw_fn).suffix.lower() if raw_fn else ""
        ext = raw_suffix.lstrip(".") if raw_suffix in known_exts else "epub"
        if raw_fn and raw_suffix in known_exts:
            fn = canonical_filename(Path(raw_fn).stem, "", ext)
        else:
            fn = canonical_filename(raw_title or "Book", raw_author, ext)

        media_type_for_ext = "application/epub+zip" if ext == "epub" else "application/octet-stream"
        target_path = safe_resolve_under(books_dir, fn)
        if target_path is None:
            raise HTTPException(status_code=400, detail="Ugyldigt filnavn.")
        if target_path.is_file():
            hit_title = normalize_book_title(raw_title or Path(fn).stem)
            hit_author = normalize_author_name(raw_author)
            if ext == "epub":
                from ordpresse.web.routers.books import extract_epub_metadata

                opf_t, opf_a = extract_epub_metadata(target_path.read_bytes(), fallback_filename=fn)
                if opf_t != "Ukendt titel":
                    hit_title = opf_t
                if opf_a != "Ukendt forfatter":
                    hit_author = opf_a
            with Database() as dl_db:
                dl_db.save_downloaded_book(
                    md5=md5,
                    title=hit_title,
                    author=hit_author,
                    filename=fn,
                    size_bytes=target_path.stat().st_size,
                    format=ext,
                )
            return FileResponse(
                target_path,
                media_type=media_type_for_ext,
                filename=fn,
                headers={
                    "X-MD5": md5,
                    "Accept-Ranges": "bytes",
                    "Content-Disposition": f'attachment; filename="{fn}"',
                },
            )

        # 3. Resolve ticket and stream from mirror while caching to disk
        ticket_res = await mirror_prober.resolve_download_ticket(md5)
        if ticket_res.get("status") != "ok" or not ticket_res.get("download_url"):
            raise HTTPException(status_code=404, detail="Kunne ikke finde aktivt download-link.")

        from ordpresse.services.mirror_prober import BROWSER_UA
        import httpx

        client = httpx.AsyncClient(
            verify=True,
            headers={"User-Agent": BROWSER_UA},
            follow_redirects=False,
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0),
        )
        try:
            stream_cm, resp = await safe_httpx_open_stream(client, ticket_res["download_url"])
        except SSRFError as exc:
            await client.aclose()
            raise HTTPException(status_code=502, detail="Spejlets download-URL blev afvist af sikkerhedspolitik.") from exc
        except Exception as exc:
            await client.aclose()
            raise HTTPException(status_code=502, detail="Kunne ikke oprette forbindelse til spejl.") from exc

        if resp.status_code != 200:
            try:
                await stream_cm.__aexit__(None, None, None)
            finally:
                await client.aclose()
            raise HTTPException(status_code=502, detail="Fejl ved hentning fra spejl.")

        resp_headers = getattr(resp, "headers", None) or {}
        raw_cl = str(resp_headers.get("content-length") or "").strip()
        expected_cl: Optional[int] = int(raw_cl) if raw_cl.isdigit() and int(raw_cl) > 0 else None
        if expected_cl is not None and expected_cl > MAX_KOREADER_UPLOAD_BYTES:
            try:
                await stream_cm.__aexit__(None, None, None)
            finally:
                await client.aclose()
            raise HTTPException(status_code=413, detail="Downloadet bog overstiger den maksimale størrelse (100 MB).")

        temp_part = books_dir / f"{md5}.{uuid.uuid4().hex[:8]}.part"

        async def stream_and_cache_generator():
            p_file = None
            committed = False
            stream_exc = (None, None, None)
            try:
                try:
                    p_file = open(temp_part, "wb")
                except Exception as e:
                    logger.warning(f"Kunne ikke åbne temp-fil til bogarkiv: {e}")

                total_bytes = 0
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_KOREADER_UPLOAD_BYTES:
                        raise ValueError("Downloadet bog overstiger den maksimale størrelse (100 MB).")
                    if p_file:
                        p_file.write(chunk)
                    yield chunk

                if p_file:
                    p_file.close()
                    p_file = None
                    stream_complete = expected_cl is None or total_bytes >= expected_cl
                    if total_bytes > 1000 and stream_complete:
                        is_archive_fmt = ext in ("epub", "cbz")
                        archive_ok = (not is_archive_fmt) or zipfile.is_zipfile(temp_part)
                        if not archive_ok:
                            logger.warning(f"Afbrudt/ugyldig ZIP for {fn} ({total_bytes} bytes), arkiveres ikke.")
                        else:
                            final_title = normalize_book_title(raw_title or Path(fn).stem)
                            final_author = normalize_author_name(raw_author)
                            final_fn = fn
                            if ext == "epub":
                                from ordpresse.web.routers.books import extract_epub_metadata

                                final_epub_bytes = temp_part.read_bytes()
                                epub_raw = final_epub_bytes
                                try:
                                    wash_res = await laundry_service.process_epub(
                                        epub_raw, LaundryOptions(heal_ocr_paragraphs=False)
                                    )
                                    final_epub_bytes = wash_res.epub_bytes
                                    temp_part.write_bytes(final_epub_bytes)
                                    total_bytes = len(final_epub_bytes)
                                except Exception as e:
                                    logger.warning(f"Standard bogvask i download fejlede: {e}")
                                opf_title, opf_author = extract_epub_metadata(final_epub_bytes, fallback_filename=fn)
                                if opf_title != "Ukendt titel":
                                    final_title = opf_title
                                if opf_author != "Ukendt forfatter":
                                    final_author = opf_author
                                author_for_fn = (
                                    ""
                                    if final_author in ("Ukendt", "Ukendt forfatter")
                                    else final_author
                                )
                                final_fn = canonical_filename(final_title, author_for_fn, ext)
                                if (books_dir / final_fn).exists():
                                    with Database() as conflict_db:
                                        existing_conflict = any(
                                            str(b.get("filename") or "") == final_fn
                                            and str(b.get("md5") or "").lower() != md5
                                            for b in conflict_db.list_downloaded_books()
                                        )
                                    if existing_conflict:
                                        final_fn = f"{Path(final_fn).stem}_{md5[:8]}.{ext}"
                            final_target = safe_resolve_under(books_dir, final_fn)
                            if final_target is not None and ((not is_archive_fmt) or zipfile.is_zipfile(temp_part)):
                                os.replace(temp_part, final_target)
                                committed = True
                                with Database() as save_db:
                                    save_db.save_downloaded_book(
                                        md5=md5,
                                        title=final_title,
                                        author=final_author,
                                        filename=final_fn,
                                        size_bytes=total_bytes,
                                        format=ext,
                                    )
                    elif not stream_complete:
                        logger.warning(
                            f"Afbrudt bogstream for {fn}: modtog {total_bytes} af {expected_cl} bytes."
                        )
            except BaseException as exc:
                stream_exc = (type(exc), exc, exc.__traceback__)
                raise
            finally:
                try:
                    await stream_cm.__aexit__(*stream_exc)
                except Exception:
                    pass
                try:
                    await client.aclose()
                except Exception:
                    pass
                if p_file is not None:
                    try:
                        p_file.close()
                    except Exception:
                        pass
                if not committed:
                    temp_part.unlink(missing_ok=True)

        out_headers = {
            "Content-Disposition": f'attachment; filename="{fn}"',
            "X-MD5": md5,
        }
        if expected_cl is not None:
            out_headers["Content-Length"] = str(expected_cl)

        return StreamingResponse(
            stream_and_cache_generator(),
            media_type="application/octet-stream",
            headers=out_headers,
        )
    elif action == "store_catalog":
        return JSONResponse(content=get_catalog_json())
    elif action == "store_download":
        plugin_id = request.query_params.get("id", "").strip()
        plugin = _get_plugin_by_id(plugin_id)
        if not plugin:
            raise HTTPException(status_code=404, detail=f"Plugin '{plugin_id}' ikke fundet i kataloget.")

        # 0. KOReader User Patch (.lua enkeltfil)
        if plugin.target_type == "patch":
            patch_bytes = get_patch_bytes(plugin_id)
            if not patch_bytes:
                raise HTTPException(status_code=404, detail=f"Patch-filen for '{plugin_id}' blev ikke fundet.")
            return Response(
                content=patch_bytes,
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{plugin.koplugin_name}"',
                    "X-Plugin-Id": plugin.id,
                    "X-Plugin-Version": plugin.version,
                    "X-Koplugin-Name": plugin.koplugin_name,
                    "X-Package-Type": "patch",
                },
            )

        # 1. Tjek om pakken distribueres lokalt fra vendor/ (fx annas-fetch, hyph-da, font-chareink, ordpresse-*)
        local_zip = get_plugin_zip(plugin_id)
        if local_zip:
            return Response(
                content=local_zip,
                media_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{plugin.koplugin_name}.zip"',
                    "X-Plugin-Id": plugin.id,
                    "X-Plugin-Version": plugin.version,
                    "X-Koplugin-Name": plugin.koplugin_name,
                    "X-Package-Type": plugin.target_type,
                },
            )

        if not plugin.zipball_url:
            raise HTTPException(status_code=404, detail=f"Pakken '{plugin_id}' mangler download-kilde.")

        # 2. Hent, flad ud (main.lua i roden af <koplugin_name>/) og cache ekstern GitHub-release (fx project-title)
        try:
            flattened_zip = await fetch_and_flatten_external_plugin(plugin)
        except Exception as e:
            logger.error(f"Plugin store: Fejl ved download/udfladning af {plugin_id} fra GitHub: {e}")
            raise HTTPException(status_code=502, detail=f"Kunne ikke hente plugin fra GitHub: {e}")

        return Response(
            content=flattened_zip,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{plugin.koplugin_name}.zip"',
                "X-Plugin-Id": plugin.id,
                "X-Plugin-Version": plugin.version,
                "X-Koplugin-Name": plugin.koplugin_name,
                "X-Package-Type": plugin.target_type,
            },
        )

    with Database() as lookup_db:
        return await perform_koreader_lookup(q, lookup_db)


def _compute_partial_md5_file(path: Path) -> str:
    """Compute KOReader partial MD5 using seeks (at most 3 KiB read)."""
    sz = path.stat().st_size
    with path.open("rb") as fp:
        if sz <= 3072:
            return hashlib.md5(fp.read()).hexdigest().lower()
        head = fp.read(1024)
        fp.seek(sz // 2)
        mid = fp.read(1024)
        fp.seek(sz - 1024)
        tail = fp.read(1024)
        return hashlib.md5(head + mid + tail).hexdigest().lower()


def _compute_full_md5_file(path: Path) -> str:
    """Compute full MD5 of a file via 64 KiB chunked streaming."""
    h = hashlib.md5()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def find_existing_book_in_archive(
    books_dir: Path,
    db: Database,
    x_book_md5: Optional[str] = None,
    x_book_filename: Optional[str] = None,
) -> Optional[bytes]:
    """Finder en eksisterende bog i data/books/ ud fra MD5, partial MD5 eller filnavn."""
    if not books_dir.is_dir():
        return None
    resolved_books_dir = books_dir.resolve()

    # 1. Match via database opslag
    if x_book_md5:
        clean_md5 = x_book_md5.strip().lower()
        rec = db.get_downloaded_book(clean_md5)
        if rec and rec.get("filename"):
            target = (resolved_books_dir / Path(str(rec["filename"]).replace("\\", "/")).name).resolve()
            if target.is_relative_to(resolved_books_dir) and target.is_file():
                try:
                    return target.read_bytes()
                except Exception:
                    pass

    # 2. Match direkte på filnavn
    if x_book_filename:
        clean_fn = Path(x_book_filename.replace("\\", "/")).name
        target = (resolved_books_dir / clean_fn).resolve()
        if target.is_relative_to(resolved_books_dir) and target.is_file():
            try:
                return target.read_bytes()
            except Exception:
                pass

    # 3. Match mod filer på disken via seek-baseret KOReader partial MD5 (pass 1) eller fuld MD5 (pass 2)
    if x_book_md5:
        clean_md5 = x_book_md5.strip().lower()
        epub_files = [
            p for p in resolved_books_dir.glob("*.epub")
            if p.is_file() and p.resolve().is_relative_to(resolved_books_dir)
        ]
        for p in epub_files:
            try:
                if _compute_partial_md5_file(p) == clean_md5:
                    return p.read_bytes()
            except Exception:
                continue
        for p in epub_files:
            try:
                if _compute_full_md5_file(p) == clean_md5:
                    return p.read_bytes()
            except Exception:
                continue

    return None


@router.post("/api/v1/koreader/laundry")
async def run_epub_laundry_endpoint(
    request: Request,
    x_api_key: Optional[str] = Header(default=None),
    x_book_md5: Optional[str] = Header(default=None),
    x_book_filename: Optional[str] = Header(default=None),
    x_laundry_heal_ocr: str = Header(default="true"),
    x_laundry_quote_style: str = Header(default="guillemets"),
):
    """
    Kører Ordpresse Bogvaskeri & Restaurerings-pipeline (v2.0) for KOReader.
    Understøtter zero-upload fast-path via X-Book-MD5 / X-Book-Filename og chunked streaming.
    """
    api_key = x_api_key or extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

        raw_bytes: Optional[bytes] = None
        books_dir = get_books_dir()

        # 1. Tjek om bogen allerede ligger i serverens data/books/ (0 bytes upload!)
        if x_book_md5 or x_book_filename:
            raw_bytes = await asyncio.to_thread(
                find_existing_book_in_archive, books_dir, db, x_book_md5, x_book_filename
            )

    # 2. Ellers modtag den streamede EPUB-body fra KOReader med størrelsesgrænse
    if raw_bytes is None:
        cl_hdr = request.headers.get("content-length", "")
        if cl_hdr.isdigit() and int(cl_hdr) > MAX_KOREADER_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail="EPUB-filen overstiger den maksimale størrelse (100 MB).",
            )
        body_chunks: list[bytes] = []
        body_total = 0
        async for chunk in request.stream():
            body_total += len(chunk)
            if body_total > MAX_KOREADER_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="EPUB-filen overstiger den maksimale størrelse (100 MB).",
                )
            body_chunks.append(chunk)
        raw_bytes = b"".join(body_chunks)
        if len(raw_bytes) < 100 or not raw_bytes.startswith(b"PK\x03\x04"):
            raise HTTPException(
                status_code=404 if (x_book_md5 or x_book_filename) else 400,
                detail="Bogen findes ikke på serveren, eller uploadet fil er ikke en gyldig EPUB.",
            )

    opts = LaundryOptions(
        heal_ocr_paragraphs=(str(x_laundry_heal_ocr).lower() in ("true", "1", "yes")),
        rebuild_missing_toc=(str(x_laundry_heal_ocr).lower() in ("true", "1", "yes")),
        danish_quote_style="baseline" if str(x_laundry_quote_style).lower() == "baseline" else "guillemets",
    )

    try:
        result = await laundry_service.process_epub(raw_bytes, opts)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Gem/opdater den vaskede master-kopi i data/books/ så KOReader og CrossPoint (OPDS)
    # altid deler den nøjagtig samme binære fil til læsesynkronisering (CrossPoint Sync)
    if x_book_filename or x_book_md5:
        target_fn: Optional[str] = None
        if x_book_filename:
            raw_stem = Path(x_book_filename.replace("\\", "/")).stem
            target_fn = canonical_filename(raw_stem, "", ext="epub")
        if not target_fn and x_book_md5:
            with Database() as db:
                rec = db.get_downloaded_book(x_book_md5.strip().lower())
            if rec and rec.get("filename"):
                cand_name = Path(str(rec.get("filename")).replace("\\", "/")).name
                if cand_name and cand_name not in (".", ".."):
                    target_fn = cand_name
        if target_fn:
            target_file = (books_dir / target_fn).resolve()
            if not target_file.is_relative_to(books_dir.resolve()):
                raise HTTPException(status_code=400, detail="Ugyldigt filnavn.")
            tmp_path = books_dir / f".{target_fn}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                tmp_path.write_bytes(result.epub_bytes)
                os.replace(tmp_path, target_file)
                with Database() as db:
                    db.save_downloaded_book(
                        md5=result.book_md5,
                        title=target_file.stem.replace("_", " "),
                        author="Ukendt",
                        filename=target_fn,
                        size_bytes=len(result.epub_bytes),
                    )
                    if x_book_md5 and x_book_md5.strip().lower() != result.book_md5:
                        db.save_downloaded_book(
                            md5=x_book_md5.strip().lower(),
                            title=target_file.stem.replace("_", " "),
                            author="Ukendt",
                            filename=target_fn,
                            size_bytes=len(result.epub_bytes),
                        )
            except Exception as e:
                tmp_path.unlink(missing_ok=True)
                logger.warning(f"Kunne ikke synkronisere vasket bog til server-arkiv: {e}")

    return Response(
        content=result.epub_bytes,
        media_type="application/epub+zip",
        headers={
            "X-Ordpresse-Lang": result.detected_language,
            "X-Ordpresse-MD5": result.book_md5,
            "X-Ordpresse-Size-Before-KB": str(result.original_size_kb),
            "X-Ordpresse-Size-After-KB": str(result.polished_size_kb),
            "X-Ordpresse-Paragraphs-Healed": str(result.paragraphs_healed),
            "X-Ordpresse-TOC-Rebuilt": str(result.toc_entries_rebuilt),
            "X-Ordpresse-Prewarmed-Words": str(result.prewarmed_words_count),
            "X-Ordpresse-Time-Ms": str(result.processing_ms),
        },
    )


# -------------------------------------------------------------------
# v1.6.0: Læseposition-Synk (ordpresse-kosync), Udklip & Artikler
# -------------------------------------------------------------------


class ProgressPushPayload(BaseModel):
    partial_md5: str = ""
    title: str = ""
    author: str = ""
    isbn: str = ""
    percentage: float = 0.0
    xpointer: str = ""
    chapter_index: Optional[int] = None
    paragraph_index: Optional[int] = None
    session_seconds: int = 0
    is_close: bool = False
    finished: bool = False
    rating: Optional[int] = Field(default=None, ge=1, le=5)


class GoodreadsKoreaderResolvePayload(BaseModel):
    partial_md5: str = ""
    title: str = ""
    author: str = ""
    goodreads_book_id: str = Field(..., min_length=1)


class GoodreadsKoreaderFinishPayload(BaseModel):
    partial_md5: str = ""
    title: str = ""
    author: str = ""
    isbn: str = ""
    percentage: float = 100.0
    rating: Optional[int] = Field(default=None, ge=1, le=5)


class GoodreadsKoreaderSyncPayload(BaseModel):
    partial_md5: str = ""
    title: str = ""
    author: str = ""
    isbn: str = ""
    percentage: float = 0.0
    force: bool = True


class UdklipSyncPayload(BaseModel):
    book_title: Optional[str] = None
    book_author: Optional[str] = None
    annotations: list[dict[str, Any]] = Field(default_factory=list)
    vocab_words: list[dict[str, Any]] = Field(default_factory=list)


@router.put("/api/v1/koreader/sync/progress")
async def push_reading_progress_endpoint(payload: ProgressPushPayload, request: Request):
    """Modtager aktuel læseposition ved sideskift/dvale fra KOReader eller CrossPoint og trigger Goodreads-synk."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        device = verify_api_key(api_key, db, client_ip=get_client_ip(request))

        if not payload.partial_md5.strip() and not payload.title.strip():
            raise HTTPException(status_code=400, detail="Mangler partial_md5 eller bogtitel.")

        rec = db.upsert_reading_progress(
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
            percentage=payload.percentage,
            xpointer=payload.xpointer,
            chapter_index=payload.chapter_index,
            paragraph_index=payload.paragraph_index,
            device_name=device.get("device_name", "KOReader"),
        )

    gr_result: dict[str, Any] = {"status": "disabled"}
    try:
        gr_result = await goodreads_service.sync_reading_event(
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
            isbn=payload.isbn,
            percentage=payload.percentage,
            session_seconds=payload.session_seconds,
            is_close=payload.is_close,
            finished=payload.finished,
            rating=payload.rating,
        )
    except Exception as exc:
        logger.warning(f"Goodreads hook fejl under progress sync: {exc}")
        gr_result = {"status": "error", "detail": str(exc)}

    hc_result: dict[str, Any] = {"status": "disabled"}
    try:
        hc_result = await hardcover_sync_service.sync_reading_event(
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
            isbn=payload.isbn,
            percentage=payload.percentage,
            session_seconds=payload.session_seconds,
            is_close=payload.is_close,
            finished=payload.finished,
            rating=payload.rating,
        )
    except Exception as exc:
        logger.warning(f"Hardcover hook fejl under progress sync: {exc}")
        hc_result = {"status": "error", "detail": str(exc)}

    return {"status": "ok", "timestamp": rec["updated_at"], "progress": rec, "goodreads": gr_result, "hardcover": hc_result}


@router.get("/api/v1/koreader/sync/progress")
async def pull_reading_progress_endpoint(
    request: Request,
    md5: str = "",
    title: str = "",
    author: str = "",
):
    """Henter seneste læseposition på tværs af brugerens enheder (MD5 eller titel+forfatter)."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))
        row = db.find_reading_progress(partial_md5=md5, title=title, author=author)
    if not row:
        return {"found": False}
    return {
        "found": True,
        "percentage": row["percentage"],
        "xpointer": row["xpointer"],
        "chapter_index": row["chapter_index"],
        "paragraph_index": row["paragraph_index"],
        "device_name": row["device_name"],
        "updated_at": row["updated_at"],
    }


@router.post("/api/v1/koreader/udklip/sync")
async def sync_udklip_endpoint(payload: UdklipSyncPayload, request: Request):
    """Modtager markeringer, noter og Vocabulary Builder-ord fra ordpresse-udklip.koplugin."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        device = verify_api_key(api_key, db, client_ip=get_client_ip(request))

        stats = db.sync_reader_udklip(
            device_name=device.get("device_name", "KOReader"),
            book_title=payload.book_title,
            book_author=payload.book_author,
            annotations=payload.annotations,
            vocab_words=payload.vocab_words,
        )
    return {
        "status": "ok",
        "device_name": device.get("device_name", "KOReader"),
        **stats,
    }


@router.get("/api/v1/koreader/articles")
async def list_koreader_articles_endpoint(request: Request, unread_only: bool = True):
    """Returnerer listen over gemte Web-til-EPUB artikler til ordpresse-avisen.koplugin."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))
        articles = db.list_articles(unread_only=unread_only)
    return {"status": "ok", "articles": articles}


@router.post("/api/v1/koreader/articles/{md5}/read")
async def mark_koreader_article_read_endpoint(md5: str, request: Request):
    """Markerer en gemt artikel som læst fra KOReader."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))
        updated = db.mark_article_read(md5, is_read=True)
    if not updated:
        raise HTTPException(status_code=404, detail="Artiklen blev ikke fundet.")
    return {"status": "ok", "md5": md5.strip().lower(), "is_read": True}


# -------------------------------------------------------------------
# Goodreads Sync Endpoints for KOReader (API-key authenticated)
# -------------------------------------------------------------------


@router.get("/api/v1/koreader/goodreads/status")
async def koreader_goodreads_status_endpoint(
    request: Request,
    md5: str = "",
    title: str = "",
    author: str = "",
    isbn: str = "",
    resolve: bool = True,
):
    """Returnerer Goodreads-matchstatus og evt. kandidater til valg af udgave på KOReader."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

        cfg = db.get_goodreads_config()
        if not cfg.get("enabled"):
            return {"status": "disabled", "candidates": []}

        existing = db.get_goodreads_mapping(partial_md5=md5, title=title, author=author)
    if existing and existing.get("status") == "matched":
        return {"status": "matched", "mapping": existing, "candidates": existing.get("candidates", [])}
    if existing and existing.get("status") == "needs_review" and existing.get("candidates"):
        return {"status": "needs_review", "mapping": existing, "candidates": existing.get("candidates", [])}

    if not cfg.get("cookie_header"):
        return {"status": "needs_auth", "detail": "Goodreads-cookie mangler i Web UI.", "candidates": []}

    if not resolve and existing:
        return {"status": existing.get("status", "needs_review"), "mapping": existing, "candidates": existing.get("candidates", [])}

    try:
        return await goodreads_service.resolve_book_candidates(
            partial_md5=md5,
            title=title,
            author=author,
            isbn=isbn,
        )
    except Exception as exc:
        return {"status": "needs_auth" if "udløbet" in str(exc).lower() else "error", "detail": str(exc), "candidates": []}


@router.post("/api/v1/koreader/goodreads/resolve")
async def koreader_goodreads_resolve_endpoint(payload: GoodreadsKoreaderResolvePayload, request: Request):
    """Binder en bog til brugerens valgte Goodreads-udgave direkte fra KOReader."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

    try:
        res = await goodreads_service.bind_manual_edition(
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
            goodreads_book_id=payload.goodreads_book_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return res


@router.post("/api/v1/koreader/goodreads/sync")
async def koreader_goodreads_sync_endpoint(payload: GoodreadsKoreaderSyncPayload, request: Request):
    """Tvinger øjeblikkelig Goodreads-synkronisering for den åbne bog fra KOReader."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

    res = await goodreads_service.sync_reading_event(
        partial_md5=payload.partial_md5,
        title=payload.title,
        author=payload.author,
        isbn=payload.isbn,
        percentage=payload.percentage,
        force=payload.force,
    )
    try:
        res["hardcover"] = await hardcover_sync_service.sync_reading_event(
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
            isbn=payload.isbn,
            percentage=payload.percentage,
            force=payload.force,
        )
    except Exception as exc:
        res["hardcover"] = {"status": "error", "detail": str(exc)[:200]}
    return res


@router.post("/api/v1/koreader/goodreads/finish")
async def koreader_goodreads_finish_endpoint(payload: GoodreadsKoreaderFinishPayload, request: Request):
    """Markerer en bog som færdig på Goodreads og Hardcover med dags dato og valgfri 1-5 stjerner."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

    res = await goodreads_service.sync_reading_event(
        partial_md5=payload.partial_md5,
        title=payload.title,
        author=payload.author,
        isbn=payload.isbn,
        percentage=payload.percentage,
        is_close=True,
        finished=True,
        rating=payload.rating,
        force=True,
    )
    try:
        res["hardcover"] = await hardcover_sync_service.sync_reading_event(
            partial_md5=payload.partial_md5,
            title=payload.title,
            author=payload.author,
            isbn=payload.isbn,
            percentage=payload.percentage,
            is_close=True,
            finished=True,
            rating=payload.rating,
            force=True,
        )
    except Exception as exc:
        res["hardcover"] = {"status": "error", "detail": str(exc)[:200]}
    return res


def _find_latest_dictionary_zip() -> Optional[Path]:
    from ordpresse.config import OUTPUT_DIR

    candidates = sorted(
        list(OUTPUT_DIR.glob("build_*/ordpresse.zip")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


@router.get("/api/v1/koreader/dictionary/info")
def koreader_dictionary_info(request: Request):
    """Return metadata for the latest compiled StarDict dictionary ZIP (API key protected)."""
    from datetime import datetime

    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

    zip_path = _find_latest_dictionary_zip()
    if not zip_path:
        return {"available": False, "build_id": "", "size_bytes": 0, "updated_at": "", "download_url": ""}

    stat = zip_path.stat()
    build_id = zip_path.parent.name.replace("build_", "", 1)
    return {
        "available": True,
        "build_id": build_id,
        "size_bytes": stat.st_size,
        "updated_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
        "download_url": "/api/v1/koreader/dictionary/latest.zip",
    }


@router.get("/api/v1/koreader/dictionary/latest.zip")
def koreader_dictionary_download(request: Request):
    """Download the latest compiled StarDict dictionary ZIP directly from KOReader over Wi-Fi."""
    api_key = extract_request_api_key(request)
    with Database() as db:
        verify_api_key(api_key, db, client_ip=get_client_ip(request))

    zip_path = _find_latest_dictionary_zip()
    if not zip_path:
        raise HTTPException(status_code=404, detail="Ingen færdigbygget ordbog fundet endnu.")

    return FileResponse(
        path=str(zip_path),
        filename="ordpresse.zip",
        media_type="application/zip",
    )


