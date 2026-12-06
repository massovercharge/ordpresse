import asyncio
import importlib.util
import io
from pathlib import Path
import time

import httpx
from PIL import Image
from starlette.testclient import TestClient

from ordpresse.db import Database
from ordpresse.services.metadata_enrichment import (
    BookMetadataEnricher,
    _is_allowed_cover_url,
    build_norm_key,
    clean_book_author,
    clean_book_title,
    extract_isbn_from_text,
    normalize_pages,
)
from ordpresse.services.mirror_prober import MirrorProberService
from ordpresse.web.app import app


def test_metadata_normalization_helpers():
    assert clean_book_title("Lykke-Per [EPUB] (Danish Edition)") == "Lykke-Per"
    assert clean_book_author("Pontoppidan, Henrik (Author)") == "Henrik Pontoppidan"
    assert clean_book_author("Unknown Author") == ""
    assert build_norm_key("Lykke-Per [EPUB]", "Pontoppidan, Henrik") == "lykke per::henrik pontoppidan"
    assert normalize_pages("342 [348]") == 342
    assert normalize_pages("0") == 0
    assert normalize_pages("N/A") == 0
    assert extract_isbn_from_text("ISBN 978-0-525-95498-9 (hardcover)") == "9780525954989"
    # Valid ISBN-10 converts to ISBN-13
    assert extract_isbn_from_text("ISBN 0-306-40615-2") == "9780306406157"


def test_libgen_table_parses_series_isbn_and_zero_pages(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {"libgen": [{"url": "https://libgen.li", "latency_ms": 25, "healthy": True}], "annas": []},
        "flat_mirrors": {"libgen": ["https://libgen.li"], "annas": []},
    }
    prober._last_updated = 9999999999

    sample_html = """
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Publisher</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><b><a href="series.php?id=123">Kingsbridge</a> №3</b><br/><a href="edition.php?id=456">A Column of Fire<i></i></a><br/><font size="1">978-0-525-95498-9</font></td>
        <td>Follett, Ken(Author)</td>
        <td>Macmillan</td>
        <td>2017</td>
        <td>English</td>
        <td>0</td>
        <td>3 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=0123456789abcdef0123456789abcdef">get</a></td>
      </tr>
    </table>
    """

    async def mock_get(self, url: str, **kwargs):
        return httpx.Response(200, text=sample_html)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober.search_books("a column of fire", category="fiction"))
    assert res["count"] == 1
    hit = res["results"][0]
    assert hit["title"] == "A Column of Fire"
    assert hit["series"] == "Kingsbridge №3"
    assert hit["isbn"] == "9780525954989"
    assert hit["pages"] == ""
    assert hit["publisher"] == "Macmillan"
    assert hit["lang"] == "English"


def test_db_book_metadata_cache_crud_batch_and_expiry():
    db = Database()
    md5_a = "11111111111111111111111111111111"
    md5_b = "22222222222222222222222222222222"

    db.save_cached_book_metadata(
        cache_key=md5_a,
        metadata={"pages": 412, "pages_estimated": True, "description": "A classic novel."},
        md5=md5_a,
        isbn13="9780141439518",
        norm_key="pride and prejudice::jane austen",
        sources=["google_books"],
        ttl_seconds=3600,
    )
    # Expired entry
    with db._write_lock:
        with db.cache_conn as conn:
            conn.execute(
                """
                INSERT INTO book_metadata_cache (cache_key, md5, isbn13, norm_key, payload_json, sources_json, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (md5_b, md5_b, "", "expired::book", '{"pages": 99}', '["open_library"]', 100, int(time.time()) - 10),
            )

    hit = db.get_cached_book_metadata(md5=md5_a)
    assert hit is not None
    assert hit["metadata"]["pages"] == 412
    assert hit["sources"] == ["google_books"]

    assert db.get_cached_book_metadata(isbn13="9780141439518") is not None
    assert db.get_cached_book_metadata(norm_key="pride and prejudice::jane austen") is not None
    assert db.get_cached_book_metadata(md5=md5_b) is None

    batch = db.get_cached_book_metadata_batch(
        md5s=[md5_a, md5_b],
        isbn13s=["9780141439518"],
        norm_keys=["expired::book"],
    )
    assert f"md5:{md5_a}" in batch
    assert "isbn:9780141439518" in batch
    assert f"md5:{md5_b}" not in batch
    assert db.get_cached_book_metadata_batch([], [], []) == {}


def test_enricher_google_books_scoring_study_guide_rejection_and_cache(monkeypatch):
    calls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        calls.append(url)
        if "googleapis.com/books/v1/volumes" in url:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "volumeInfo": {
                                "title": "Study Guide: Frankenstein",
                                "authors": ["SparkNotes"],
                                "pageCount": 64,
                                "description": "A short summary and analysis.",
                            }
                        },
                        {
                            "volumeInfo": {
                                "title": "Frankenstein",
                                "authors": ["Mary Shelley"],
                                "pageCount": 280,
                                "publisher": "Penguin Classics",
                                "publishedDate": "2003-01-01",
                                "language": "en",
                                "description": "<p>Victor Frankenstein creates a creature.</p>",
                                "averageRating": 4.3,
                                "ratingsCount": 1420,
                                "categories": ["Fiction", "Gothic"],
                                "industryIdentifiers": [
                                    {"type": "ISBN_13", "identifier": "9780141439471"}
                                ],
                                "imageLinks": {
                                    "thumbnail": "http://books.google.com/books/content?id=abc&printsec=frontcover"
                                },
                            }
                        },
                    ]
                },
            )
        if "openlibrary.org" in url:
            return httpx.Response(200, json={"docs": []})
        return httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher(timeout=2.0)
    md5 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    res = asyncio.run(
        enricher.enrich_book(
            md5=md5,
            title="Frankenstein [EPUB]",
            author="Shelley, Mary",
            db=db,
        )
    )
    assert res["status"] == "ok"
    assert res["cached"] is False
    assert res["enriched"] is True
    assert "google_books" in res["sources"]
    meta = res["metadata"]
    assert meta["pages"] == 280
    assert meta["pages_estimated"] is True
    assert meta["publisher"] == "Penguin Classics"
    assert meta["year"] == "2003"
    assert meta["isbn"] == "9780141439471"
    assert meta["description"] == "Victor Frankenstein creates a creature."
    assert meta["rating"] == "4.3/5 (1420)"
    assert meta["subjects"] == ["Fiction", "Gothic"]
    assert meta["cover"].startswith("https://books.google.com/")

    # Second call must hit SQLite cache with 0 HTTP calls
    calls.clear()
    res_cached = asyncio.run(
        enricher.enrich_book(
            md5=md5,
            title="Frankenstein [EPUB]",
            author="Shelley, Mary",
            db=db,
        )
    )
    assert calls == []
    assert res_cached["cached"] is True
    assert res_cached["metadata"]["pages"] == 280

    # force_refresh=True bypasses cache and performs HTTP calls again
    res_refreshed = asyncio.run(
        enricher.enrich_book(
            md5=md5,
            title="Frankenstein [EPUB]",
            author="Shelley, Mary",
            force_refresh=True,
            db=db,
        )
    )
    assert len(calls) >= 2
    assert res_refreshed["cached"] is False


def test_enricher_falls_back_to_open_library_and_preserves_existing_pages(monkeypatch):
    async def mock_get(self, url: str, **kwargs):
        if "googleapis.com" in url:
            return httpx.Response(503, text="Service Unavailable")
        if "openlibrary.org/isbn/9780140449136.json" in url:
            return httpx.Response(
                200,
                json={
                    "number_of_pages": 432,
                    "publishers": ["Penguin Books"],
                    "publish_date": "2002",
                    "covers": [12345],
                    "works": [{"key": "/works/OL66554W"}],
                },
            )
        if "openlibrary.org/search.json" in url:
            return httpx.Response(
                200,
                json={
                    "docs": [
                        {
                            "title": "Crime and Punishment",
                            "author_name": ["Fyodor Dostoevsky"],
                            "isbn": ["9780140449136"],
                            "number_of_pages_median": 398,
                            "ratings_average": 4.5,
                            "ratings_count": 900,
                            "subject": ["Classics", "Psychological fiction"],
                        }
                    ]
                },
            )
        if "openlibrary.org/works/OL66554W.json" in url:
            return httpx.Response(
                200,
                json={"description": {"value": "Raskolnikov struggles with guilt."}},
            )
        return httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher(timeout=2.0)
    res = asyncio.run(
        enricher.enrich_book(
            md5="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            title="Crime and Punishment",
            author="Fyodor Dostoevsky",
            isbn="9780140449136",
            pages=410,
            db=db,
        )
    )
    assert res["enriched"] is True
    assert "open_library" in res["sources"]
    meta = res["metadata"]
    # Existing Libgen page count is preserved with pages_estimated=False
    assert meta["pages"] == 410
    assert meta["pages_estimated"] is False
    assert meta["description"] == "Raskolnikov struggles with guilt."
    assert meta["publisher"] == "Penguin Books"
    assert meta["cover"] == "https://covers.openlibrary.org/b/id/12345-M.jpg"
    assert meta["subjects"] == ["Classics", "Psychological fiction"]


def test_mirror_prober_search_applies_zero_network_cache_overlay(monkeypatch):
    db = Database()
    md5 = "cccccccccccccccccccccccccccccccc"
    db.save_cached_book_metadata(
        cache_key=md5,
        metadata={
            "pages": 325,
            "pages_estimated": True,
            "description": "Cached summary",
            "rating": "4.1/5 (55)",
        },
        md5=md5,
        norm_key="dracula::bram stoker",
        sources=["google_books"],
    )

    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {"libgen": [{"url": "https://libgen.li", "latency_ms": 20, "healthy": True}], "annas": []},
        "flat_mirrors": {"libgen": ["https://libgen.li"], "annas": []},
    }
    prober._last_updated = 9999999999

    sample_html = f"""
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Publisher</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><a href="edition.php?id=10">Dracula</a></td>
        <td>Bram Stoker</td>
        <td></td>
        <td>1897</td>
        <td>English</td>
        <td>0</td>
        <td>900 KB</td>
        <td>epub</td>
        <td><a href="ads.php?md5={md5}">get</a></td>
      </tr>
    </table>
    """

    requested_urls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        requested_urls.append(url)
        return httpx.Response(200, text=sample_html)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober.search_books("Dracula", category="fiction"))
    assert res["count"] == 1
    hit = res["results"][0]
    assert hit["pages"] == 325
    assert hit["pages_estimated"] is True
    assert hit["description"] == "Cached summary"
    assert hit["rating"] == "4.1/5 (55)"
    assert hit["enriched"] is True
    assert all("googleapis.com" not in u and "openlibrary.org" not in u for u in requested_urls)


def test_api_annas_enrich_and_store_book_details_endpoints(monkeypatch):
    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Enrich Tester")

    async def mock_enrich(self, **kwargs):
        return {
            "status": "ok",
            "cached": False,
            "enriched": True,
            "sources": ["google_books"],
            "metadata": {
                "md5": kwargs.get("md5", ""),
                "title": kwargs.get("title", ""),
                "author": kwargs.get("author", ""),
                "pages": 512,
                "pages_estimated": True,
                "description": "Enriched synopsis",
                "isbn": "9780141439518",
            },
        }

    monkeypatch.setattr(BookMetadataEnricher, "enrich_book", mock_enrich)

    r1 = client.get(
        "/api/v1/koreader/lookup?action=annas_enrich&md5=dddddddddddddddddddddddddddddddd&title=Dune&author=Frank%20Herbert",
        headers={"X-API-Key": raw_key},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "ok"
    assert d1["enriched"] is True
    assert d1["metadata"]["pages"] == 512
    assert d1["metadata"]["description"] == "Enriched synopsis"

    r2 = client.get(
        "/api/v1/store/book-details?md5=dddddddddddddddddddddddddddddddd&title=Dune&author=Frank%20Herbert"
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["status"] == "ok"
    assert d2["metadata"]["isbn"] == "9780141439518"


def test_luajit21_annas_fetch_metadata_parsing_and_ui_details(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "test_lua_vm_v160", Path(__file__).parent / "test_lua_vm_v160.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    env = mod.KOReaderTestEnv(tmp_path)
    lua = env.lua
    lua.execute(
        r"""
        package.path = "src/ordpresse/vendor/annas-fetch.koplugin/?.lua;src/ordpresse/vendor/annas-fetch.koplugin/annas/?.lua;" .. package.path
        local Scraper = dofile("src/ordpresse/vendor/annas-fetch.koplugin/src/scraper.lua")

        local sample_html = [[
        <table id="tablelibgen">
          <tr>
            <td><b><a href="series.php?id=1">Kingsbridge</a></b><br/><a href="edition.php?id=2">A Column of Fire</a><br/><font size="1">978-0-525-95498-9</font></td>
            <td>Follett, Ken (Author)</td>
            <td>Macmillan</td>
            <td>2017</td>
            <td>English</td>
            <td>741</td>
            <td>3 MB</td>
            <td>epub</td>
            <td><a href="ads.php?md5=0123456789abcdef0123456789abcdef">get</a></td>
          </tr>
          <tr>
            <td><a href="edition.php?id=3">Zero Pages Book</a></td>
            <td>Doe, Jane</td>
            <td></td>
            <td>2020</td>
            <td>Danish</td>
            <td>0</td>
            <td>1 MB</td>
            <td>epub</td>
            <td><a href="ads.php?md5=fedcba9876543210fedcba9876543210">get</a></td>
          </tr>
        </table>
        ]]
        local parsed = Scraper.parseLibgenHtml(sample_html, "https://libgen.li")
        assert(#parsed == 2)
        assert(parsed[1].publisher == "Macmillan")
        assert(parsed[1].pages == 741)
        assert(parsed[1].series == "Kingsbridge")
        assert(parsed[1].isbn == "9780525954989")
        assert(parsed[1].lang == "English")
        assert(parsed[2].pages == nil)

        -- enrich_book safely returns nil for non-table inputs
        assert(enrich_book(nil) == nil)

        -- Test Ui.showBookDetails and Ui.createBookMenuItem rendering
        _G._TEST_LAST_MENU = nil
        local u = require("util")
        u.htmlEntitiesToUtf8 = u.htmlEntitiesToUtf8 or function(s) return s end
        u.trim = u.trim or function(s) return tostring(s or ""):match("^%s*(.-)%s*$") end
        package.loaded["annas.gettext"] = function(s) return s end
        package.loaded["annas.config"] = {
            getSearchExtensions = function() return {} end,
        }
        package.loaded["annas.api"] = {}
        package.loaded["annas.ota"] = {}
        package.loaded["annas.async_helper"] = { run = function() end }
        package.loaded["ui/downloadmgr"] = {}
        package.loaded["ui/widget/infomessage"] = { new = function(_, o) return o end }
        package.loaded["ui/widget/confirmbox"] = { new = function(_, o) return o end }
        package.loaded["ui/widget/textviewer"] = { new = function(_, o) return o end }
        package.loaded["ui/widget/inputdialog"] = { new = function(_, o) return o end }
        package.loaded["ui/widget/buttondialog"] = { new = function(_, o) return o end }
        package.loaded["annas.menu"] = {
            new = function(_, o)
                _G._TEST_LAST_MENU = o
                return o
            end
        }

        local Ui = dofile("src/ordpresse/vendor/annas-fetch.koplugin/annas/ui.lua")
        local book = {
            title = "Frankenstein",
            author = "Mary Shelley",
            year = "2003",
            language = "English",
            format = "epub",
            size = "1.2 MB",
            md5 = "0123456789abcdef0123456789abcdef",
            pages = 280,
            pages_estimated = true,
            description = "<p>A scientist creates life.</p>",
            isbn = "9780141439471",
            subjects = {"Fiction", "Gothic"},
            cover = "https://books.google.com/cover.jpg",
            _metadata_sources = {"google_books"},
        }
        local item = Ui.createBookMenuItem(book, { ui = {} })
        assert(item.text:find("Frankenstein\nMary Shelley", 1, true) ~= nil, "Expected 2-line title/author in: " .. item.text)
        assert(item.text:find("2003", 1, true) ~= nil)
        assert(item.text:find("English", 1, true) ~= nil)
        assert(item.mandatory_dim == true)
        assert(item.mandatory:find("EPUB", 1, true) ~= nil)
        assert(item.mandatory:find("~280 p.", 1, true) ~= nil, "Expected ~280 p. in mandatory: " .. tostring(item.mandatory))

        Ui.showBookDetails({ ui = {} }, book)
        local texts = {}
        for _, it in ipairs(_G._TEST_LAST_MENU.item_table) do
            table.insert(texts, it.text)
        end
        local joined = table.concat(texts, "\n")
        assert(joined:find("Cover (tap to view)", 1, true) ~= nil)
        assert(joined:find("Description: A scientist creates life.", 1, true) ~= nil)
        assert(joined:find("Language: English", 1, true) ~= nil)
        assert(joined:find("Pages: ~280 (catalog)", 1, true) ~= nil)
        assert(joined:find("ISBN: 9780141439471", 1, true) ~= nil)
        assert(joined:find("Subjects: Fiction, Gothic", 1, true) ~= nil)
        assert(joined:find("Metadata: google_books", 1, true) ~= nil)

        -- Zero/empty pages must not render a blank "Pages:" row
        local book_no_pages = {
            title = "No Pages",
            author = "Someone",
            format = "epub",
            md5 = "0123456789abcdef0123456789abcdef",
            pages = "",
        }
        Ui.showBookDetails({ ui = {} }, book_no_pages)
        for _, it in ipairs(_G._TEST_LAST_MENU.item_table) do
            assert(not it.text:find("^Pages:"), "Unexpected Pages row for empty pages")
        end

        -- Book with ONLY ISBN (no book.cover URL yet) must still show Cover row
        local book_isbn_only = {
            title = "ISBN Cover Book",
            author = "Someone",
            format = "epub",
            md5 = "11223344556677889900aabbccddeeff",
            isbn = "9780451524935",
        }
        Ui.showBookDetails({ ui = {} }, book_isbn_only)
        local has_cover_row = false
        for _, it in ipairs(_G._TEST_LAST_MENU.item_table) do
            if it.text:find("Cover (tap to view)", 1, true) then
                has_cover_row = true
                break
            end
        end
        assert(has_cover_row, "Expected Cover row when isbn is present without cover URL")
        """
    )


def _make_png_bytes(width: int, height: int, color=(40, 80, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_fetch_cover_jpeg_resolves_isbn_normalizes_and_caches(monkeypatch):
    from ordpresse.services.metadata_enrichment import _get_cover_cache_dir

    (_get_cover_cache_dir() / "9780451524935.jpg").unlink(missing_ok=True)
    valid_png = _make_png_bytes(120, 180)
    calls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        calls.append(url)
        if "covers.openlibrary.org/b/isbn/9780451524935-L.jpg" in url:
            return httpx.Response(200, content=valid_png)
        return httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher(timeout=2.0)
    jpeg = asyncio.run(enricher.fetch_cover_jpeg(isbn="978-0-451-52493-5", db=db))
    assert jpeg is not None
    assert jpeg[:3] == b"\xff\xd8\xff"
    assert len(calls) == 1

    # Verify normalized JPEG dimensions via Pillow
    with Image.open(io.BytesIO(jpeg)) as im:
        assert im.format == "JPEG"
        assert im.size == (120, 180)

    # Second call hits disk cache with 0 HTTP calls
    calls.clear()
    jpeg_cached = asyncio.run(enricher.fetch_cover_jpeg(isbn="9780451524935", db=db))
    assert jpeg_cached == jpeg
    assert calls == []


def test_fetch_cover_jpeg_rejects_tiny_placeholder_and_ssrf_url(monkeypatch):
    tiny_png = _make_png_bytes(1, 1)
    good_png = _make_png_bytes(200, 300, color=(120, 20, 40))
    requested: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        requested.append(url)
        if "covers.openlibrary.org" in url:
            return httpx.Response(200, content=tiny_png)
        if "googleapis.com/books/v1/volumes" in url:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "volumeInfo": {
                                "title": "1984",
                                "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9780141036144"}],
                                "imageLinks": {
                                    "thumbnail": "http://books.google.com/books/content?id=1984&printsec=frontcover&edge=curl"
                                },
                            }
                        }
                    ]
                },
            )
        if "books.google.com/books/content" in url:
            return httpx.Response(200, content=good_png)
        return httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher(timeout=2.0)
    jpeg = asyncio.run(
        enricher.fetch_cover_jpeg(
            isbn="9780141036144",
            cover_url="http://127.0.0.1:8080/internal.jpg",
            db=db,
        )
    )
    assert jpeg is not None
    assert jpeg[:3] == b"\xff\xd8\xff"
    assert not any("127.0.0.1" in u for u in requested)
    assert any("books.google.com/books/content" in u and "edge=curl" not in u for u in requested)


def test_api_cover_endpoints(monkeypatch):
    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Cover Tester")

    sample_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 300

    async def mock_fetch_cover(self, *, md5="", isbn="", cover_url="", title="", author="", db=None):
        if isbn == "9780451524935" or title == "Test Titel":
            return sample_jpeg
        return None

    monkeypatch.setattr(BookMetadataEnricher, "fetch_cover_jpeg", mock_fetch_cover)

    r_ok = client.get(
        "/api/v1/koreader/lookup?action=annas_cover&isbn=9780451524935",
        headers={"X-API-Key": raw_key},
    )
    assert r_ok.status_code == 200
    assert r_ok.headers["content-type"] == "image/jpeg"
    assert r_ok.content == sample_jpeg

    r_miss = client.get(
        "/api/v1/koreader/lookup?action=annas_cover&isbn=0000000000000",
        headers={"X-API-Key": raw_key},
    )
    assert r_miss.status_code == 404

    r_store = client.get("/api/v1/store/book-cover?isbn=9780451524935")
    assert r_store.status_code == 200
    assert r_store.headers["content-type"] == "image/jpeg"


def test_luajit21_annas_download_and_show_cover_safe_path_and_isbn(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "test_lua_vm_v160", Path(__file__).parent / "test_lua_vm_v160.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    env = mod.KOReaderTestEnv(tmp_path)
    lua = env.lua
    cover_cache_dir = (tmp_path / "koreader" / "cache" / "annas_test").as_posix()
    lua.execute(
        rf"""
        package.path = "src/ordpresse/vendor/annas-fetch.koplugin/?.lua;src/ordpresse/vendor/annas-fetch.koplugin/annas/?.lua;" .. package.path
        _G._TEST_SHOWN_COVERS = {{}}
        _G._TEST_DOWNLOADED_COVERS = {{}}

        local u = require("util")
        u.splitFilePathName = u.splitFilePathName or function(p)
            local dir, file = tostring(p):match("^(.*/)([^/]*)$")
            return dir or "", file or tostring(p)
        end
        u.directoryExists = u.directoryExists or function(d)
            local ok = os.execute('test -d "' .. tostring(d) .. '"')
            return ok == 0 or ok == true
        end
        u.makePath = u.makePath or function(d)
            os.execute('mkdir -p "' .. tostring(d) .. '"')
            return true
        end
        u.fileExists = u.fileExists or function(p)
            local f = io.open(p, "rb")
            if f then f:close(); return true end
            return false
        end

        package.loaded["dispatcher"] = {{ registerAction = function() end }}
        package.loaded["libs/libkoreader-lfs"] = package.loaded["lfs"] or {{ attributes = function() return nil end }}
        package.loaded["ui/network/manager"] = {{ isOnline = function() return true end }}
        package.loaded["apps/reader/readerui"] = {{}}
        package.loaded["device"] = {{ hasWifiToggle = function() return false end }}
        package.loaded["annas.gettext"] = function(s) return s end
        package.loaded["annas.config"] = {{ loadCredentialsFromFile = function() end }}
        package.loaded["annas.api"] = {{
            downloadBookCover = function(url, path)
                table.insert(_G._TEST_DOWNLOADED_COVERS, {{ url = url, path = path }})
                local f = assert(io.open(path, "wb"))
                f:write("\\255\\216\\255\\224" .. string.rep("x", 300))
                f:close()
                return {{ success = true }}
            end,
        }}
        package.loaded["annas.ui"] = {{
            setPluginInstance = function() end,
            showLoadingMessage = function() return {{}} end,
            closeMessage = function() end,
            showInfoMessage = function(t) error("Unexpected info message: " .. tostring(t)) end,
            showErrorMessage = function(t) error("Unexpected error message: " .. tostring(t)) end,
            showCoverDialog = function(title, path)
                table.insert(_G._TEST_SHOWN_COVERS, {{ title = title, path = path }})
            end,
        }}
        package.loaded["annas.async_helper"] = {{
            run = function(task, on_success, on_error)
                local ok, res = pcall(task)
                if ok then on_success(res) else on_error(res) end
            end,
        }}
        package.loaded["annas.ota"] = {{ getCurrentPluginVersion = function() return "1.2.12-ordpresse" end }}
        package.loaded["annas.cache"] = {{
            makePath = function(_, a, b)
                return "{cover_cache_dir}/" .. tostring(a) .. "_" .. tostring(b)
            end,
        }}
        package.loaded["annas.dialog_manager"] = {{ new = function() return {{}} end }}

        local Annas = dofile("src/ordpresse/vendor/annas-fetch.koplugin/main.lua")

        -- 1. Google Books URL without file extension must produce .jpg and create missing cache dir
        Annas:downloadAndShowCover({{
            title = "Google Cover Book",
            md5 = "11111111111111111111111111111111",
            cover = "https://books.google.com/books/content?id=abc&printsec=frontcover",
        }})
        assert(#_G._TEST_SHOWN_COVERS == 1)
        assert(_G._TEST_SHOWN_COVERS[1].path:match("%.jpg$") ~= nil, "Expected .jpg path, got " .. _G._TEST_SHOWN_COVERS[1].path)
        assert(not _G._TEST_SHOWN_COVERS[1].path:find("books/content", 1, true))

        -- 2. ISBN-only book (no book.cover) resolves via download_cover proxy
        _G.download_cover = function(book, target_path)
            local f = assert(io.open(target_path, "wb"))
            f:write("\\255\\216\\255\\224" .. string.rep("y", 300))
            f:close()
            return true, nil
        end
        Annas:downloadAndShowCover({{
            title = "ISBN Only Cover",
            md5 = "22222222222222222222222222222222",
            isbn = "9780451524935",
        }})
        assert(#_G._TEST_SHOWN_COVERS == 2)
        assert(_G._TEST_SHOWN_COVERS[2].title == "ISBN Only Cover")
        """
    )


def test_enricher_google_books_falls_back_from_isbn_to_title_author(monkeypatch):
    seen_urls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        seen_urls.append(url)
        if "googleapis.com/books/v1/volumes" in url:
            if "isbn%3A9788702123456" in url or "isbn:9788702123456" in url:
                return httpx.Response(200, json={"items": []})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "volumeInfo": {
                                "title": "Meter i sekundet",
                                "authors": ["Stine Pilgaard"],
                                "language": "da",
                                "imageLinks": {
                                    "thumbnail": "http://books.google.com/books/content?id=mis1&printsec=frontcover&img=1&edge=curl"
                                },
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404, json={})

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher()
    res = asyncio.run(
        enricher.enrich_book(
            md5="aaaa1111aaaa1111aaaa1111aaaa1111",
            title="Meter i sekundet",
            author="Stine Pilgaard",
            isbn="9788702123456",
            language="Danish",
            db=db,
        )
    )
    meta = res["metadata"]
    assert "google_books" in res["sources"]
    assert meta["cover"] == "https://books.google.com/books/content?id=mis1&printsec=frontcover&img=1"
    gb_urls = [u for u in seen_urls if "googleapis.com/books/v1/volumes" in u]
    assert len(gb_urls) == 2


def test_enricher_apple_books_danish_cover_and_upgrade_url(monkeypatch):
    assert _is_allowed_cover_url("https://is1-ssl.mzstatic.com/image/thumb/Publication/v4/11/22/33/600x600bb.jpg")
    assert not _is_allowed_cover_url("https://evil-tracker.example.com/cover.jpg")

    async def mock_get(self, url: str, **kwargs):
        if "itunes.apple.com/search" in url and "country=dk" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "trackName": "Pelle Erobreren",
                            "artistName": "Martin Andersen Nexø",
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Publication/v4/aa/bb/cc/100x100bb.jpg",
                            "description": "<p>En dansk klassiker om Pelle.</p>",
                            "releaseDate": "2015-03-01T08:00:00Z",
                            "averageUserRating": 4.5,
                            "userRatingCount": 42,
                            "genres": ["Bøger", "Skønlitteratur", "Klassikere"],
                        }
                    ]
                },
            )
        return httpx.Response(404, json={})

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher()
    res = asyncio.run(
        enricher.enrich_book(
            md5="bbbb2222bbbb2222bbbb2222bbbb2222",
            title="Pelle Erobreren",
            author="Martin Andersen Nexø",
            language="Danish",
            db=db,
        )
    )
    assert "apple_books" in res["sources"]
    meta = res["metadata"]
    assert meta["cover"] == "https://is1-ssl.mzstatic.com/image/thumb/Publication/v4/aa/bb/cc/600x600bb.jpg"
    assert meta["description"] == "En dansk klassiker om Pelle."
    assert meta["year"] == "2015"
    assert meta["subjects"] == ["Skønlitteratur", "Klassikere"]


def test_enricher_fetches_libgen_detail_cover_even_when_isbn_present(monkeypatch):
    class DummyProber:
        _cache = {"flat_mirrors": {"libgen": ["https://libgen.li"]}}

        async def get_mirrors(self):
            return {"flat_mirrors": {"libgen": ["https://libgen.li"]}}

    async def mock_get(self, url: str, **kwargs):
        if "libgen.li/ads.php?md5=" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><body>"
                    "<img src='/covers/12345/abcdef.jpg' alt='cover'/>"
                    "<table><tr><td>Publisher:</td><td>Gyldendal</td></tr></table>"
                    "</body></html>"
                ),
            )
        return httpx.Response(404, json={})

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher(mirror_prober=DummyProber())
    res = asyncio.run(
        enricher.enrich_book(
            md5="cccc3333cccc3333cccc3333cccc3333",
            title="Sjælden Dansk Bog",
            author="Ukendt",
            isbn="9788702999999",
            language="Danish",
            db=db,
        )
    )
    assert "libgen_detail" in res["sources"]
    assert res["metadata"]["cover"] == "https://libgen.li/covers/12345/abcdef.jpg"


def test_fetch_cover_jpeg_falls_back_to_apple_books_by_title_author(monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (300, 450), color=(40, 90, 140)).save(buf, format="PNG")
    valid_png_bytes = buf.getvalue()

    async def mock_get(self, url: str, **kwargs):
        if "itunes.apple.com/search" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "trackName": "Tordenskjold",
                            "artistName": "Sebastian Klein",
                            "artworkUrl100": "https://is2-ssl.mzstatic.com/image/thumb/Pub/v4/12/34/56/100x100bb.jpg",
                        }
                    ]
                },
            )
        if url == "https://is2-ssl.mzstatic.com/image/thumb/Pub/v4/12/34/56/600x600bb.jpg":
            return httpx.Response(200, content=valid_png_bytes)
        return httpx.Response(404, content=b"")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher()
    jpeg = asyncio.run(
        enricher.fetch_cover_jpeg(
            title="Tordenskjold [EPUB]",
            author="Klein, Sebastian",
            db=db,
        )
    )
    assert jpeg is not None
    assert jpeg.startswith(b"\xff\xd8\xff")


def test_fetch_cover_jpeg_sends_referer_for_libgen_mirror(monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (300, 450), color=(90, 40, 20)).save(buf, format="JPEG")
    valid_jpg = buf.getvalue()

    seen_headers: list[dict] = []

    async def mock_get(self, url: str, **kwargs):
        hdrs = dict(kwargs.get("headers") or {})
        seen_headers.append(hdrs)
        if url == "https://libgen.li/covers/1/test.jpg":
            if hdrs.get("Referer") == "https://libgen.li/":
                return httpx.Response(200, content=valid_jpg)
            return httpx.Response(200, content=b"")
        return httpx.Response(404, content=b"")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher()
    jpeg = asyncio.run(
        enricher.fetch_cover_jpeg(
            cover_url="https://libgen.li/covers/1/test.jpg",
            db=db,
        )
    )
    assert jpeg is not None
    assert jpeg.startswith(b"\xff\xd8\xff")
    assert any(h.get("Referer") == "https://libgen.li/" for h in seen_headers)


def test_apple_books_matches_when_author_is_in_series_title(monkeypatch):
    async def mock_get(self, url: str, **kwargs):
        if "itunes.apple.com/search" in url and "country=dk" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "trackName": "Læs med Sebastian Klein - Verdens farligste bjørne",
                            "artistName": "Tomas Bolme",
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Pub/v4/aa/bb/cc/100x100bb.jpg",
                            "description": "Om verdens farligste bjørne.",
                        }
                    ]
                },
            )
        return httpx.Response(404, json={})

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    db = Database()
    enricher = BookMetadataEnricher()
    res = asyncio.run(
        enricher.enrich_book(
            md5="dddd4444dddd4444dddd4444dddd4444",
            title="Verdens farligste bjørne",
            author="Sebastian Klein",
            language="Danish",
            db=db,
        )
    )
    assert "apple_books" in res["sources"]
    assert res["metadata"]["cover"] == "https://is1-ssl.mzstatic.com/image/thumb/Pub/v4/aa/bb/cc/600x600bb.jpg"


def test_google_books_429_triggers_cooldown(monkeypatch):
    gb_calls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        if "googleapis.com" in url:
            gb_calls.append(url)
            return httpx.Response(429, json={"error": {"code": 429}})
        return httpx.Response(404, json={})

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    enricher = BookMetadataEnricher()

    async def _run():
        async with httpx.AsyncClient() as client:
            r1 = await enricher._query_google_books(
                client,
                title="Test Bog",
                author="Test Forfatter",
                isbn13="",
                language="Danish",
            )
            r2 = await enricher._query_google_books(
                client,
                title="En Anden Bog",
                author="Test Forfatter",
                isbn13="",
                language="Danish",
            )
            return r1, r2

    r1, r2 = asyncio.run(_run())
    assert r1 == {}
    assert r2 == {}
    assert len(gb_calls) == 1
