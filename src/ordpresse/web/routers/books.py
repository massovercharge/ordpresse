"""Router for Central Book Archive management, manual EPUB upload, and Bogvaskeri."""

import hashlib
import io
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import time
from typing import Optional
import urllib.parse
import uuid
import zipfile

from bs4 import BeautifulSoup
from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
import httpx
from pydantic import BaseModel

from ordpresse.db import Database
from ordpresse.net_security import (
    SSRFError,
    safe_httpx_open_stream,
    safe_resolve_under,
    validate_outbound_url,
)
from ordpresse.services.epub_laundry import LaundryOptions
from ordpresse.services.fxl_converter import is_fixed_layout_epub_file
from ordpresse.services.goodreads_sync import normalize_isbn
from ordpresse.services.metadata_enrichment import (
    COVER_CACHE_TTL_SECONDS,
    _get_cover_cache_dir,
)
from ordpresse.services.opds_service import (
    canonical_filename,
    get_books_dir,
    normalize_author_name,
    normalize_book_title,
)
from ordpresse.web.auth import (
    extract_request_api_key,
    get_client_ip,
    is_external_request,
    is_lan_auth_bypassed,
    verify_api_key,
    verify_session_token,
)
from ordpresse.web.state import book_job_queue, fxl_converter, laundry_service, metadata_enricher, mirror_prober

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_UPLOAD_EPUB_BYTES = 100 * 1024 * 1024
MAX_METADATA_ENTRY_BYTES = 2 * 1024 * 1024


def _read_zip_member_limited(zf: zipfile.ZipFile, name: str, max_bytes: int = MAX_METADATA_ENTRY_BYTES) -> bytes:
    """Safely read a small XML/OPF ZIP member up to max_bytes."""
    if not name or "\x00" in name or "\\" in name or name.startswith("/") or ".." in PurePosixPath(name).parts:
        return b""
    info = zf.getinfo(name)
    if info.file_size > max_bytes:
        return b""
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return b""
            chunks.append(chunk)
    return b"".join(chunks)


def extract_epub_metadata(epub_bytes: bytes, fallback_filename: str = "") -> tuple[str, str]:
    """Extract (title, author) from EPUB OPF metadata or fallback to clean filename stem."""
    title = ""
    author = ""
    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
            opf_path = None
            if "META-INF/container.xml" in zf.namelist():
                container = _read_zip_member_limited(zf, "META-INF/container.xml").decode("utf-8", errors="ignore")
                m = re.search(r'full-path=["\']([^"\']+\.opf)["\']', container, re.I)
                if m:
                    opf_path = m.group(1).strip()
            if not opf_path:
                for name in zf.namelist():
                    if name.lower().endswith(".opf"):
                        opf_path = name
                        break
            if opf_path and opf_path in zf.namelist():
                opf_data = _read_zip_member_limited(zf, opf_path).decode("utf-8", errors="ignore")
                try:
                    soup = BeautifulSoup(opf_data, "xml")
                except Exception:
                    soup = BeautifulSoup(opf_data, "html.parser")
                t_elem = soup.find("dc:title") or soup.find("title")
                if t_elem and t_elem.get_text(strip=True):
                    title = t_elem.get_text(strip=True)
                c_elem = soup.find("dc:creator") or soup.find("creator") or soup.find("author")
                if c_elem and c_elem.get_text(strip=True):
                    author = c_elem.get_text(strip=True)
    except Exception:
        pass

    if title:
        title = normalize_book_title(title)
    else:
        stem = Path(fallback_filename).stem if fallback_filename else "Ukendt titel"
        title = normalize_book_title(stem)
    author = normalize_author_name(author) if author else "Ukendt forfatter"

    return title, author


def extract_full_epub_librarian_metadata(epub_bytes: bytes, fallback_filename: str = "") -> dict:
    """Extract structured Goodreads Librarian metadata fields from an EPUB's OPF manifest."""
    meta = {
        "title": "",
        "author": "",
        "isbn13": "",
        "isbn10": "",
        "publisher": "",
        "pub_date": "",
        "language": "",
        "description": "",
        "format": "ebook",
        "has_cover": False,
        "formatted_text": "",
    }
    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
            names = zf.namelist()
            opf_path = None
            if "META-INF/container.xml" in names:
                container = _read_zip_member_limited(zf, "META-INF/container.xml").decode("utf-8", errors="ignore")
                m = re.search(r'full-path=["\']([^"\']+\.opf)["\']', container, re.I)
                if m:
                    opf_path = m.group(1).strip()
            if not opf_path:
                for name in names:
                    if name.lower().endswith(".opf"):
                        opf_path = name
                        break
            if opf_path and opf_path in names:
                opf_data = _read_zip_member_limited(zf, opf_path).decode("utf-8", errors="ignore")
                try:
                    soup = BeautifulSoup(opf_data, "xml")
                except Exception:
                    soup = BeautifulSoup(opf_data, "html.parser")

                def _txt(*tags: str) -> str:
                    for tag in tags:
                        el = soup.find(tag)
                        if el and el.get_text(" ", strip=True):
                            return el.get_text(" ", strip=True)
                    return ""

                meta["title"] = _txt("dc:title", "title")
                meta["author"] = _txt("dc:creator", "creator", "author")
                meta["publisher"] = _txt("dc:publisher", "publisher")
                meta["pub_date"] = _txt("dc:date", "date")[:10]
                meta["language"] = _txt("dc:language", "language")

                raw_desc = _txt("dc:description", "description")
                if raw_desc:
                    desc_soup = BeautifulSoup(raw_desc, "html.parser")
                    meta["description"] = re.sub(r"\s+", " ", desc_soup.get_text(" ", strip=True)).strip()

                for ident in soup.find_all(["dc:identifier", "identifier"]):
                    i13, i10 = normalize_isbn(ident.get_text(" ", strip=True))
                    if i13 and not meta["isbn13"]:
                        meta["isbn13"] = i13
                    if i10 and not meta["isbn10"]:
                        meta["isbn10"] = i10

                meta_cover = soup.find("meta", attrs={"name": "cover"})
                if meta_cover and meta_cover.get("content"):
                    meta["has_cover"] = True
                elif soup.find("item", attrs={"properties": re.compile(r"\bcover-image\b", re.I)}):
                    meta["has_cover"] = True
                elif any("cover" in n.lower() and n.lower().endswith((".jpg", ".jpeg", ".png", ".webp")) for n in names):
                    meta["has_cover"] = True
    except Exception:
        pass

    if not meta["title"]:
        stem = Path(fallback_filename).stem if fallback_filename else "Ukendt titel"
        meta["title"] = stem.replace("_", " ").strip() or "Ukendt titel"
    if not meta["author"]:
        meta["author"] = "Ukendt forfatter"

    lines = [
        f"Title: {meta['title']}",
        f"Author: {meta['author']}",
        f"ISBN-13: {meta['isbn13'] or '-'}",
        f"ISBN-10: {meta['isbn10'] or '-'}",
        f"Publisher: {meta['publisher'] or '-'}",
        f"Published: {meta['pub_date'] or '-'}",
        f"Language: {meta['language'] or '-'}",
        f"Format: {meta['format']}",
    ]
    if meta["description"]:
        lines.append(f"Description: {meta['description']}")
    meta["formatted_text"] = "\n".join(lines)
    return meta


MAX_COVER_MEMBER_BYTES = 10 * 1024 * 1024


def extract_epub_cover_bytes(epub_bytes: bytes) -> Optional[bytes]:
    """Extract the embedded cover image bytes from an EPUB archive, if present."""
    if not epub_bytes:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
            names = zf.namelist()
            name_set = set(names)
            lower_map = {n.lower(): n for n in names}

            opf_path = None
            if "META-INF/container.xml" in name_set:
                container = _read_zip_member_limited(zf, "META-INF/container.xml").decode("utf-8", errors="ignore")
                m = re.search(r'full-path=["\']([^"\']+\.opf)["\']', container, re.I)
                if m:
                    opf_path = m.group(1).strip()
            if not opf_path:
                for name in names:
                    if name.lower().endswith(".opf"):
                        opf_path = name
                        break

            candidate_targets: list[str] = []
            if opf_path and opf_path in name_set:
                opf_dir = PurePosixPath(opf_path).parent.as_posix()
                opf_data = _read_zip_member_limited(zf, opf_path).decode("utf-8", errors="ignore")
                try:
                    soup = BeautifulSoup(opf_data, "xml")
                except Exception:
                    soup = BeautifulSoup(opf_data, "html.parser")

                def _resolve_href(href: str) -> Optional[str]:
                    clean_href = urllib.parse.unquote(str(href or "").strip()).split("#", 1)[0]
                    if not clean_href or clean_href.startswith("/") or "\\" in clean_href or "\x00" in clean_href:
                        return None
                    joined = posixpath.normpath(
                        clean_href if opf_dir in ("", ".") else f"{opf_dir}/{clean_href}"
                    )
                    if joined.startswith("..") or joined.startswith("/"):
                        return None
                    if joined in name_set:
                        return joined
                    return lower_map.get(joined.lower())

                items = soup.find_all("item")
                # 1. EPUB 3 properties="cover-image"
                for it in items:
                    props = str(it.get("properties") or "")
                    if re.search(r"\bcover-image\b", props, re.I) and it.get("href"):
                        resolved = _resolve_href(str(it["href"]))
                        if resolved and resolved not in candidate_targets:
                            candidate_targets.append(resolved)

                # 2. EPUB 2 <meta name="cover" content="<id>">
                meta_cover = soup.find("meta", attrs={"name": re.compile(r"^cover$", re.I)})
                cover_id = str(meta_cover.get("content") or "").strip() if meta_cover else ""
                if cover_id:
                    for it in items:
                        if str(it.get("id") or "").strip() == cover_id and it.get("href"):
                            resolved = _resolve_href(str(it["href"]))
                            if resolved and resolved not in candidate_targets:
                                candidate_targets.append(resolved)

                # 3. Manifest item with id="cover" or "cover-image" and image/* media-type
                for it in items:
                    it_id = str(it.get("id") or "").strip().lower()
                    mtype = str(it.get("media-type") or "").strip().lower()
                    if it_id in ("cover", "cover-image") and mtype.startswith("image/") and it.get("href"):
                        resolved = _resolve_href(str(it["href"]))
                        if resolved and resolved not in candidate_targets:
                            candidate_targets.append(resolved)

            # 4. Fallback ZIP member matching "cover" + image extension
            for name in names:
                low = name.lower()
                if "cover" in low and low.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
                    if name not in candidate_targets:
                        candidate_targets.append(name)

            for target in candidate_targets:
                raw = _read_zip_member_limited(zf, target, max_bytes=MAX_COVER_MEMBER_BYTES)
                if raw:
                    return raw
    except Exception:
        return None
    return None


def _authorize_books_request(request: Request, db: Database, missing_detail: str) -> None:
    if is_lan_auth_bypassed(request):
        return
    if not is_external_request(request):
        token = request.cookies.get("ordpresse_session")
        if token and verify_session_token(token, db):
            return
    raw_key = extract_request_api_key(request)
    if raw_key:
        verify_api_key(raw_key, db, client_ip=get_client_ip(request))
        return
    raise HTTPException(status_code=401, detail=missing_detail)


def _require_books_session(request: Request, db: Database, missing_detail: str) -> None:
    """Require LAN admin session cookie (API keys are read-only on /api/books/*)."""
    if is_lan_auth_bypassed(request):
        return
    if not is_external_request(request):
        token = request.cookies.get("ordpresse_session")
        if token and verify_session_token(token, db):
            return
    raise HTTPException(status_code=401, detail=missing_detail)


@router.get("/api/books/{md5}/librarian-metadata")
def api_get_book_librarian_metadata(md5: str, request: Request):
    """Return structured Goodreads Librarian metadata extracted from an archived EPUB."""
    with Database() as db:
        _authorize_books_request(request, db, "Log venligst ind for at se bogmetadata.")
        match = db.get_downloaded_book(md5.strip().lower())
    if not match:
        raise HTTPException(status_code=404, detail="Bog ikke fundet i arkivet.")

    books_dir = get_books_dir().resolve()
    book_path = safe_resolve_under(books_dir, str(match["filename"]))
    if book_path is None or not book_path.exists():
        raise HTTPException(status_code=404, detail="EPUB-filen blev ikke fundet på disken.")

    return extract_full_epub_librarian_metadata(book_path.read_bytes(), fallback_filename=book_path.name)


async def load_or_fetch_book_cover_jpeg(md5: str, db: Database) -> Optional[bytes]:
    """Load cached JPEG cover for an archived book, or extract from EPUB / fetch fallback."""
    clean_md5 = md5.strip().lower()
    if not re.match(r"^[0-9a-f]{32}$", clean_md5):
        return None

    match = db.get_downloaded_book(clean_md5)
    if not match:
        return None

    cache_dir = _get_cover_cache_dir()
    cache_path = cache_dir / f"book_{clean_md5}.jpg"
    try:
        if cache_path.is_file():
            st = cache_path.stat()
            if st.st_size > 0 and (time.time() - st.st_mtime) < COVER_CACHE_TTL_SECONDS:
                return cache_path.read_bytes()
    except Exception:
        pass

    def _save_cache(jpeg_bytes: bytes) -> bytes:
        tmp_path = cache_dir / f".book_{clean_md5}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp_path.write_bytes(jpeg_bytes)
            os.replace(tmp_path, cache_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
        return jpeg_bytes

    books_dir = get_books_dir().resolve()
    safe_name = Path(str(match.get("filename") or "").replace("\\", "/")).name
    book_path = (books_dir / safe_name).resolve() if safe_name else None

    isbn13 = ""
    if book_path and book_path.is_relative_to(books_dir) and book_path.is_file():
        raw_bytes = book_path.read_bytes()
        embedded = extract_epub_cover_bytes(raw_bytes)
        if embedded:
            jpeg = metadata_enricher._normalize_cover_to_jpeg(embedded)
            if jpeg:
                return _save_cache(jpeg)
        epub_meta = extract_full_epub_librarian_metadata(raw_bytes, fallback_filename=safe_name)
        isbn13 = str(epub_meta.get("isbn13") or "").strip()

    cover_hint = str(match.get("cover_url") or "").strip()
    jpeg = await metadata_enricher.fetch_cover_jpeg(
        md5=clean_md5,
        isbn=isbn13,
        cover_url=cover_hint,
        db=db,
    )
    if jpeg:
        return _save_cache(jpeg)

    title = str(match.get("title") or "").strip()
    author = str(match.get("author") or "").strip()
    if title:
        enriched = await metadata_enricher.enrich_book(
            md5=clean_md5,
            title=title,
            author=author,
            isbn=isbn13,
            db=db,
        )
        enr_meta = enriched.get("metadata") or {}
        enr_isbn = str(enr_meta.get("isbn") or isbn13 or "").strip()
        enr_cover = str(enr_meta.get("cover") or "").strip()
        if enr_isbn or enr_cover:
            jpeg = await metadata_enricher.fetch_cover_jpeg(
                md5=clean_md5,
                isbn=enr_isbn,
                cover_url=enr_cover,
                db=db,
            )
            if jpeg:
                return _save_cache(jpeg)

    return None


@router.get("/api/books/{md5}/cover")
async def api_get_book_cover(md5: str, request: Request):
    """Serve normalized JPEG cover for an archived book (EPUB embedded first, then ISBN/metadata fallback)."""
    with Database() as db:
        _authorize_books_request(request, db, "Log venligst ind for at se bogforsider.")

        clean_md5 = md5.strip().lower()
        if not re.match(r"^[0-9a-f]{32}$", clean_md5):
            raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

        if not db.get_downloaded_book(clean_md5):
            raise HTTPException(status_code=404, detail="Bog ikke fundet i arkivet.")

        jpeg = await load_or_fetch_book_cover_jpeg(clean_md5, db)
    if not jpeg:
        raise HTTPException(status_code=404, detail="Ingen forside fundet for bogen.")
    return Response(
        content=jpeg,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@router.get("/api/books")
def api_list_books(request: Request):
    """List all downloaded books in the local archive (session or API key protected)."""
    with Database() as db:
        _authorize_books_request(request, db, "Log venligst ind for at se bogarkivet.")
        books = db.list_downloaded_books()
    books_dir = get_books_dir()
    books_root = books_dir.resolve()
    enriched = []
    for b in books:
        item = dict(b)
        fmt = str(item.get("format") or "epub").strip().lower()
        fn = Path(str(item.get("filename") or "").replace("\\", "/")).name
        is_fxl = False
        if fmt == "epub" and fn:
            epub_path = (books_dir / fn).resolve()
            if epub_path.is_relative_to(books_root) and epub_path.is_file():
                is_fxl = is_fixed_layout_epub_file(epub_path)
        item["is_fixed_layout"] = is_fxl
        enriched.append(item)
    return enriched


class ConvertBookPayload(BaseModel):
    """Request body for on-demand Fixed-Layout EPUB conversion to PDF or CBZ."""

    output_format: str = "pdf"
    refetch_source: bool = False
    background: bool = False


@router.post("/api/books/{md5}/convert")
async def api_convert_book(md5: str, payload: ConvertBookPayload, request: Request):
    """Convert an archived EPUB (e.g. Fixed-Layout/comic) into PDF or CBZ via Headless Chromium."""
    with Database() as db:
        _require_books_session(request, db, "Log venligst ind for at konvertere bøger.")

        cleaned_md5 = md5.strip().lower()
        if not re.match(r"^[0-9a-fA-F]{32}$", cleaned_md5):
            raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

        fmt = (payload.output_format or "pdf").strip().lower()
        if fmt not in ("pdf", "cbz"):
            raise HTTPException(status_code=400, detail="Formatet skal være 'pdf' eller 'cbz'.")

        book = db.get_downloaded_book(cleaned_md5)
    if not book:
        raise HTTPException(status_code=404, detail="Bogen blev ikke fundet i arkivet.")

    book_fmt = str(book.get("format") or "epub").strip().lower()
    if book_fmt != "epub":
        raise HTTPException(status_code=400, detail="Kun EPUB-bøger kan konverteres.")

    books_dir = get_books_dir()
    books_root = books_dir.resolve()
    safe_fn = Path(str(book["filename"]).replace("\\", "/")).name
    src_path = (books_dir / safe_fn).resolve()
    if not src_path.is_relative_to(books_root):
        raise HTTPException(status_code=400, detail="Ugyldigt filnavn.")

    title = str(book.get("title") or Path(safe_fn).stem).strip() or "Bog"
    author = str(book.get("author") or "Ukendt").strip() or "Ukendt"

    if payload.background:
        if not payload.refetch_source and not src_path.is_file():
            raise HTTPException(status_code=404, detail="EPUB-filen mangler på disken.")
        job = book_job_queue.enqueue_convert(
            md5=cleaned_md5,
            output_format=fmt,
            refetch_source=payload.refetch_source,
            title=title,
            author=author,
        )
        return JSONResponse(
            status_code=202,
            content={
                "status": "queued",
                "message": f"Konvertering af '{title}' til {fmt.upper()} er sat i baggrundskø.",
                "job": job.to_dict(),
            },
        )

    if payload.refetch_source:
        ticket = await mirror_prober.resolve_download_ticket(cleaned_md5)
        if ticket.get("status") != "ok" or not ticket.get("download_url"):
            raise HTTPException(
                status_code=502,
                detail=ticket.get("message") or "Kunne ikke finde spejl-kilde til at genhente rå EPUB.",
            )
        from ordpresse.services.mirror_prober import BROWSER_UA

        tmp_src = books_dir / f".{safe_fn}.{uuid.uuid4().hex[:8]}.tmp"
        async with httpx.AsyncClient(
            verify=True,
            headers={"User-Agent": BROWSER_UA},
            follow_redirects=False,
            timeout=httpx.Timeout(300.0, connect=20.0),
        ) as client:
            stream_cm = None
            stream_exc: tuple[object, object, object] = (None, None, None)
            try:
                try:
                    stream_cm, resp = await safe_httpx_open_stream(client, ticket["download_url"])
                except SSRFError as exc:
                    raise HTTPException(
                        status_code=502,
                        detail="Spejlets download-URL blev afvist af sikkerhedspolitik.",
                    ) from exc
                if resp.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Genhentning fra spejl gav ingen gyldig EPUB (HTTP {resp.status_code}).",
                    )
                raw_cl = str((getattr(resp, "headers", None) or {}).get("content-length") or "").strip()
                expected_cl = int(raw_cl) if raw_cl.isdigit() and int(raw_cl) > 0 else 0
                if expected_cl > MAX_UPLOAD_EPUB_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="EPUB-filen overstiger den maksimale størrelse (100 MB).",
                    )
                chunks: list[bytes] = []
                total_len = 0
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total_len += len(chunk)
                    if total_len > MAX_UPLOAD_EPUB_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail="EPUB-filen overstiger den maksimale størrelse (100 MB).",
                        )
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
                if len(raw_bytes) < 100 or not raw_bytes.startswith(b"PK\x03\x04") or not zipfile.is_zipfile(io.BytesIO(raw_bytes)):
                    raise HTTPException(
                        status_code=502,
                        detail=f"Genhentning fra spejl gav ingen gyldig EPUB (HTTP {resp.status_code}).",
                    )
                tmp_src.write_bytes(raw_bytes)
                os.replace(tmp_src, src_path)
            except BaseException as exc:
                stream_exc = (type(exc), exc, exc.__traceback__)
                tmp_src.unlink(missing_ok=True)
                raise
            finally:
                if stream_cm is not None:
                    await stream_cm.__aexit__(*stream_exc)
    else:
        if not src_path.is_file():
            raise HTTPException(status_code=404, detail="EPUB-filen mangler på disken.")
        raw_bytes = src_path.read_bytes()

    opf_title, opf_author = extract_epub_metadata(raw_bytes, fallback_filename=safe_fn)
    title = opf_title if opf_title != "Ukendt titel" else normalize_book_title(title)
    author = opf_author if opf_author != "Ukendt forfatter" else normalize_author_name(author)

    if payload.refetch_source:
        with Database() as db:
            db.save_downloaded_book(
                md5=cleaned_md5,
                title=title,
                author=author,
                filename=safe_fn,
                size_bytes=len(raw_bytes),
                format="epub",
                download_source=str(book.get("download_source") or "mirror_refetch"),
            )

    try:
        conv = await fxl_converter.convert_epub(raw_bytes, output_format=fmt)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception(f"Fejl under FXL-konvertering for {cleaned_md5} -> {fmt}: {exc}")
        raise HTTPException(status_code=500, detail=f"Konvertering fejlede: {exc}") from exc

    out_md5 = hashlib.md5(conv.output_bytes).hexdigest()
    author_for_fn = "" if author in ("Ukendt", "Ukendt forfatter") else author
    out_fn = canonical_filename(title, author_for_fn, ext=fmt)
    out_target = (books_dir / out_fn).resolve()
    if not out_target.is_relative_to(books_root):
        raise HTTPException(status_code=400, detail="Ugyldigt output-filnavn.")

    with Database() as db:
        if out_target.exists():
            existing_conflict = any(
                str(b.get("filename") or "") == out_fn and str(b.get("md5") or "").lower() != out_md5
                for b in db.list_downloaded_books()
            )
            if existing_conflict:
                out_fn = f"{Path(out_fn).stem}_{out_md5[:8]}.{fmt}"
                out_target = (books_dir / out_fn).resolve()

        tmp_out = books_dir / f".{out_fn}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp_out.write_bytes(conv.output_bytes)
            os.replace(tmp_out, out_target)
        except Exception:
            tmp_out.unlink(missing_ok=True)
            raise

        db.save_downloaded_book(
            md5=out_md5,
            title=title,
            author=author,
            filename=out_fn,
            size_bytes=len(conv.output_bytes),
            format=fmt,
            download_source=f"fxl_convert:{cleaned_md5}",
        )

    try:
        cover_dir = _get_cover_cache_dir()
        src_cover = cover_dir / f"book_{cleaned_md5}.jpg"
        dst_cover = cover_dir / f"book_{out_md5}.jpg"
        if src_cover.is_file() and not dst_cover.exists():
            shutil.copy2(src_cover, dst_cover)
    except Exception:
        pass

    return {
        "status": "ok",
        "message": f"Konverterede '{title}' til {fmt.upper()} ({conv.page_count} sider).",
        "book": {
            "md5": out_md5,
            "title": title,
            "author": author,
            "filename": out_fn,
            "format": fmt,
            "size_bytes": len(conv.output_bytes),
            "page_count": conv.page_count,
            "viewport_width": conv.viewport_width,
            "viewport_height": conv.viewport_height,
            "processing_ms": conv.processing_ms,
            "refetched_source": payload.refetch_source,
        },
    }


def _choose_collision_free_filename(
    clean_title: str,
    clean_author: str,
    ext: str,
    own_md5: str,
    books_by_md5: dict[str, dict],
) -> str:
    """Build canonical filename and append MD5 prefix only if another book already claims it."""
    author_for_fn = "" if clean_author in ("Ukendt", "Ukendt forfatter") else clean_author
    candidate = canonical_filename(clean_title, author_for_fn, ext=ext)
    conflict = any(
        other_md5 != own_md5 and str(other.get("filename") or "") == candidate
        for other_md5, other in books_by_md5.items()
    )
    if conflict:
        candidate = f"{Path(candidate).stem}_{own_md5[:8]}.{ext}"
    return candidate


def normalize_archive_books(db: Database, books_dir: Optional[Path] = None) -> dict:
    """
    Normalize titles, authors, and canonical disk filenames across all archived books.
    Pass 1 extracts clean OPF metadata from EPUB files; Pass 2 updates non-EPUBs
    (including converted PDF/CBZ books linked via download_source='fxl_convert:<md5>').
    """
    active_dir = books_dir or get_books_dir()
    books_root = active_dir.resolve()
    books = db.list_downloaded_books()
    books_by_md5 = {str(b.get("md5") or "").strip().lower(): dict(b) for b in books}
    epub_meta_by_md5: dict[str, tuple[str, str]] = {}
    changes: list[dict] = []

    def _apply_book_normalization(b: dict, clean_title: str, clean_author: str, ext: str) -> None:
        md5 = str(b.get("md5") or "").strip().lower()
        old_fn = Path(str(b.get("filename") or "").replace("\\", "/")).name
        old_title = str(b.get("title") or "")
        old_author = str(b.get("author") or "")
        old_size = int(b.get("size_bytes") or 0)

        new_fn = _choose_collision_free_filename(clean_title, clean_author, ext, md5, books_by_md5)
        old_path = (active_dir / old_fn).resolve() if old_fn else None
        new_path = (active_dir / new_fn).resolve()
        new_size = old_size

        if (
            old_path is not None
            and old_path.is_relative_to(books_root)
            and new_path.is_relative_to(books_root)
            and old_path.is_file()
        ):
            new_size = old_path.stat().st_size
            if new_fn != old_fn:
                still_used = any(
                    other_md5 != md5 and Path(str(other.get("filename") or "").replace("\\", "/")).name == old_fn
                    for other_md5, other in books_by_md5.items()
                )
                if not new_path.exists():
                    if still_used:
                        shutil.copy2(old_path, new_path)
                    else:
                        os.replace(old_path, new_path)
                    new_size = new_path.stat().st_size

        changed = (
            clean_title != old_title
            or clean_author != old_author
            or new_fn != old_fn
            or new_size != old_size
        )
        if changed:
            db.save_downloaded_book(
                md5=md5,
                title=clean_title,
                author=clean_author,
                filename=new_fn,
                size_bytes=new_size,
                format=ext,
                download_source=b.get("download_source"),
            )
            books_by_md5[md5]["title"] = clean_title
            books_by_md5[md5]["author"] = clean_author
            books_by_md5[md5]["filename"] = new_fn
            books_by_md5[md5]["size_bytes"] = new_size
            changes.append(
                {
                    "md5": md5,
                    "format": ext,
                    "old_title": old_title,
                    "new_title": clean_title,
                    "old_author": old_author,
                    "new_author": clean_author,
                    "old_filename": old_fn,
                    "new_filename": new_fn,
                }
            )

    # Pass 1: EPUBs (extract OPF metadata directly from archive on disk)
    for b in books:
        ext = str(b.get("format") or "epub").strip().lower()
        if ext != "epub":
            continue
        md5 = str(b.get("md5") or "").strip().lower()
        old_fn = Path(str(b.get("filename") or "").replace("\\", "/")).name
        old_path = (active_dir / old_fn).resolve() if old_fn else None
        if old_path is not None and old_path.is_relative_to(books_root) and old_path.is_file():
            opf_title, opf_author = extract_epub_metadata(old_path.read_bytes(), fallback_filename=old_fn)
            clean_title = opf_title if opf_title != "Ukendt titel" else normalize_book_title(str(b.get("title") or old_fn))
            clean_author = opf_author if opf_author != "Ukendt forfatter" else normalize_author_name(str(b.get("author") or ""))
        else:
            clean_title = normalize_book_title(str(b.get("title") or old_fn))
            clean_author = normalize_author_name(str(b.get("author") or ""))

        epub_meta_by_md5[md5] = (clean_title, clean_author)
        _apply_book_normalization(b, clean_title, clean_author, ext)

    # Pass 2: Non-EPUBs (PDF, CBZ, etc. — inherit linked FXL EPUB metadata if available)
    for b in books:
        ext = str(b.get("format") or "epub").strip().lower()
        if ext == "epub":
            continue
        src = str(b.get("download_source") or "").strip()
        if src.startswith("fxl_convert:"):
            src_md5 = src.split(":", 1)[1].strip().lower()
            if src_md5 in epub_meta_by_md5:
                clean_title, clean_author = epub_meta_by_md5[src_md5]
            else:
                clean_title = normalize_book_title(str(b.get("title") or b.get("filename") or ""))
                clean_author = normalize_author_name(str(b.get("author") or ""))
        else:
            clean_title = normalize_book_title(str(b.get("title") or b.get("filename") or ""))
            clean_author = normalize_author_name(str(b.get("author") or ""))
        _apply_book_normalization(b, clean_title, clean_author, ext)

    return {
        "status": "ok",
        "checked": len(books),
        "updated": len(changes),
        "changes": changes,
    }


@router.post("/api/books/normalize")
def api_normalize_books(request: Request):
    """Normalize metadata and canonical filenames across all archived books."""
    with Database() as db:
        _require_books_session(request, db, "Log venligst ind for at normalisere bogarkivet.")
        return normalize_archive_books(db)


class QueueDownloadPayload(BaseModel):
    """Request body for queuing a background book download from mirrors into OPDS."""

    md5: str
    title: str = ""
    author: str = ""
    format: str = "epub"
    convert_to: str = ""


@router.post("/api/books/jobs/download")
async def api_queue_book_download(payload: QueueDownloadPayload, request: Request):
    """Queue a book download from mirrors into the background worker (returns HTTP 202)."""
    with Database() as db:
        _require_books_session(request, db, "Log venligst ind for at sætte bøger i download-kø.")

        cleaned_md5 = payload.md5.strip().lower()
        if not re.match(r"^[0-9a-fA-F]{32}$", cleaned_md5):
            raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

        conv = (payload.convert_to or "").strip().lstrip(".").lower()
        if conv and conv not in ("pdf", "cbz"):
            raise HTTPException(status_code=400, detail="Konvertering skal være 'pdf' eller 'cbz'.")

        books_dir = get_books_dir()
        if conv:
            target_src = f"fxl_convert:{cleaned_md5}"
            for b in db.list_downloaded_books():
                if (
                    str(b.get("download_source") or "").strip().lower() == target_src
                    and str(b.get("format") or "").strip().lower() == conv
                    and (books_dir / Path(str(b["filename"]).replace("\\", "/")).name).is_file()
                ):
                    return {
                        "status": "already_exists",
                        "message": f"'{b['title']}' ({conv.upper()}) findes allerede i bogarkivet og OPDS.",
                        "book": b,
                    }

            existing = db.get_downloaded_book(cleaned_md5)
            if (
                existing
                and str(existing.get("format") or "epub").strip().lower() == "epub"
                and (books_dir / Path(str(existing["filename"]).replace("\\", "/")).name).is_file()
            ):
                job = book_job_queue.enqueue_convert(
                    md5=cleaned_md5,
                    output_format=conv,
                    refetch_source=False,
                    title=str(existing.get("title") or payload.title or ""),
                    author=str(existing.get("author") or payload.author or ""),
                )
                return JSONResponse(
                    status_code=202,
                    content={
                        "status": "queued",
                        "message": f"'{job.title}' konverteres fra arkivet til {conv.upper()} i baggrunden.",
                        "job": job.to_dict(),
                    },
                )

            try:
                job = book_job_queue.enqueue_download(
                    md5=cleaned_md5,
                    title=payload.title,
                    author=payload.author,
                    target_format=payload.format,
                    convert_to=conv,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse(
                status_code=202,
                content={
                    "status": "queued",
                    "message": f"'{job.title}' er sat i kø til download og {conv.upper()}-konvertering.",
                    "job": job.to_dict(),
                },
            )

        existing = db.get_downloaded_book(cleaned_md5)
        if existing and (books_dir / Path(str(existing["filename"]).replace("\\", "/")).name).is_file():
            return {
                "status": "already_exists",
                "message": f"'{existing['title']}' findes allerede i bogarkivet og OPDS.",
                "book": existing,
            }

        job = book_job_queue.enqueue_download(
            md5=cleaned_md5,
            title=payload.title,
            author=payload.author,
            target_format=payload.format,
        )
        return JSONResponse(
            status_code=202,
            content={
                "status": "queued",
                "message": f"'{job.title}' er sat i baggrunds-downloadkøen.",
                "job": job.to_dict(),
            },
        )


@router.get("/api/books/jobs")
def api_list_book_jobs(request: Request):
    """List background download and conversion jobs."""
    with Database() as db:
        _authorize_books_request(request, db, "Log venligst ind for at se baggrundsjobs.")
    return {
        "status": "ok",
        "active_count": book_job_queue.active_count(),
        "jobs": book_job_queue.list_jobs(),
    }


@router.delete("/api/books/jobs/{job_id}")
def api_delete_book_job(job_id: str, request: Request):
    """Dismiss a finished/failed job or cancel a queued job."""
    with Database() as db:
        _require_books_session(request, db, "Log venligst ind for at håndtere baggrundsjobs.")
    removed = book_job_queue.remove_or_cancel_job(job_id.strip())
    return {"status": "ok", "removed": removed}


@router.post("/api/books/upload")
async def api_upload_book(
    request: Request,
    file: UploadFile = File(...),
    wash: bool = Form(default=True),
):
    """
    Upload an EPUB book to the central archive.
    If wash=True (default), the EPUB is automatically processed through
    Bogvaskeri v2.0 (DOM OCR paragraph healing, Danish typography, CSS sanitizing,
    e-ink image downsampling, and pre-warmed lexical dictionary cache).
    Saves to data/books/<canonical_filename> and registers in OPDS downloaded_books.
    """
    with Database() as db:
        _require_books_session(request, db, "Log venligst ind for at uploade bøger.")

    filename = file.filename or "book.epub"
    if not filename.lower().endswith(".epub"):
        raise HTTPException(status_code=400, detail="Kun .epub filer understøttes.")

    raw_chunks: list[bytes] = []
    total_read = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > MAX_UPLOAD_EPUB_BYTES:
            raise HTTPException(status_code=413, detail="EPUB-filen overstiger den maksimale uploadstørrelse (100 MB).")
        raw_chunks.append(chunk)
    raw_bytes = b"".join(raw_chunks)

    if len(raw_bytes) < 100 or not raw_bytes.startswith(b"PK\x03\x04"):
        raise HTTPException(status_code=400, detail="Filen er ikke en gyldig EPUB-fil (ugyldig ZIP header).")

    books_dir = get_books_dir()
    laundry_stats = None

    if wash:
        opts = LaundryOptions(
            heal_ocr_paragraphs=True,
            rebuild_missing_toc=True,
            danish_quote_style="guillemets",
            generate_lexical_cache=True,
        )
        try:
            result = await laundry_service.process_epub(raw_bytes, opts)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        final_bytes = result.epub_bytes
        final_md5 = result.book_md5
        laundry_stats = {
            "paragraphs_healed": result.paragraphs_healed,
            "toc_entries_rebuilt": result.toc_entries_rebuilt,
            "prewarmed_words": result.prewarmed_words_count,
            "detected_language": result.detected_language,
            "original_size_kb": result.original_size_kb,
            "polished_size_kb": result.polished_size_kb,
            "processing_ms": result.processing_ms,
        }
    else:
        final_bytes = raw_bytes
        final_md5 = hashlib.md5(raw_bytes).hexdigest()

    title, author = extract_epub_metadata(final_bytes, fallback_filename=filename)
    clean_fn = canonical_filename(title, author, ext="epub")
    target_path = (books_dir / clean_fn).resolve()
    if not target_path.is_relative_to(books_dir.resolve()):
        raise HTTPException(status_code=400, detail="Ugyldigt filnavn.")

    with Database() as db:
        if target_path.exists():
            existing_same_fn = any(
                str(b.get("filename") or "") == clean_fn and str(b.get("md5") or "").lower() != final_md5
                for b in db.list_downloaded_books()
            )
            if existing_same_fn:
                clean_fn = f"{Path(clean_fn).stem}_{final_md5[:8]}.epub"
                target_path = (books_dir / clean_fn).resolve()

        tmp_path = books_dir / f".{clean_fn}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp_path.write_bytes(final_bytes)
            os.replace(tmp_path, target_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        db.save_downloaded_book(
            md5=final_md5,
            title=title,
            author=author,
            filename=clean_fn,
            size_bytes=len(final_bytes),
            download_source="web_upload",
        )

    return {
        "status": "ok",
        "message": f"Bogen '{title}' af {author} er uploadet{' og vasket' if wash else ''}!",
        "book": {
            "md5": final_md5,
            "title": title,
            "author": author,
            "filename": clean_fn,
            "size_bytes": len(final_bytes),
            "washed": wash,
            "laundry": laundry_stats,
        },
    }


@router.delete("/api/books/{md5}")
def api_delete_book(md5: str, request: Request):
    """Delete a book from database and physical disk (admin session required)."""
    with Database() as db:
        _require_books_session(request, db, "Kræver administrator-adgang.")

        cleaned_md5 = md5.strip().lower()
        book = db.get_downloaded_book(cleaned_md5)
        if book:
            books_dir = get_books_dir()
            safe_fn = Path(str(book["filename"]).replace("\\", "/")).name
            target_file = (books_dir / safe_fn).resolve()
            still_referenced = any(
                str(b.get("filename") or "") == book["filename"]
                and str(b.get("md5") or "").lower() != cleaned_md5
                for b in db.list_downloaded_books()
            )
            db.delete_downloaded_book(cleaned_md5)
            if not still_referenced and target_file.is_relative_to(books_dir.resolve()):
                target_file.unlink(missing_ok=True)
            try:
                (_get_cover_cache_dir() / f"book_{cleaned_md5}.jpg").unlink(missing_ok=True)
            except Exception:
                pass
            return {"status": "ok", "message": f"Bogen '{book['title']}' blev slettet fra arkivet."}
    return {"status": "ok", "message": "Bogen fandtes ikke i arkivet."}
