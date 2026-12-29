"""Router for OPDS 1.2 Acquisition Feed & Direct Book Download for CrossPoint and e-readers."""

import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
import httpx

from ordpresse.db import Database
from ordpresse.net_security import (
    SSRFError,
    safe_httpx_open_stream,
    safe_resolve_under,
    validate_outbound_url,
)
from ordpresse.services.opds_service import (
    OPDS_DEFAULT_PAGE_SIZE,
    build_opds_url,
    compute_formats_by_key,
    danish_sort_key,
    filter_books_by_query,
    generate_articles_opds_feed,
    generate_opds_feed,
    generate_opds_navigation_feed,
    generate_opds_root_feed,
    generate_opensearch_xml,
    get_articles_dir,
    get_books_dir,
    letter_bucket,
    normalize_author_name,
    paginate_items,
)
from ordpresse.web.auth import (
    extract_request_api_key,
    get_client_ip,
    is_external_request,
    is_lan_auth_bypassed,
    verify_api_key,
    verify_session_token,
)
from ordpresse.web.state import mirror_prober

router = APIRouter()

MAX_OPDS_DOWNLOAD_BYTES = 100 * 1024 * 1024

_OPDS_MEDIA_TYPE = "application/atom+xml;profile=opds-catalog;kind=acquisition;charset=utf-8"
_OPDS_NAV_MEDIA_TYPE = "application/atom+xml;profile=opds-catalog;kind=navigation;charset=utf-8"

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
    if not is_external_request(request):
        token = request.cookies.get("ordpresse_session")
        if token and verify_session_token(token, db):
            return raw_key
    verify_api_key(raw_key, db, client_ip=get_client_ip(request))
    return raw_key


def _resolve_reading_books(db: Database, all_books: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Match active reading_progress entries (0% < pct < 98%) to archived books."""
    progress_rows = db.list_reading_progress(limit=200)
    if not progress_rows or not all_books:
        return []

    by_md5 = {str(b.get("md5") or "").strip().lower(): b for b in all_books if b.get("md5")}
    by_norm: dict[str, dict[str, Any]] = {}
    for b in all_books:
        nk = db.normalize_book_key(str(b.get("title") or ""), str(b.get("author") or ""))
        if nk and nk not in by_norm:
            by_norm[nk] = b

    matched: list[dict[str, Any]] = []
    seen_md5s: set[str] = set()
    for p in progress_rows:
        try:
            pct = float(p.get("percentage") or 0.0)
        except (TypeError, ValueError):
            continue
        if pct <= 0.0 or pct >= 98.0:
            continue
        p_md5 = str(p.get("partial_md5") or "").strip().lower()
        p_norm = str(p.get("normalized_key") or "").strip().lower()
        book = by_md5.get(p_md5) or (by_norm.get(p_norm) if p_norm else None)
        if not book:
            continue
        b_md5 = str(book.get("md5") or "").strip().lower()
        if b_md5 in seen_md5s:
            continue
        seen_md5s.add(b_md5)
        entry = dict(book)
        entry["_progress_pct"] = round(pct)
        matched.append(entry)
    return matched


@router.get("/opds")
@router.get("/api/v1/opds")
async def get_opds_catalog_endpoint(request: Request):
    """
    Smart OPDS 1.2 Root Catalog for CrossPoint Reader and KOReader.
    Exposes structured navigation folders + search + the 5 most recent books.
    """
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        books = db.list_downloaded_books()
        articles = db.list_articles(unread_only=False)
        reading_books = _resolve_reading_books(db, books)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_root_feed(
        books,
        base_url=base_url,
        api_key=raw_key,
        reading_books=reading_books,
        articles_count=len(articles),
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/opensearch.xml")
@router.get("/api/v1/opds/opensearch.xml")
async def get_opds_opensearch_endpoint(request: Request):
    """OpenSearch 1.1 descriptor for native OPDS search in KOReader & CrossPoint."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
    base_url = _resolve_safe_base_url(request)
    xml = generate_opensearch_xml(base_url=base_url, api_key=raw_key)
    return Response(
        content=xml,
        media_type="application/opensearchdescription+xml; charset=utf-8",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/opds/search")
async def opds_search_endpoint(
    request: Request,
    q: str = "",
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Search archived books by title, author, filename, or format."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    all_formats = compute_formats_by_key(all_books)
    matched = filter_books_by_query(all_books, q)
    slice_items, cur_page, cur_per_page, total = paginate_items(matched, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)
    title = f'Søgeresultater: "{q.strip()}" ({total})' if q.strip() else f"Søg i biblioteket ({total})"

    feed_xml = generate_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        title=title,
        subtitle=f"{total} fundne bøger i dit Ordpresse bogarkiv",
        feed_id="urn:ordpresse:opds:search",
        self_path="/opds/search",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
        extra_params={"q": q.strip()} if q.strip() else None,
        include_articles_link=False,
        formats_by_key=all_formats,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/recent")
async def opds_recent_endpoint(
    request: Request,
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Paginated archive feed ordered newest first."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    all_formats = compute_formats_by_key(all_books)
    slice_items, cur_page, cur_per_page, total = paginate_items(all_books, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        title=f"Senest tilføjet ({total})",
        subtitle="Alle bøger i arkivet sorteret nyeste først",
        feed_id="urn:ordpresse:opds:recent",
        self_path="/opds/recent",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
        include_articles_link=False,
        formats_by_key=all_formats,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/all")
async def opds_all_alpha_endpoint(
    request: Request,
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Paginated archive feed ordered alphabetically (Danish A-Å) by title."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    all_formats = compute_formats_by_key(all_books)
    sorted_books = sorted(all_books, key=lambda b: danish_sort_key(str(b.get("title") or "")))
    slice_items, cur_page, cur_per_page, total = paginate_items(sorted_books, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        title=f"Alle bøger A-Å ({total})",
        subtitle="Hele bogarkivet sorteret alfabetisk efter titel",
        feed_id="urn:ordpresse:opds:all",
        self_path="/opds/all",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
        include_articles_link=False,
        formats_by_key=all_formats,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/reading")
async def opds_reading_endpoint(
    request: Request,
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Continue reading feed matched from active reading progress."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
        reading = _resolve_reading_books(db, all_books)
    all_formats = compute_formats_by_key(all_books)
    slice_items, cur_page, cur_per_page, total = paginate_items(reading, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        title=f"Fortsæt læsning ({total})",
        subtitle="Bøger i gang på CrossPoint eller KOReader",
        feed_id="urn:ordpresse:opds:reading",
        self_path="/opds/reading",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
        include_articles_link=False,
        formats_by_key=all_formats,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/authors")
async def opds_authors_endpoint(
    request: Request,
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Paginated OPDS navigation feed of authors sorted in Danish A-Å order."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    base_url = _resolve_safe_base_url(request)

    counts: dict[str, int] = {}
    for b in all_books:
        author = normalize_author_name(str(b.get("author") or ""))
        counts[author] = counts.get(author, 0) + 1

    sorted_authors = sorted(counts.items(), key=lambda pair: danish_sort_key(pair[0]))
    slice_pairs, cur_page, cur_per_page, total = paginate_items(sorted_authors, page=page, per_page=per_page)

    nav_entries = [
        {
            "id": f"urn:ordpresse:author:{quote(author, safe='')}",
            "title": f"{author} ({cnt} {'bog' if cnt == 1 else 'bøger'})",
            "summary": f"Vis alle bøger af {author}",
            "href": build_opds_url(base_url, "/opds/author", {"name": author}, raw_key),
            "kind": "acquisition",
        }
        for author, cnt in slice_pairs
    ]

    feed_xml = generate_opds_navigation_feed(
        nav_entries,
        base_url=base_url,
        api_key=raw_key,
        title=f"Forfattere ({total})",
        subtitle="Vælg en forfatter for at se bøger",
        feed_id="urn:ordpresse:opds:authors",
        self_path="/opds/authors",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_NAV_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/author")
async def opds_author_books_endpoint(
    request: Request,
    name: str = "",
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Paginated books by a specific normalized author."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    all_formats = compute_formats_by_key(all_books)
    target = normalize_author_name(name)
    matched = [
        b for b in all_books
        if normalize_author_name(str(b.get("author") or "")) == target
    ]
    matched.sort(key=lambda b: danish_sort_key(str(b.get("title") or "")))
    slice_items, cur_page, cur_per_page, total = paginate_items(matched, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        title=f"{target} ({total})",
        subtitle=f"Bøger af {target} sorteret A-Å",
        feed_id=f"urn:ordpresse:opds:author:{quote(target, safe='')}",
        self_path="/opds/author",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
        extra_params={"name": target},
        include_articles_link=False,
        formats_by_key=all_formats,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/letters")
async def opds_letters_endpoint(request: Request):
    """OPDS navigation feed of non-empty Danish A-Å + '#' initial letter buckets."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    base_url = _resolve_safe_base_url(request)

    counts: dict[str, int] = {}
    for b in all_books:
        bucket = letter_bucket(str(b.get("title") or ""))
        counts[bucket] = counts.get(bucket, 0) + 1

    sorted_buckets = sorted(
        counts.items(),
        key=lambda pair: (1, 0) if pair[0] == "#" else (0, danish_sort_key(pair[0])),
    )
    nav_entries = []
    for bucket, cnt in sorted_buckets:
        slug = "other" if bucket == "#" else bucket
        nav_entries.append({
            "id": f"urn:ordpresse:letter:{slug}",
            "title": f"{bucket} ({cnt} {'bog' if cnt == 1 else 'bøger'})",
            "summary": f"Titler der starter med {bucket}",
            "href": build_opds_url(base_url, f"/opds/letter/{quote(slug, safe='')}", api_key=raw_key),
            "kind": "acquisition",
        })

    feed_xml = generate_opds_navigation_feed(
        nav_entries,
        base_url=base_url,
        api_key=raw_key,
        title="Efter forbogstav (A-Å)",
        subtitle="Spring direkte til bogtitler",
        feed_id="urn:ordpresse:opds:letters",
        self_path="/opds/letters",
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_NAV_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/letter/{letter}")
async def opds_letter_books_endpoint(
    letter: str,
    request: Request,
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Paginated acquisition feed of books whose title starts with the given letter bucket."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    all_formats = compute_formats_by_key(all_books)
    target_bucket = "#" if letter.strip().lower() in ("other", "0-9", "#") else letter.strip().upper()[:1]
    slug = "other" if target_bucket == "#" else target_bucket
    matched = [
        b for b in all_books
        if letter_bucket(str(b.get("title") or "")) == target_bucket
    ]
    matched.sort(key=lambda b: danish_sort_key(str(b.get("title") or "")))
    slice_items, cur_page, cur_per_page, total = paginate_items(matched, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        title=f"Bogstav {target_bucket} ({total})",
        subtitle=f"Bøger der starter med {target_bucket}",
        feed_id=f"urn:ordpresse:opds:letter:{slug}",
        self_path=f"/opds/letter/{quote(slug, safe='')}",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
        include_articles_link=False,
        formats_by_key=all_formats,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/formats")
async def opds_formats_endpoint(request: Request):
    """OPDS navigation feed grouped by file format."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    base_url = _resolve_safe_base_url(request)

    counts: dict[str, int] = {}
    for b in all_books:
        fmt = str(b.get("format") or "epub").strip().lower()
        counts[fmt] = counts.get(fmt, 0) + 1

    nav_entries = [
        {
            "id": f"urn:ordpresse:format:{fmt}",
            "title": f"{fmt.upper()} ({cnt} {'bog' if cnt == 1 else 'bøger'})",
            "summary": f"Vis alle {fmt.upper()}-filer i arkivet",
            "href": build_opds_url(base_url, f"/opds/format/{quote(fmt, safe='')}", api_key=raw_key),
            "kind": "acquisition",
        }
        for fmt, cnt in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]

    feed_xml = generate_opds_navigation_feed(
        nav_entries,
        base_url=base_url,
        api_key=raw_key,
        title="Efter format",
        subtitle="Filtrér bogarkivet efter filformat",
        feed_id="urn:ordpresse:opds:formats",
        self_path="/opds/formats",
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_NAV_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/format/{fmt}")
async def opds_format_books_endpoint(
    fmt: str,
    request: Request,
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Paginated acquisition feed filtered by book format."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        all_books = db.list_downloaded_books()
    all_formats = compute_formats_by_key(all_books)
    target_fmt = fmt.strip().lstrip(".").lower()
    matched = [
        b for b in all_books
        if str(b.get("format") or "epub").strip().lower() == target_fmt
    ]
    slice_items, cur_page, cur_per_page, total = paginate_items(matched, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        title=f"{target_fmt.upper()}-bøger ({total})",
        subtitle=f"Alle {target_fmt.upper()}-filer sorteret nyeste først",
        feed_id=f"urn:ordpresse:opds:format:{quote(target_fmt, safe='')}",
        self_path=f"/opds/format/{quote(target_fmt, safe='')}",
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
        include_articles_link=False,
        formats_by_key=all_formats,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/cover/{md5}")
async def opds_cover_endpoint(md5: str, request: Request):
    """Authenticated OPDS cover thumbnail endpoint for KOReader and CrossPoint."""
    cleaned_md5 = md5.strip().lower()
    if not re.match(r"^[0-9a-f]{32}$", cleaned_md5):
        raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

    with Database() as db:
        _authorize_opds_request(request, db)

        from ordpresse.web.routers.books import load_or_fetch_book_cover_jpeg

        jpeg = await load_or_fetch_book_cover_jpeg(cleaned_md5, db)
    if not jpeg:
        raise HTTPException(status_code=404, detail="Ingen forside fundet.")
    return Response(
        content=jpeg,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=604800"},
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

    with Database() as db:
        _authorize_opds_request(request, db)
        book = db.get_downloaded_book(cleaned_md5)

    books_dir = get_books_dir()
    if book:
        file_path = safe_resolve_under(books_dir, str(book.get("filename") or ""))
        if file_path is not None and file_path.is_file():
            fmt = str(book.get("format") or Path(file_path.name).suffix.lstrip(".") or "epub").lower()
            dl_mime = {
                "epub": "application/epub+zip",
                "pdf": "application/pdf",
                "cbz": "application/vnd.comicbook+zip",
                "cbr": "application/vnd.comicbook-rar",
            }.get(fmt, "application/octet-stream")
            return FileResponse(
                file_path,
                media_type=dl_mime,
                filename=file_path.name,
                headers={
                    "X-MD5": cleaned_md5,
                    "Accept-Ranges": "bytes",
                    "Content-Disposition": f'attachment; filename="{file_path.name}"',
                },
            )

    # Fallback: if not yet cached, resolve ticket and download with per-hop SSRF validation & size cap
    ticket = await mirror_prober.resolve_download_ticket(cleaned_md5)
    if ticket.get("status") != "ok" or not ticket.get("download_url"):
        raise HTTPException(status_code=404, detail="Bogen blev ikke fundet i arkivet eller på aktive spejle.")

    from ordpresse.services.mirror_prober import BROWSER_UA

    raw_fn = str(book["filename"]) if book and book.get("filename") else f"{cleaned_md5}.epub"
    target_path = safe_resolve_under(books_dir, raw_fn)
    if target_path is None:
        raise HTTPException(status_code=400, detail="Ugyldigt filnavn.")
    fn = target_path.name
    tmp_path = books_dir / f".{fn}.{uuid.uuid4().hex[:8]}.tmp"

    async with httpx.AsyncClient(
        verify=True,
        headers={"User-Agent": BROWSER_UA},
        follow_redirects=False,
        timeout=httpx.Timeout(120.0, connect=15.0),
    ) as client:
        stream_cm = None
        stream_exc: tuple[Any, Any, Any] = (None, None, None)
        try:
            try:
                stream_cm, r = await safe_httpx_open_stream(client, ticket["download_url"])
            except SSRFError as exc:
                raise HTTPException(status_code=502, detail="Spejlets download-URL blev afvist af sikkerhedspolitik.") from exc
            if r.status_code != 200:
                raise HTTPException(status_code=502, detail="Fejl ved hentning af bog fra spejl.")
            raw_cl = str((getattr(r, "headers", None) or {}).get("content-length") or "").strip()
            expected_cl = int(raw_cl) if raw_cl.isdigit() and int(raw_cl) > 0 else 0
            if expected_cl > MAX_OPDS_DOWNLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Downloadet bog overstiger den maksimale størrelse (100 MB).")
            total_bytes = 0
            with tmp_path.open("wb") as fp:
                async for chunk in r.aiter_bytes(chunk_size=65536):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_OPDS_DOWNLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="Downloadet bog overstiger den maksimale størrelse (100 MB).")
                    fp.write(chunk)
            if total_bytes <= 1000 or (expected_cl > 0 and total_bytes < expected_cl):
                tmp_path.unlink(missing_ok=True)
                raise HTTPException(status_code=502, detail="Fejl ved hentning af bog fra spejl.")
            os.replace(tmp_path, target_path)
        except BaseException as exc:
            stream_exc = (type(exc), exc, exc.__traceback__)
            tmp_path.unlink(missing_ok=True)
            raise
        finally:
            if stream_cm is not None:
                await stream_cm.__aexit__(*stream_exc)

    with Database() as save_db:
        save_db.save_downloaded_book(
            md5=cleaned_md5,
            title=book["title"] if book else fn[:-5],
            author=book["author"] if book else "Ukendt",
            filename=fn,
            size_bytes=total_bytes,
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


@router.get("/opds/articles")
@router.get("/api/v1/opds/articles")
async def get_opds_articles_endpoint(
    request: Request,
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
):
    """Paginated OPDS 1.2 Acquisition Feed for Web-to-EPUB 'Læs Senere' articles."""
    with Database() as db:
        raw_key = _authorize_opds_request(request, db)
        articles = db.list_articles(unread_only=False)
    slice_items, cur_page, cur_per_page, total = paginate_items(articles, page=page, per_page=per_page)
    base_url = _resolve_safe_base_url(request)

    feed_xml = generate_articles_opds_feed(
        slice_items,
        base_url=base_url,
        api_key=raw_key,
        page=cur_page,
        per_page=cur_per_page,
        total_count=total,
    )
    return Response(
        content=feed_xml,
        media_type=_OPDS_MEDIA_TYPE,
        headers={"Cache-Control": "private, no-cache"},
    )


@router.get("/opds/articles/download/{md5}")
async def opds_download_article_endpoint(md5: str, request: Request):
    """Direct authenticated EPUB download endpoint for saved Web-to-EPUB articles."""
    cleaned_md5 = md5.strip().lower()
    if not re.match(r"^[0-9a-fA-F]{32}$", cleaned_md5):
        raise HTTPException(status_code=400, detail="Ugyldigt MD5-hash.")

    with Database() as db:
        _authorize_opds_request(request, db)
        article = db.get_article(cleaned_md5)
    if not article:
        raise HTTPException(status_code=404, detail="Artiklen blev ikke fundet.")

    file_path = safe_resolve_under(get_articles_dir(), str(article.get("filename") or ""))
    if file_path is None or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Artikel-filen mangler på disken.")

    return FileResponse(
        file_path,
        media_type="application/epub+zip",
        filename=file_path.name,
        headers={
            "X-MD5": cleaned_md5,
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'attachment; filename="{file_path.name}"',
        },
    )
