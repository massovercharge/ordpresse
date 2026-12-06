"""Router for OPDS 1.2 Acquisition Feed & Direct Book Download for CrossPoint and e-readers."""

import os
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from ordpresse.db import Database
from ordpresse.net_security import SSRFError, validate_outbound_url
from ordpresse.services.opds_service import (
    generate_articles_opds_feed,
    generate_opds_feed,
    get_articles_dir,
    get_books_dir,
)
from ordpresse.web.auth import (
    extract_request_api_key,
    get_client_ip,
    is_lan_auth_bypassed,
    verify_api_key,
    verify_session_token,
)
from ordpresse.web.state import mirror_prober

router = APIRouter()

_SAFE_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]+|\[[0-9a-fA-F:]+\])(?::\d{1,5})?$"
)


def _resolve_safe_base_url(request: Request) -> str:
    """Resolve and strictly validate the OPDS base URL against header injection."""
    public_url = os.getenv("ORDPRESSE_PUBLIC_URL", "").strip()
    if public_url:
        try:
            return validate_outbound_url(public_url, resolve_dns=False).rstrip("/")
        except SSRFError:
            pass

    raw_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or "localhost"
    ).split(",")[0].strip()
    if not _SAFE_HOST_RE.match(raw_host):
        host = "localhost"
    else:
        host = raw_host

    raw_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if raw_proto in ("http", "https"):
        proto = raw_proto
    elif request.url.scheme == "https":
        proto = "https"
    else:
        proto = "http"

    return f"{proto}://{host}"


def _authorize_opds_request(request: Request, db: Database) -> str | None:
    raw_key = extract_request_api_key(request)
    if is_lan_auth_bypassed(request):
        return raw_key
    token = request.cookies.get("ordpresse_session")
    if token and verify_session_token(token, db):
        return raw_key
    verify_api_key(raw_key, db, client_ip=get_client_ip(request))
    return raw_key


@router.get("/opds")
@router.get("/api/v1/opds")
async def get_opds_catalog_endpoint(request: Request):
    """
    Standard OPDS 1.2 Acquisition Feed for CrossPoint Reader and KOReader.
    Accepts ?api_key= query param, X-API-Key header, HTTP Basic Auth, or session cookie.
    """
    db = Database()
    raw_key = _authorize_opds_request(request, db)
    books = db.list_downloaded_books()
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_feed(books, base_url=base_url, api_key=raw_key)
    return Response(
        content=feed_xml,
        media_type="application/atom+xml;profile=opds-catalog;kind=acquisition;charset=utf-8",
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/download/{md5}")
async def opds_download_book_endpoint(md5: str, request: Request):
    """
    Direct authenticated OPDS book acquisition endpoint for CrossPoint and e-readers.
    Serves the exact cached binary EPUB file with Accept-Ranges: bytes.
    Accepts ?api_key= query param, X-API-Key header, HTTP Basic Auth, or session cookie.
    """
    cleaned_md5 = md5.strip().lower()
    if not re.match(r"^[0-9a-fA-F]{32}$", cleaned_md5):
        raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

    db = Database()
    _authorize_opds_request(request, db)

    books_dir = get_books_dir()
    book = db.get_downloaded_book(cleaned_md5)

    if book and (books_dir / book["filename"]).is_file():
        file_path = books_dir / book["filename"]
        fmt = str(book.get("format") or Path(book["filename"]).suffix.lstrip(".") or "epub").lower()
        dl_mime = {
            "epub": "application/epub+zip",
            "pdf": "application/pdf",
            "cbz": "application/vnd.comicbook+zip",
            "cbr": "application/vnd.comicbook-rar",
        }.get(fmt, "application/octet-stream")
        return FileResponse(
            file_path,
            media_type=dl_mime,
            filename=book["filename"],
            headers={
                "X-MD5": cleaned_md5,
                "Accept-Ranges": "bytes",
                "Content-Disposition": f'attachment; filename="{book["filename"]}"',
            },
        )

    # Fallback: if not yet cached, resolve ticket and download
    ticket = await mirror_prober.resolve_download_ticket(cleaned_md5)
    if ticket.get("status") != "ok" or not ticket.get("download_url"):
        raise HTTPException(status_code=404, detail="Bogen blev ikke fundet i arkivet eller på aktive spejle.")

    try:
        safe_dl_url = validate_outbound_url(ticket["download_url"], resolve_dns=False)
    except SSRFError as exc:
        raise HTTPException(status_code=502, detail="Spejlets download-URL blev afvist af sikkerhedspolitik.") from exc

    from ordpresse.services.mirror_prober import BROWSER_UA
    import httpx

    fn = book["filename"] if book else f"{cleaned_md5}.epub"
    target_path = books_dir / fn
    async with httpx.AsyncClient(
        verify=True,
        headers={"User-Agent": BROWSER_UA},
        follow_redirects=True,
        timeout=httpx.Timeout(120.0, connect=15.0),
    ) as client:
        r = await client.get(safe_dl_url)
        if r.status_code == 200 and len(r.content) > 1000:
            target_path.write_bytes(r.content)
            db.save_downloaded_book(
                md5=cleaned_md5,
                title=book["title"] if book else fn[:-5],
                author=book["author"] if book else "Ukendt",
                filename=fn,
                size_bytes=len(r.content),
            )
            return FileResponse(
                target_path,
                media_type="application/epub+zip",
                filename=fn,
                headers={
                    "X-MD5": cleaned_md5,
                    "Accept-Ranges": "bytes",
                    "Content-Disposition": f'attachment; filename="{fn}"',
                },
            )
        raise HTTPException(status_code=502, detail="Fejl ved hentning af bog fra spejl.")


@router.get("/opds/articles")
@router.get("/api/v1/opds/articles")
async def get_opds_articles_endpoint(request: Request):
    """OPDS 1.2 Acquisition Feed for Web-to-EPUB 'Læs Senere' articles."""
    db = Database()
    raw_key = _authorize_opds_request(request, db)
    articles = db.list_articles(unread_only=False)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_articles_opds_feed(articles, base_url=base_url, api_key=raw_key)
    return Response(
        content=feed_xml,
        media_type="application/atom+xml;profile=opds-catalog;kind=acquisition;charset=utf-8",
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/articles/download/{md5}")
async def opds_download_article_endpoint(md5: str, request: Request):
    """Direct authenticated EPUB download endpoint for saved Web-to-EPUB articles."""
    cleaned_md5 = md5.strip().lower()
    if not re.match(r"^[0-9a-fA-F]{32}$", cleaned_md5):
        raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

    db = Database()
    _authorize_opds_request(request, db)

    article = db.get_article(cleaned_md5)
    if not article:
        raise HTTPException(status_code=404, detail="Artiklen blev ikke fundet.")

    file_path = get_articles_dir() / article["filename"]
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Artikel-filen mangler på disken.")

    return FileResponse(
        file_path,
        media_type="application/epub+zip",
        filename=article["filename"],
        headers={
            "X-MD5": cleaned_md5,
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'attachment; filename="{article["filename"]}"',
        },
    )


