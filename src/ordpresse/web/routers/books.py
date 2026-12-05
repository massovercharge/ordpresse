"""Router for Central Book Archive management, manual EPUB upload, and Bogvaskeri."""

import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import uuid
import zipfile

from bs4 import BeautifulSoup
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from ordpresse.db import Database
from ordpresse.services.epub_laundry import LaundryOptions
from ordpresse.services.goodreads_sync import normalize_isbn
from ordpresse.services.opds_service import canonical_filename, get_books_dir
from ordpresse.web.auth import (
    extract_request_api_key,
    get_client_ip,
    is_lan_auth_bypassed,
    verify_api_key,
    verify_session_token,
)
from ordpresse.web.state import laundry_service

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

    if not title:
        stem = Path(fallback_filename).stem if fallback_filename else "Ukendt titel"
        title = stem.replace("_", " ").strip() or "Ukendt titel"
    if not author:
        author = "Ukendt forfatter"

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


def _authorize_books_request(request: Request, db: Database, missing_detail: str) -> None:
    if is_lan_auth_bypassed(request):
        return
    token = request.cookies.get("ordpresse_session")
    if token and verify_session_token(token, db):
        return
    raw_key = extract_request_api_key(request)
    if raw_key:
        verify_api_key(raw_key, db, client_ip=get_client_ip(request))
        return
    raise HTTPException(status_code=401, detail=missing_detail)


@router.get("/api/books/{md5}/librarian-metadata")
def api_get_book_librarian_metadata(md5: str, request: Request):
    """Return structured Goodreads Librarian metadata extracted from an archived EPUB."""
    db = Database()
    _authorize_books_request(request, db, "Log venligst ind for at se bogmetadata.")

    match = db.get_downloaded_book(md5.strip().lower())
    if not match:
        raise HTTPException(status_code=404, detail="Bog ikke fundet i arkivet.")

    books_dir = get_books_dir().resolve()
    book_path = (books_dir / Path(str(match["filename"]).replace("\\", "/")).name).resolve()
    if not book_path.is_relative_to(books_dir) or not book_path.exists():
        raise HTTPException(status_code=404, detail="EPUB-filen blev ikke fundet på disken.")

    return extract_full_epub_librarian_metadata(book_path.read_bytes(), fallback_filename=match["filename"])


@router.get("/api/books")
def api_list_books(request: Request):
    """List all downloaded books in the local archive (session or API key protected)."""
    db = Database()
    _authorize_books_request(request, db, "Log venligst ind for at se bogarkivet.")
    return db.list_downloaded_books()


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
    db = Database()
    _authorize_books_request(request, db, "Log venligst ind for at uploade bøger.")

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
    if not is_lan_auth_bypassed(request):
        token = request.cookies.get("ordpresse_session")
        if not token or not verify_session_token(token):
            raise HTTPException(status_code=401, detail="Kræver administrator-adgang.")

    cleaned_md5 = md5.strip().lower()
    db = Database()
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
        return {"status": "ok", "message": f"Bogen '{book['title']}' blev slettet fra arkivet."}
    return {"status": "ok", "message": "Bogen fandtes ikke i arkivet."}
