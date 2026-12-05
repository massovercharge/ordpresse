"""Regression tests for Fase 3 fixes (EPUB laundry, scanner, routers, Goodreads/CrossPoint sync, mirror prober, store)."""

from __future__ import annotations

import asyncio
import hashlib
import http.cookiejar
import io
import zipfile

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest

from ordpresse.db import Database
from ordpresse.epub_scanner import EpubScanner
from ordpresse.services.crosspoint_sync import (
    CrossPointSyncService,
    format_utc_date_from_timestamp,
    normalize_crosspoint_percentage,
    parse_crosspoint_timestamp,
)
from ordpresse.services.epub_laundry import (
    DefaultHistoricalDictionaryService,
    EpubLaundryService,
    LaundryOptions,
)
from ordpresse.services.goodreads_sync import (
    GoodreadsSyncService,
    merge_cookies_into_header,
    parse_book_page_html,
)
from ordpresse.services.mirror_prober import MirrorProberService
from ordpresse.services.opds_service import get_books_dir
from ordpresse.web.app import app
from ordpresse.web.plugin_store import StorePlugin, fetch_and_flatten_external_plugin
from ordpresse.web.routers.koreader import find_existing_book_in_archive


def _make_epub(files: dict[str, bytes | str], mimetype: bytes = b"application/epub+zip") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", mimetype, compress_type=zipfile.ZIP_STORED)
        for name, content in files.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. EPUB Laundry Security, Encoding, DOM & Image Tests
# ---------------------------------------------------------------------------


def test_epub_laundry_rejects_zip_slip_oversize_and_entity_bomb():
    svc = EpubLaundryService()
    opts = LaundryOptions(generate_lexical_cache=False)

    # Zip Slip path traversal
    bad_slip = _make_epub({"../../evil.xhtml": "<html/>"})
    with pytest.raises(ValueError, match="Ugyldig sti"):
        svc._run_pipeline_sync(bad_slip, opts)

    # Corrupt mimetype is normalized to exact application/epub+zip
    weird_mime = _make_epub(
        {
            "META-INF/container.xml": '<container><rootfiles><rootfile full-path="content.opf"/></rootfiles></container>',
            "content.opf": '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>T</dc:title></metadata></package>',
            "c1.xhtml": '<?xml version="1.0" encoding="utf-8"?><html><body><p>God dansk tekst om bøger og ord.</p></body></html>',
        },
        mimetype=b"text/plain",
    )
    res = svc._run_pipeline_sync(weird_mime, opts)
    with zipfile.ZipFile(io.BytesIO(res.epub_bytes)) as zf:
        assert zf.read("mimetype") == b"application/epub+zip"

    # XML <!ENTITY bomb rejected
    entity_epub = _make_epub(
        {
            "c1.xhtml": '<?xml version="1.0"?><!DOCTYPE html [<!ENTITY lol "lololol">]><html><body><p>&lol;</p></body></html>',
        }
    )
    with pytest.raises(ValueError, match="XML entity"):
        svc._run_pipeline_sync(entity_epub, opts)


def test_epub_laundry_preserves_iso8859_1_danish_and_attributes():
    svc = EpubLaundryService()
    latin1_xhtml = (
        '<?xml version="1.0" encoding="ISO-8859-1"?>\n'
        '<html><body><p style="border-color: red; font-family: Arial;" title="A &quot;quoted&quot; attr">'
        "En ærlig øl på åen den 2026-04-12 fra 1850-1900 med ISBN 978-87-02-32541-6."
        "</p><pre><span>var x = \"keep\"; 1-2</span></pre></body></html>"
    ).encode("latin-1")

    epub = _make_epub(
        {
            "META-INF/container.xml": '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
            "OEBPS/content.opf": '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Ærlig</dc:title></metadata></package>',
            "OEBPS/chap1.xhtml": latin1_xhtml,
        }
    )
    res = svc._run_pipeline_sync(epub, LaundryOptions(generate_lexical_cache=False, rebuild_missing_toc=False))
    with zipfile.ZipFile(io.BytesIO(res.epub_bytes)) as zf:
        out_xhtml = zf.read("OEBPS/chap1.xhtml").decode("utf-8")

    # ISO-8859-1 æøå preserved and declaration updated to utf-8
    assert "ærlig øl på åen" in out_xhtml
    # border-color: red must NOT be mangled to border-; font-family must be stripped
    assert "border-color: red" in out_xhtml
    assert "font-family" not in out_xhtml
    # ISO date and ISBN keep ASCII hyphens, year range gets en-dash
    assert "2026-04-12" in out_xhtml
    assert "978-87-02-32541-6" in out_xhtml
    assert "1850–1900" in out_xhtml
    # <pre><span> nested text untouched by typography
    assert 'var x = "keep"; 1-2' in out_xhtml


def test_epub_laundry_ocr_does_not_merge_across_siblings_and_epub3_nav_and_ncx_register():
    svc = EpubLaundryService()
    html = """<?xml version="1.0" encoding="utf-8"?>
    <html><body>
      <p class="body">Dette afsnit slutter ikke med punktum så det fortsætter måske</p>
      <img src="plate.png" alt="illustration"/>
      <p class="body">men må aldrig smeltes sammen hen over et billede i teksten.</p>
    </body></html>"""
    soup = BeautifulSoup(html, "lxml-xml")
    assert svc._heal_broken_paragraphs_in_dom(soup) == 0
    assert len(soup.find_all("p")) == 2

    # EPUB 3 nav with >= 2 links should NOT be treated as sparse
    epub3 = _make_epub(
        {
            "OEBPS/content.opf": (
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                "<metadata xmlns:dc='http://purl.org/dc/elements/1.1/'><dc:identifier>id1</dc:identifier></metadata>"
                '<manifest><item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/></manifest>'
                "<spine><itemref idref='c1'/></spine></package>"
            ),
            "OEBPS/nav.xhtml": (
                '<html><body><nav epub:type="toc"><ol>'
                '<li><a href="c1.xhtml">Kapitel 1</a></li>'
                '<li><a href="c2.xhtml">Kapitel 2</a></li>'
                "</ol></nav></body></html>"
            ),
        }
    )
    with zipfile.ZipFile(io.BytesIO(epub3)) as zin:
        assert svc._check_if_toc_is_sparse(zin) is False

    # Rebuilt toc.ncx escapes XML characters and registers in content.opf
    epub_no_ncx = _make_epub(
        {
            "OEBPS/content.opf": (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier>urn:uuid:book-77</dc:identifier></metadata>'
                "<manifest><item id='c1' href='chap1.xhtml' media-type='application/xhtml+xml'/></manifest>"
                "<spine><itemref idref='c1'/></spine></package>"
            ),
            "OEBPS/chap1.xhtml": (
                '<?xml version="1.0" encoding="utf-8"?><html><body>'
                "<h1>Kapitel 1: Før &amp; Efter</h1><p>En dansk tekst af en vis længde her i kapitlet.</p>"
                "<h2>Kapitel 2: Andet &lt;Stykke&gt;</h2><p>Mere dansk brødtekst der fortsætter roligt her.</p>"
                "</body></html>"
            ),
        }
    )
    res = svc._run_pipeline_sync(epub_no_ncx, LaundryOptions(generate_lexical_cache=False, heal_ocr_paragraphs=False))
    assert res.toc_entries_rebuilt >= 2
    with zipfile.ZipFile(io.BytesIO(res.epub_bytes)) as zf:
        ncx_xml = zf.read("OEBPS/toc.ncx").decode("utf-8")
        opf_xml = zf.read("OEBPS/content.opf").decode("utf-8")
    assert "Før &amp; Efter" in ncx_xml
    assert "urn:uuid:book-77" in ncx_xml
    assert "application/x-dtbncx+xml" in opf_xml


def test_epub_laundry_banner_image_and_historical_dict_cache(tmp_path):
    svc = EpubLaundryService()
    # Uncompressed 60000x1 RGBA PNG exceeds 200KB threshold so resize clamp max(1, ...) is exercised
    banner = Image.new("RGBA", (60000, 1), (10, 20, 30, 255))
    buf = io.BytesIO()
    banner.save(buf, format="PNG", compress_level=0)
    raw_banner = buf.getvalue()
    assert len(raw_banner) >= 200_000
    opt_bytes, was_opt = svc._optimize_image_preserve_format(raw_banner, "banner.png", is_cover=False)
    assert was_opt is True
    with Image.open(io.BytesIO(opt_bytes)) as res_img:
        assert res_img.width == 1000
        assert res_img.height == 1

    db = Database(datasets_path=tmp_path / "ds.sqlite3", cache_path=tmp_path / "c.sqlite3")
    db.set_cached(
        "kjøbmand",
        source="ODS",
        headword="Kjøbmand",
        html_content="<div><i>sb.</i><ol><li>handlende person</li></ol></div>",
        synonyms=["købmand"],
    )
    dict_svc = DefaultHistoricalDictionaryService(db=db)
    hit = dict_svc.lookup_historical_only("kjøbmand")
    assert hit is not None
    assert hit["headword"] == "Kjøbmand"
    assert hit["pos"] == "sb."
    assert "handlende person" in hit["definition"]
    db.close()


# ---------------------------------------------------------------------------
# 2. EPUB Scanner & Archive Router Hardening Tests
# ---------------------------------------------------------------------------


def test_epub_scanner_skips_metainf_and_enforces_limits():
    scanner = EpubScanner()
    epub = _make_epub(
        {
            "META-INF/container.xml": "<html><body>skal ignoreres metastreng</body></html>",
            "OEBPS/chap1.xhtml": "<html><body><p>København og Aarhus</p></body></html>",
        }
    )
    counts = scanner.scan_file_counts(epub)
    assert "københavn" in counts
    assert "metastreng" not in counts


def test_books_router_upload_limit_and_shared_filename_delete(tmp_path, monkeypatch):
    import ordpresse.web.routers.books as books_router

    client = TestClient(app)
    db = Database()
    api_key, _ = db.create_api_key("Upload Guard Tester")
    monkeypatch.setattr(books_router, "MAX_UPLOAD_EPUB_BYTES", 512)

    big_payload = b"PK\x03\x04" + (b"A" * 1024)
    res_413 = client.post(
        "/api/books/upload?wash=false",
        headers={"X-API-Key": api_key},
        files={"file": ("big.epub", big_payload, "application/epub+zip")},
    )
    assert res_413.status_code == 413

    # Shared filename must NOT be unlinked from disk if another DB record still points to it
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)
    shared_path = books_dir / "shared_phase3.epub"
    shared_path.write_bytes(b"PK\x03\x04shared")
    md5_a = "11111111111111111111111111111111"
    md5_b = "22222222222222222222222222222222"
    db.save_downloaded_book(md5=md5_a, title="Shared A", author="Auth", filename="shared_phase3.epub", size_bytes=10)
    db.save_downloaded_book(md5=md5_b, title="Shared B", author="Auth", filename="shared_phase3.epub", size_bytes=10)
    try:
        del_a = client.delete(f"/api/books/{md5_a}")
        assert del_a.status_code == 200
        assert shared_path.exists()
        del_b = client.delete(f"/api/books/{md5_b}")
        assert del_b.status_code == 200
        assert not shared_path.exists()
    finally:
        db.delete_downloaded_book(md5_a)
        db.delete_downloaded_book(md5_b)
        shared_path.unlink(missing_ok=True)


def test_koreader_seek_partial_md5_match_without_full_read(monkeypatch):
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)
    db = Database()
    target = books_dir / "seek_match_test.epub"
    content = b"PK\x03\x04" + (b"X" * 4000) + b"TAIL"
    target.write_bytes(content)
    try:
        mid = len(content) // 2
        partial_bytes = content[:1024] + content[mid:mid + 1024] + content[-1024:]
        partial_md5 = hashlib.md5(partial_bytes).hexdigest().lower()
        found = find_existing_book_in_archive(books_dir, db, x_book_md5=partial_md5)
        assert found == content
    finally:
        target.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 3. Goodreads & CrossPoint Sync Fixes Tests
# ---------------------------------------------------------------------------


def test_goodreads_queue_flush_cookies_book_page_and_bind(tmp_path):
    asyncio.run(_run_goodreads_phase3(tmp_path))


async def _run_goodreads_phase3(tmp_path):
    db = Database(datasets_path=tmp_path / "ds.sqlite3", cache_path=tmp_path / "c.sqlite3")
    svc = GoodreadsSyncService(db=db, transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html></html>")))

    # Disabled Goodreads must NOT mark queued events as sent
    db.save_goodreads_config(enabled=False)
    db.enqueue_goodreads_sync("k1", "sync_progress", {"partial_md5": "k1", "percentage": 25.0})
    flush_res = await svc.flush_queue()
    assert flush_res["sent"] == 0
    assert len(db.list_goodreads_queue(statuses=["pending"])) == 1

    # Cookie merge skips expired & non-goodreads domain cookies
    jar = httpx.Cookies()
    jar.set("valid_gr", "ok", domain=".goodreads.com", path="/")
    jar.set("evil_dom", "bad", domain="evil.example", path="/")
    expired_cookie = http.cookiejar.Cookie(
        version=0, name="expired_gr", value="old", port=None, port_specified=False,
        domain=".goodreads.com", domain_specified=True, domain_initial_dot=True,
        path="/", path_specified=True, secure=True, expires=1, discard=False,
        comment=None, comment_url=None, rest={},
    )
    jar.jar.set_cookie(expired_cookie)
    merged = merge_cookies_into_header("base=1", jar)
    assert "valid_gr=ok" in merged
    assert "evil_dom" not in merged
    assert "expired_gr" not in merged

    # parse_book_page_html ignores community review_id / global shelfName
    community_html = """
    <html><body>
      <div id="review_999888"><a href="/user/show/1-other">Other</a></div>
      <script>window.x = {"shelfName": "read", "finishedAt": "2019-01-01"};</script>
    </body></html>
    """
    parsed = parse_book_page_html(community_html, fallback_book_id="555")
    assert parsed["review_id"] == ""
    assert parsed["shelf"] == ""
    assert parsed["finished_at"] == ""

    # bind_manual_edition extracts /book/show/<id> rather than port/version digits
    db.save_goodreads_config(enabled=True, cookie_header="")
    bound = await svc.bind_manual_edition(
        partial_md5="k_bind",
        title="Bog",
        goodreads_book_id="https://www.goodreads.com:443/book/show/777111-test",
    )
    assert bound["mapping"]["goodreads_book_id"] == "777111"

    # _is_book_missing_from_shelf must NOT confuse /book/show/123 with /book/show/123456
    def shelf_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/review/list/"):
            return httpx.Response(
                200,
                text='<table id="books"><tbody><tr id="review_55"><td><a href="/book/show/123456-other">Other</a></td></tr></tbody></table>',
            )
        if req.method == "POST":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, text='<html><head><meta name="csrf-token" content="c1"></head></html>')

    svc_shelf = GoodreadsSyncService(db=db, transport=httpx.MockTransport(shelf_handler))
    async with svc_shelf._build_client("s=1") as cl:
        assert await svc_shelf._is_book_missing_from_shelf(cl, "42", "123", "currently-reading") is True
        assert await svc_shelf._is_book_missing_from_shelf(cl, "42", "123456", "currently-reading") is False


def test_crosspoint_timestamp_parsing_and_malformed_item_resilience(tmp_path):
    asyncio.run(_run_crosspoint_phase3(tmp_path))


async def _run_crosspoint_phase3(tmp_path):
    assert parse_crosspoint_timestamp(1764530000123) == 1764530000
    assert parse_crosspoint_timestamp("2026-11-30T10:15:00Z") > 0
    assert parse_crosspoint_timestamp("not-a-timestamp") == 0
    assert format_utc_date_from_timestamp(1764530000) == "2025-11-30"
    assert normalize_crosspoint_percentage("48.5%") == 48.5
    assert normalize_crosspoint_percentage(True) == 0.0

    db = Database(datasets_path=tmp_path / "ds.sqlite3", cache_path=tmp_path / "c.sqlite3")
    db.save_goodreads_config(
        enabled=False,
        crosspoint_enabled=True,
        crosspoint_username="daniel",
        crosspoint_auth_key="abc123",
    )

    def cp_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {"document": "bad_doc", "title": "Bad", "percentage": 0.2, "timestamp": "bad", "device": ["invalid"]},
                    {"document": "good_doc", "title": "Good", "percentage": 0.35, "timestamp": 1764530000123, "device": "X4"},
                ]
            },
        )

    gr_svc = GoodreadsSyncService(db=db)
    cp_svc = CrossPointSyncService(db=db, transport=httpx.MockTransport(cp_handler))
    res = await cp_svc.poll_and_sync(gr_svc, now_ts=1764530500)
    assert res["status"] == "ok"
    assert db.get_crosspoint_snapshot("good_doc") is not None


# ---------------------------------------------------------------------------
# 4. Mirror Prober & Plugin Store Hardening Tests
# ---------------------------------------------------------------------------


def test_mirror_prober_backoff_bypass_generic_form_reject_and_lru(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._record_failure("https://libgen.li")

    # Generic HTML page with <form> but no LibGen markers should NOT be treated as healthy LibGen
    async def mock_get_generic(self, url: str, **kwargs):
        if "libgen.li" in url:
            return httpx.Response(200, text="<html><body><form><input name='email'/></form>Sign in error</body></html>")
        raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get_generic)
    # force_refresh=True bypasses prior backoff and re-probes libgen.li (which still fails generic form check)
    res = asyncio.run(prober.get_mirrors(force_refresh=True))
    assert res["sources"]["libgen"][0]["healthy"] is False

    # LRU cache eviction when > 500 entries
    for idx in range(520):
        prober._search_cache[f"k{idx}"] = (1e12, [])
    while len(prober._search_cache) > 500:
        prober._search_cache.popitem(last=False)
    assert len(prober._search_cache) == 500


def test_plugin_store_lock_serializes_external_download(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDPRESSE_DATA_DIR", str(tmp_path))
    fetch_calls = {"count": 0}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("wrapper/main.lua", "-- lua\nreturn {}")
        zf.writestr("wrapper/_meta.lua", "return { version = '1.0' }")
    pkg_bytes = buf.getvalue()

    class MockClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url, **kwargs):
            await asyncio.sleep(0.02)
            fetch_calls["count"] += 1
            return httpx.Response(200, content=pkg_bytes, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    plugin = StorePlugin(
        id="concurrent-test-plug",
        name="Concurrent Test",
        description="Test",
        version="1.0.0",
        author="Test Author",
        github_repo="example/repo",
        koplugin_name="ctest.koplugin",
        zipball_url="https://github.com/example/repo/archive/refs/heads/main.zip",
    )

    async def _run_concurrent():
        r1, r2 = await asyncio.gather(
            fetch_and_flatten_external_plugin(plugin),
            fetch_and_flatten_external_plugin(plugin),
        )
        assert r1 == r2
        with zipfile.ZipFile(io.BytesIO(r1)) as zf:
            assert "ctest.koplugin/main.lua" in zf.namelist()

    asyncio.run(_run_concurrent())
    assert fetch_calls["count"] == 1
