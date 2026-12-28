import asyncio
import io
import zipfile
import httpx
from starlette.testclient import TestClient

from ordpresse.db import Database
from ordpresse.services.mirror_prober import MirrorProberService
from ordpresse.web.app import app
from ordpresse.web.plugin_store import build_annas_fetch_zip


def test_mirror_prober_filters_parked_and_ranks_healthy(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)

    async def mock_get(self, url: str, **kwargs):
        if "annas-archive.li" in url or "annas-archive.org" in url:
            return httpx.Response(200, text="<html><body>This domain may be for sale!</body></html>")
        if "annas-archive.pk" in url:
            return httpx.Response(
                302,
                headers={"server": "ddos-guard", "set-cookie": "__ddg8_=abc; Path=/"},
                text="",
            )
        if "libgen.li" in url:
            return httpx.Response(200, text="<html><body><form action='index.php'>LibGen</form></body></html>")
        raise httpx.ConnectTimeout("Connection timed out")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    result = asyncio.run(prober.get_mirrors(force_refresh=True))
    assert result["status"] == "ok"
    assert "https://libgen.li" in result["flat_mirrors"]["libgen"]
    assert "https://annas-archive.pk" in result["flat_mirrors"]["annas"]
    assert "https://annas-archive.li" not in result["flat_mirrors"]["annas"]
    assert "https://annas-archive.org" not in result["flat_mirrors"]["annas"]


def test_store_download_builds_valid_koplugin_zip(tmp_path, monkeypatch):
    vendor_dir = tmp_path / "annas-fetch.koplugin"
    (vendor_dir / "annas").mkdir(parents=True)
    (vendor_dir / "src").mkdir(parents=True)
    (vendor_dir / "_meta.lua").write_text('return { version = "1.2.5-ordpresse" }')
    (vendor_dir / "annas" / "ota.lua").write_text("plugins/annas%-fetch(%.koplugin)?/?$")
    (vendor_dir / "src" / "scraper.lua").write_text("return {}")

    monkeypatch.setattr("ordpresse.web.plugin_store.VENDOR_ANNAS_DIR", vendor_dir)

    zip_bytes = build_annas_fetch_zip()
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = zf.namelist()
        assert "annas-fetch.koplugin/_meta.lua" in names
        assert "annas-fetch.koplugin/annas/ota.lua" in names
        assert "annas-fetch.koplugin/src/scraper.lua" in names
        meta_content = zf.read("annas-fetch.koplugin/_meta.lua").decode("utf-8")
        assert "1.2.5-ordpresse" in meta_content


def test_api_annas_mirrors_endpoint(monkeypatch):
    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Annas Mirrors Tester")
    headers = {"X-API-Key": raw_key}

    async def mock_get_mirrors(self, force_refresh=False):
        return {
            "status": "ok",
            "updated_at": 1794576000,
            "ttl_seconds": 3600,
            "sources": {
                "libgen": [{"url": "https://libgen.li", "latency_ms": 120, "healthy": True}],
                "annas": [{"url": "https://annas-archive.pk", "latency_ms": 250, "healthy": True, "ddos_guard": True}],
            },
            "flat_mirrors": {
                "libgen": ["https://libgen.li"],
                "annas": ["https://annas-archive.pk"],
            },
        }

    monkeypatch.setattr(MirrorProberService, "get_mirrors", mock_get_mirrors)

    res = client.get("/api/v1/koreader/lookup?action=annas_mirrors", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["flat_mirrors"]["libgen"] == ["https://libgen.li"]
    assert data["flat_mirrors"]["annas"] == ["https://annas-archive.pk"]


def test_api_store_download_annas_fetch():
    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Annas Download Tester")
    headers = {"X-API-Key": raw_key}

    res = client.get("/api/v1/koreader/lookup?action=store_download&id=annas-fetch", headers=headers)
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/zip"
    assert res.headers["x-plugin-id"] == "annas-fetch"
    assert res.headers["x-plugin-version"] == "1.2.18-ordpresse"
    assert 'filename="annas-fetch.koplugin.zip"' in res.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(res.content), "r") as zf:
        names = zf.namelist()
        assert "annas-fetch.koplugin/_meta.lua" in names
        assert "annas-fetch.koplugin/main.lua" in names
        assert "annas-fetch.koplugin/annas/ota.lua" in names
        assert "annas-fetch.koplugin/src/scraper.lua" in names

        meta = zf.read("annas-fetch.koplugin/_meta.lua").decode("utf-8")
        assert "1.2.18-ordpresse" in meta
        ota = zf.read("annas-fetch.koplugin/annas/ota.lua").decode("utf-8")
        assert 'normalized_path:match("plugins/annas%-fetch%.koplugin$")' in ota
        scraper = zf.read("annas-fetch.koplugin/src/scraper.lua").decode("utf-8")
        assert "getOrdpresseEndpoint" in scraper


def test_api_annas_search_and_ticket_endpoints(monkeypatch):
    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Annas Search Tester")
    headers = {"X-API-Key": raw_key}

    async def mock_search_books(self, query, *args, **kwargs):
        return {
            "status": "ok",
            "query": query,
            "count": 1,
            "results": [
                {
                    "title": "Frankenstein",
                    "author": "Mary Shelley",
                    "format": "epub",
                    "extension": "epub",
                    "md5": "e5e5e721582d86e5b5295b6f78fe4256",
                    "download_page": "https://libgen.li/ads.php?md5=e5e5e721582d86e5b5295b6f78fe4256",
                }
            ],
        }

    async def mock_resolve_ticket(self, md5):
        return {
            "status": "ok",
            "md5": md5,
            "download_url": f"https://libgen.li/get.php?md5={md5}&key=TESTKEY",
        }

    monkeypatch.setattr(MirrorProberService, "search_books", mock_search_books)
    monkeypatch.setattr(MirrorProberService, "resolve_download_ticket", mock_resolve_ticket)

    res_search = client.get("/api/v1/koreader/lookup?action=annas_search&q=frankenstein", headers=headers)
    assert res_search.status_code == 200
    data_search = res_search.json()
    assert data_search["status"] == "ok"
    assert data_search["count"] == 1
    assert data_search["results"][0]["title"] == "Frankenstein"

    res_ticket = client.get("/api/v1/koreader/lookup?action=annas_download_ticket&md5=e5e5e721582d86e5b5295b6f78fe4256", headers=headers)
    assert res_ticket.status_code == 200
    data_ticket = res_ticket.json()
    assert data_ticket["status"] == "ok"
    assert "TESTKEY" in data_ticket["download_url"]


def test_api_annas_download_streaming(monkeypatch):
    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Annas Stream Tester")
    headers = {"X-API-Key": raw_key}

    async def mock_resolve_ticket(self, md5):
        return {
            "status": "ok",
            "md5": md5,
            "download_url": "https://libgen.li/get.php?md5=dummy&key=test",
        }

    monkeypatch.setattr(MirrorProberService, "resolve_download_ticket", mock_resolve_ticket)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def mock_stream(self, method, url, **kwargs):
        class MockStreamResponse:
            status_code = 200
            async def aiter_bytes(self, chunk_size=65536):
                yield b"PK\x03\x04mock_epub_data"

        yield MockStreamResponse()

    monkeypatch.setattr(httpx.AsyncClient, "stream", mock_stream)

    res = client.get(
        "/api/v1/koreader/lookup?action=annas_download&md5=e5e5e721582d86e5b5295b6f78fe4256&title=Frankenstein",
        headers=headers,
    )
    assert res.status_code == 200
    assert res.content == b"PK\x03\x04mock_epub_data"
    assert "attachment" in res.headers["content-disposition"]
    assert "Frankenstein.epub" in res.headers["content-disposition"]


def test_mirror_prober_search_books_parses_fiction_cleanly(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)

    sample_html = """
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Publisher</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><b><a href="series.php?id=123">Kingsbridge</a> №3</b><br/><a href="edition.php?id=456">A Column of Fire<i></i></a></td>
        <td>Follett, Ken(Author)</td>
        <td>Macmillan</td>
        <td>2017</td>
        <td>English</td>
        <td>741</td>
        <td>3 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=0123456789abcdef0123456789abcdef">get</a></td>
      </tr>
    </table>
    """

    async def mock_get(self, url: str, **kwargs):
        if "topics%5B%5D=f" in url or "topics[]=f" in url:
            return httpx.Response(200, text=sample_html)
        return httpx.Response(200, text="<table></table>")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    result = asyncio.run(prober.search_books("a column of fire", category="fiction"))
    assert result["status"] == "ok"
    assert result["category"] == "fiction"
    assert result["count"] == 1
    hit = result["results"][0]
    assert hit["title"] == "A Column of Fire"
    assert hit["author"] == "Follett, Ken"
    assert hit["format"] == "epub"
    assert hit["md5"] == "0123456789abcdef0123456789abcdef"
    assert hit["download"] == "lgli"


def test_api_annas_search_with_category(monkeypatch):
    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Category Tester")
    headers = {"X-API-Key": raw_key}

    recorded_cat = []
    recorded_langs = []

    async def mock_search_books(self, query, category="all_books", languages=None, **kwargs):
        recorded_cat.append(category)
        if languages:
            recorded_langs.append(languages)
        return {
            "status": "ok",
            "query": query,
            "category": category,
            "languages": languages or [],
            "count": 1,
            "results": [{"title": "Batman", "format": "cbz"}],
        }

    monkeypatch.setattr(MirrorProberService, "search_books", mock_search_books)

    res = client.get("/api/v1/koreader/lookup?action=annas_search&q=batman&category=comic&lang=danish", headers=headers)
    assert res.status_code == 200
    assert recorded_cat == ["comic"]
    assert recorded_langs == [["danish"]]
    assert res.json()["category"] == "comic"


def test_mirror_prober_filters_results_by_danish_language(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)

    sample_html = """
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Publisher</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><b><a href="edition.php?id=1">Lykke-Per<i></i></a></td>
        <td>Henrik Pontoppidan</td>
        <td>Gyldendal</td>
        <td>1905</td>
        <td>Danish</td>
        <td>600</td>
        <td>2 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">get</a></td>
      </tr>
      <tr>
        <td><b><a href="edition.php?id=2">La tierra prometida<i></i></a></td>
        <td>Henrik Pontoppidan</td>
        <td>Editorial</td>
        <td>1920</td>
        <td>Spanish</td>
        <td>300</td>
        <td>1 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb">get</a></td>
      </tr>
    </table>
    """

    async def mock_get(self, url: str, **kwargs):
        return httpx.Response(200, text=sample_html)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    result = asyncio.run(prober.search_books("Pontoppidan", category="fiction", languages=["danish"]))
    assert result["status"] == "ok"
    assert result["count"] == 1
    assert result["results"][0]["title"] == "Lykke-Per"
    assert result["results"][0]["language"] == "Danish"


def test_annas_ota_start_update_process_accepts_koplugin_paths(tmp_path):
    """Verify Ota.startUpdateProcess accepts valid annas-fetch paths in LuaJIT 2.1 and rejects unrelated ones."""
    from pathlib import Path
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "test_lua_vm_v160", Path(__file__).parent / "test_lua_vm_v160.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    env = mod.KOReaderTestEnv(tmp_path)
    lua = env.lua
    lua.execute(
        """
        package.path = "src/ordpresse/vendor/annas-fetch.koplugin/?.lua;src/ordpresse/vendor/annas-fetch.koplugin/annas/?.lua;" .. package.path
        _G._TEST_OTA_MSGS = {}
        package.loaded["annas.gettext"] = function(s) return s end
        package.loaded["ui/network/manager"] = { isOnline = function() return true end }
        package.loaded["annas.config"] = {}
        package.loaded["annas.api"] = { makeHttpRequest = function() return { status_code = 200, body = "{}" } end }
        package.loaded["annas.ui"] = {
            closeMessage = function() end,
            showLoadingMessage = function() return {} end,
            showInfoMessage = function(t) table.insert(_G._TEST_OTA_MSGS, { is_err = false, text = t }) end,
            showErrorMessage = function(t) table.insert(_G._TEST_OTA_MSGS, { is_err = true, text = t }) end,
        }
        local Ota = dofile("src/ordpresse/vendor/annas-fetch.koplugin/annas/ota.lua")

        for _, valid_path in ipairs({
            "plugins/annas-fetch.koplugin",
            "plugins/annas-fetch.koplugin/",
            "/mnt/us/koreader/plugins/annas-fetch.koplugin",
            "plugins/annas-fetch",
        }) do
            _G._TEST_OTA_MSGS = {}
            Ota.startUpdateProcess(valid_path)
            assert(#_G._TEST_OTA_MSGS == 1, "expected 1 message for " .. valid_path)
            assert(_G._TEST_OTA_MSGS[1].is_err == false, "unexpected error for valid path " .. valid_path .. ": " .. tostring(_G._TEST_OTA_MSGS[1].text))
            assert(_G._TEST_OTA_MSGS[1].text:find("Ordpresse Butik", 1, true) ~= nil)
        end

        _G._TEST_OTA_MSGS = {}
        Ota.startUpdateProcess("plugins/other.koplugin")
        assert(#_G._TEST_OTA_MSGS == 1 and _G._TEST_OTA_MSGS[1].is_err == true)
        assert(_G._TEST_OTA_MSGS[1].text:find("Unsupported plugin path", 1, true) ~= nil)
        """
    )


def test_mirror_prober_uses_libgen_gmode_lang_codes(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {"libgen": [{"url": "https://libgen.li", "latency_ms": 50, "healthy": True}], "annas": []},
        "flat_mirrors": {"libgen": ["https://libgen.li"], "annas": []},
    }
    prober._last_updated = 9999999999

    seen_urls: list[str] = []

    fiction_html = """
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Publisher</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><a href="edition.php?id=1">Emil fra Lønneberg</a></td>
        <td>Astrid Lindgren</td>
        <td>Gyldendal</td>
        <td>2012</td>
        <td>Danish</td>
        <td>87</td>
        <td>7 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=11111111111111111111111111111111">get</a></td>
      </tr>
    </table>
    """
    nonfiction_html = """
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Publisher</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><a href="edition.php?id=2">Denne dag, et liv</a></td>
        <td>Jens Andersen</td>
        <td>Gyldendal</td>
        <td>2014</td>
        <td>Danish</td>
        <td>400</td>
        <td>3 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=22222222222222222222222222222222">get</a></td>
      </tr>
    </table>
    """

    combined_html = """
    <table class="c">
      <tr><td>Title</td><td>Author</td><td>Pub</td><td>Year</td><td>Lang</td><td>Pages</td><td>Size</td><td>Ext</td><td>Mirrors</td></tr>
      <tr>
        <td><a href="edition.php?id=2">Denne dag, et liv</a></td>
        <td>Jens Andersen</td>
        <td>Gyldendal</td>
        <td>2014</td>
        <td>Danish</td>
        <td>400</td>
        <td>3 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=22222222222222222222222222222222">get</a></td>
      </tr>
      <tr>
        <td><a href="edition.php?id=1">Emil fra Lønneberg</a></td>
        <td>Astrid Lindgren</td>
        <td>Gyldendal</td>
        <td>2020</td>
        <td>Danish</td>
        <td>120</td>
        <td>1 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=11111111111111111111111111111111">get</a></td>
      </tr>
    </table>
    """

    async def mock_get(self, url: str, **kwargs):
        seen_urls.append(url)
        if "lang%3Adan" in url and "topics%5B%5D=f" in url and "topics%5B%5D=l" in url:
            return httpx.Response(200, text=combined_html)
        if "topics%5B%5D=f" in url and "gmode=on" in url:
            return httpx.Response(200, text=fiction_html)
        return httpx.Response(200, text="<table></table>")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res_da = asyncio.run(prober.search_books("Astrid Lindgren", category="all_books", languages=["danish"]))
    assert res_da["count"] == 2
    assert res_da["results"][0]["title"] == "Emil fra Lønneberg"
    assert res_da["results"][1]["title"] == "Denne dag, et liv"
    assert any(
        "gmode=on" in u and "lang%3Adan" in u and "topics%5B%5D=f" in u and "topics%5B%5D=l" in u
        for u in seen_urls
    )

    for lang_in, expected_code in [("de", "ger"), ("fr", "fre"), ("dutch", "dut")]:
        seen_urls.clear()
        asyncio.run(prober.search_books("Pippi", category="fiction", languages=[lang_in]))
        assert any("gmode=on" in u and f"lang%3A{expected_code}" in u for u in seen_urls), f"Expected {expected_code} for {lang_in}, got {seen_urls}"


def test_mirror_prober_does_not_cache_failed_or_empty_search(monkeypatch):
    from ordpresse.services.mirror_prober import MirrorProberService
    import asyncio
    import httpx

    prober = MirrorProberService(ttl_seconds=300)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 300,
        "sources": {"libgen": [{"url": "https://libgen.li", "latency_ms": 50, "healthy": True}], "annas": []},
        "flat_mirrors": {"libgen": ["https://libgen.li"], "annas": []},
    }
    prober._last_updated = 9999999999
    allow_success = False

    async def flaky_get(self, url: str, **kwargs):
        if not allow_success:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(
            200,
            text="""
            <table><tr>
              <td><a href="edition.php?id=9">Pippi Langstrømpe</a></td>
              <td>Astrid Lindgren</td><td>Gyldendal</td><td>2021</td><td>Danish</td><td>110</td><td>2 MB</td><td>epub</td>
              <td><a href="ads.php?md5=99999999999999999999999999999999">get</a></td>
            </tr></table>
            """,
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", flaky_get)
    first = asyncio.run(prober.search_books("Astrid Lindgren", category="fiction", languages=["danish"]))
    assert first["count"] == 0
    allow_success = True
    second = asyncio.run(prober.search_books("Astrid Lindgren", category="fiction", languages=["danish"]))
    assert second["count"] == 1
    assert second["results"][0]["title"] == "Pippi Langstrømpe"


def test_luajit21_scraper_validates_downloaded_book_and_uses_speed_limit(tmp_path):
    from pathlib import Path
    import importlib.util

    scraper_src = Path("src/ordpresse/vendor/annas-fetch.koplugin/src/scraper.lua").read_text(encoding="utf-8")
    assert "--speed-limit 1024 --speed-time 45" in scraper_src
    assert "--max-time 180" not in scraper_src

    # Create real valid EPUB, truncated EPUB, HTML error, and PDF test files
    valid_epub = tmp_path / "valid.epub"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("content.xhtml", "<html/>" * 300)
    valid_bytes = buf.getvalue()
    valid_epub.write_bytes(valid_bytes)

    truncated_epub = tmp_path / "truncated.epub"
    # Keep header PK\x03\x04 and >1000 bytes, strip trailing EOCD PK\x05\x06
    truncated_epub.write_bytes(valid_bytes[: max(1100, len(valid_bytes) - 40)])

    html_file = tmp_path / "error.epub"
    html_file.write_text("<html><body>Rate limit reached</body></html>" * 40, encoding="utf-8")

    pdf_file = tmp_path / "book.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n" + (b"0" * 1500))

    spec = importlib.util.spec_from_file_location(
        "test_lua_vm_v160", Path(__file__).parent / "test_lua_vm_v160.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    env = mod.KOReaderTestEnv(tmp_path)
    lua = env.lua
    lua.execute(
        f"""
        package.path = "src/ordpresse/vendor/annas-fetch.koplugin/?.lua;src/ordpresse/vendor/annas-fetch.koplugin/annas/?.lua;" .. package.path
        local Scraper = dofile("src/ordpresse/vendor/annas-fetch.koplugin/src/scraper.lua")

        -- 1. Valid EPUB passes with curl exit 0 (LuaJIT) or true (Lua 5.2+)
        local ok1, r1 = Scraper.isValidDownloadedBook("{valid_epub.as_posix()}", "epub", 0)
        assert(ok1 == true, "Expected valid EPUB to pass, got: " .. tostring(r1))
        local ok1b = Scraper.isValidDownloadedBook("{valid_epub.as_posix()}", "epub", true)
        assert(ok1b == true)

        -- 2. Non-zero curl exit (e.g. timeout 28) is rejected even on valid file
        local ok2, r2 = Scraper.isValidDownloadedBook("{valid_epub.as_posix()}", "epub", 28)
        assert(ok2 == false and r2:find("exit", 1, true) ~= nil)

        -- 3. Truncated EPUB (PK\\x03\\x04 present, PK\\x05\\x06 missing) is rejected
        local ok3, r3 = Scraper.isValidDownloadedBook("{truncated_epub.as_posix()}", "epub", 0)
        assert(ok3 == false and r3:find("truncated", 1, true) ~= nil, "Expected truncated rejection, got: " .. tostring(r3))

        -- 4. HTML error page is rejected
        local ok4, r4 = Scraper.isValidDownloadedBook("{html_file.as_posix()}", "epub", 0)
        assert(ok4 == false and r4:find("HTML", 1, true) ~= nil)

        -- 5. Valid PDF passes
        local ok5, r5 = Scraper.isValidDownloadedBook("{pdf_file.as_posix()}", "pdf", 0)
        assert(ok5 == true, "Expected valid PDF to pass, got: " .. tostring(r5))
        """
    )


def test_api_annas_download_forwards_content_length_and_skips_truncated_archive(monkeypatch):
    from contextlib import asynccontextmanager
    from ordpresse.services.opds_service import get_books_dir

    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Truncation Tester")
    headers = {"X-API-Key": raw_key}

    trunc_md5 = "f1f2f3f4f5f6f7f8f9f0a1a2a3a4a5a6"

    async def mock_resolve_ticket(self, md5):
        return {
            "status": "ok",
            "md5": md5,
            "download_url": "https://libgen.li/get.php?md5=dummy&key=test",
        }

    monkeypatch.setattr(MirrorProberService, "resolve_download_ticket", mock_resolve_ticket)

    @asynccontextmanager
    async def mock_stream_truncated(self, method, url, **kwargs):
        class MockTruncatedResponse:
            status_code = 200
            headers = {"content-length": "50000"}

            async def aiter_bytes(self, chunk_size=65536):
                # Only 2000 bytes delivered instead of 50000
                yield b"PK\x03\x04" + (b"x" * 1996)

        yield MockTruncatedResponse()

    monkeypatch.setattr(httpx.AsyncClient, "stream", mock_stream_truncated)

    res = client.get(
        f"/api/v1/koreader/lookup?action=annas_download&md5={trunc_md5}&title=Truncated_Book",
        headers=headers,
    )
    assert res.status_code == 200
    assert res.headers.get("content-length") == "50000"
    assert db.get_downloaded_book(trunc_md5) is None
    books_dir = get_books_dir()
    assert not any(trunc_md5 in p.name for p in books_dir.iterdir())
    assert not (books_dir / "Truncated_Book.epub").exists()


def test_mirror_prober_cleans_libgen_author_roles_and_undetermined_lang(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {"libgen": [{"url": "https://libgen.li", "latency_ms": 20, "healthy": True}], "annas": []},
        "flat_mirrors": {"libgen": ["https://libgen.li"], "annas": []},
    }
    prober._last_updated = 9999999999

    sample_html = """
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Publisher</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><a title="Add/Edit<br>sebastian.klein.danmarks.skurke.og.helte.dagmar.overbye.2024.danish.retail.epub" href="edition.php?id=208822301">Danmarks skurke og helte - Dagmar Overbye</a></td>
        <td>Klein, Sebastian(aut); , Jan Solheim(ill); , Stefan Weinreich Mortensen(ccp)</td>
        <td>Alinea</td>
        <td>2024</td>
        <td>Undetermined;Danish</td>
        <td>48</td>
        <td>18 MB</td>
        <td>epub</td>
        <td><a href="ads.php?md5=8d58a8272970df9903a254ca54ec9301">get</a></td>
      </tr>
    </table>
    """

    async def mock_get(self, url: str, **kwargs):
        return httpx.Response(200, text=sample_html)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober.search_books("dagmar overbye", category="fiction"))
    assert res["count"] == 1
    hit = res["results"][0]
    assert hit["title"] == "Danmarks skurke og helte - Dagmar Overbye"
    assert hit["author"] == "Klein, Sebastian; Jan Solheim; Stefan Weinreich Mortensen"
    assert hit["language"] == "Danish"
    assert hit["lang"] == "Danish"


def test_luajit21_libgen_tooltip_parsing_sorting_and_menu_layout(tmp_path):
    from pathlib import Path
    import importlib.util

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

        -- Tooltip containing <br> and filename must NOT leak into title
        local tooltip_html = [[
        <table id="tablelibgen">
          <tr>
            <td><a title="Add/Edit<br>sebastian.klein.danmarks.skurke.og.helte.tordenskjold.2024.danish.retail.epub.ebook-decipher" href="edition.php?id=208822311">Danmarks skurke og helte - Tordenskjold<i></i></a></td>
            <td>Klein, Sebastian(aut); , Jan Solheim(ill); , Stefan Weinreich Mortensen(ccp); , Lise Bruun(edt)</td>
            <td>Alinea</td>
            <td>2024</td>
            <td>Undetermined;Danish</td>
            <td>0</td>
            <td>19 MB</td>
            <td>epub</td>
            <td><a href="ads.php?md5=8d58a8272970df9903a254ca54ec9300">get</a></td>
          </tr>
        </table>
        ]]
        local parsed = Scraper.parseLibgenHtml(tooltip_html, "https://libgen.li")
        assert(#parsed == 1)
        assert(parsed[1].title == "Danmarks skurke og helte - Tordenskjold", "Got dirty title: " .. parsed[1].title)
        assert(not parsed[1].title:find("href=", 1, true))
        assert(not parsed[1].title:find("decipher", 1, true))
        assert(parsed[1].author == "Klein, Sebastian; Jan Solheim; Stefan Weinreich Mortensen; Lise Bruun", "Got author: " .. parsed[1].author)
        assert(parsed[1].lang == "Danish", "Got lang: " .. tostring(parsed[1].lang))

        -- Sort results verification
        local sample_list = {
            { title = "B", year = "2024", size = "19 MB" },
            { title = "A", year = "2020", size = "400 KB" },
            { title = "C", year = "2025", size = "28 MB" },
        }
        Scraper.sortResults(sample_list, "oldest")
        assert(sample_list[1].title == "A" and sample_list[3].title == "C")
        Scraper.sortResults(sample_list, "newest")
        assert(sample_list[1].title == "C" and sample_list[3].title == "A")
        Scraper.sortResults(sample_list, "largest")
        assert(sample_list[1].title == "C" and sample_list[3].title == "A")
        Scraper.sortResults(sample_list, "smallest")
        assert(sample_list[1].title == "A" and sample_list[3].title == "C")

        -- UI 2-line + mandatory_dim layout verification
        local u = require("util")
        u.htmlEntitiesToUtf8 = u.htmlEntitiesToUtf8 or function(s) return s end
        u.trim = u.trim or function(s) return tostring(s or ""):match("^%s*(.-)%s*$") end
        package.loaded["annas.gettext"] = function(s) return s end
        package.loaded["annas.config"] = {
            getSearchExtensions = function() return {} end,
            getSearchOrderName = function() return "Oldest" end,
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
        package.loaded["annas.menu"] = { new = function(_, o) return o end }

        local Ui = dofile("src/ordpresse/vendor/annas-fetch.koplugin/annas/ui.lua")
        local item1 = Ui.createBookMenuItem({
            title = "Danmarks skurke og helte - Tordenskjold",
            author = "Klein, Sebastian",
            year = "2024",
            language = "Undetermined;Danish",
            format = "epub",
            size = "19 MB",
        }, { ui = {} })
        assert(item1.text == "Danmarks skurke og helte - Tordenskjold\nSebastian Klein \u{00B7} 2024 \u{00B7} Danish", "Got item1.text: " .. item1.text)
        assert(item1.mandatory == "EPUB \u{00B7} 19 MB", "Got item1.mandatory: " .. tostring(item1.mandatory))
        assert(item1.mandatory_dim == true)

        -- Multi-author truncation (>2 authors)
        local item_multi = Ui.createBookMenuItem(parsed[1], { ui = {} })
        assert(item_multi.text:find("Sebastian Klein, Jan Solheim (+2)", 1, true) ~= nil, "Got multi text: " .. item_multi.text)
        """
    )


def test_mirror_prober_probes_all_five_sources_and_env_overrides(monkeypatch):
    monkeypatch.setenv("ORDPRESSE_WELIB_MIRRORS", "https://custom-welib.example,http://127.0.0.1:8080,https://10.0.0.5")
    monkeypatch.setenv("ORDPRESSE_LIBGEN_MIRRORS", "custom-libgen.example")

    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    probed_urls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        probed_urls.append(url)
        if "127.0.0.1" in url or "10.0.0.5" in url:
            raise AssertionError(f"SSRF URL should have been filtered out: {url}")
        if "custom-libgen.example" in url:
            return httpx.Response(200, text="<html><body>Library Genesis tablelibgen</body></html>")
        if "custom-welib.example" in url:
            return httpx.Response(200, text="<html><body>WeLib /search /md5/</body></html>")
        if "welib.org" in url:
            return httpx.Response(200, text="<html><body>This domain has been seized</body></html>")
        if "annas-archive.pk" in url:
            return httpx.Response(200, text="<html><body>Anna's Archive /search</body></html>")
        if "annas-archive.org" in url:
            return httpx.Response(200, text="<html><body>permanently closed</body></html>")
        if "gutendex.com" in url:
            return httpx.Response(200, json={"count": 1, "results": [{"id": 84}]})
        if "archive.org" in url:
            return httpx.Response(200, json={"response": {"docs": [{"identifier": "aliceinwonderlan00carr"}]}})
        raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober.get_mirrors(force_refresh=True))
    assert set(res["sources"].keys()) == {"libgen", "welib", "annas", "gutenberg", "archive"}
    assert set(res["flat_mirrors"].keys()) == {"libgen", "welib", "annas", "gutenberg", "archive"}
    assert res["flat_mirrors"]["libgen"] == ["https://custom-libgen.example"]
    assert res["flat_mirrors"]["welib"] == ["https://custom-welib.example"]
    assert "https://welib.org" not in res["flat_mirrors"]["welib"]
    assert res["flat_mirrors"]["annas"] == ["https://annas-archive.pk"]
    assert "https://annas-archive.org" not in res["flat_mirrors"]["annas"]
    assert res["flat_mirrors"]["gutenberg"] == ["https://gutendex.com"]
    assert res["flat_mirrors"]["archive"] == ["https://archive.org"]
    assert all("127.0.0.1" not in u and "10.0.0.5" not in u for u in probed_urls)


def test_mirror_prober_search_welib_parses_commented_cards_and_dedups(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [{"url": "https://libgen.li", "latency_ms": 20, "healthy": True}],
            "welib": [{"url": "https://welib.org", "latency_ms": 40, "healthy": True, "ddos_guard": False}],
            "annas": [],
            "gutenberg": [],
            "archive": [],
        },
        "flat_mirrors": {
            "libgen": ["https://libgen.li"],
            "welib": ["https://welib.org"],
            "annas": [],
            "gutenberg": [],
            "archive": [],
        },
    }
    prober._last_updated = 9999999999

    shared_md5 = "11112222333344445555666677778888"
    welib_only_md5 = "aaaabbbbccccddddeeeeffff00001111"

    libgen_html = f"""
    <table id="tablelibgen">
      <tr><th>Title</th><th>Author</th><th>Pub</th><th>Year</th><th>Lang</th><th>Pages</th><th>Size</th><th>Ext</th><th>Mirrors</th></tr>
      <tr>
        <td><a href="edition.php?id=1">Lykke-Per</a></td>
        <td>Henrik Pontoppidan</td><td>Gyldendal</td><td>1905</td><td>Danish</td><td>600</td><td>2 MB</td><td>epub</td>
        <td><a href="ads.php?md5={shared_md5}">get</a></td>
      </tr>
    </table>
    """
    welib_html = f"""
    <html><body>
      <!--
      <div class="card">
        <a href="/md5/{shared_md5}"><h3>Lykke-Per Duplicate</h3></a>
        <div class="italic">Henrik Pontoppidan</div>
        <div>Danish [da], epub, 2.0 MB, 1905</div>
      </div>
      -->
      <!--
      <div class="card">
        <a href="/md5/{welib_only_md5}"><h3>Kongens Fald</h3></a>
        <div class="italic">Johannes V. Jensen</div>
        <div>Danish [da], epub, 1.4 MB, 1901</div>
      </div>
      -->
    </body></html>
    """

    async def mock_get(self, url: str, **kwargs):
        if "libgen.li" in url:
            return httpx.Response(200, text=libgen_html)
        if "welib.org" in url:
            return httpx.Response(200, text=welib_html)
        return httpx.Response(404, text="")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober.search_books("dansk klassiker", category="fiction"))
    assert res["count"] == 2
    assert res["sources_used"] == ["libgen", "welib"]
    by_md5 = {r["md5"]: r for r in res["results"]}
    # Overlapping MD5 must keep LibGen over WeLib
    assert by_md5[shared_md5]["source"] == "libgen"
    assert by_md5[shared_md5]["title"] == "Lykke-Per"
    # WeLib-only commented card must be unwrapped and parsed
    assert by_md5[welib_only_md5]["source"] == "welib"
    assert by_md5[welib_only_md5]["title"] == "Kongens Fald"
    assert by_md5[welib_only_md5]["author"] == "Johannes V. Jensen"
    assert by_md5[welib_only_md5]["language"] == "Danish"
    assert by_md5[welib_only_md5]["size"] == "1.4 MB"
    assert by_md5[welib_only_md5]["year"] == "1901"


def test_mirror_prober_search_gutenberg_and_archive_and_resolve_tickets(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [],
            "welib": [],
            "annas": [],
            "gutenberg": [{"url": "https://gutendex.com", "latency_ms": 30, "healthy": True}],
            "archive": [{"url": "https://archive.org", "latency_ms": 50, "healthy": True}],
        },
        "flat_mirrors": {
            "libgen": [],
            "welib": [],
            "annas": [],
            "gutenberg": ["https://gutendex.com"],
            "archive": ["https://archive.org"],
        },
    }
    prober._last_updated = 9999999999

    async def mock_get(self, url: str, **kwargs):
        if "gutendex.com/books" in url:
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 84,
                            "title": "Frankenstein",
                            "authors": [{"name": "Shelley, Mary Wollstonecraft"}],
                            "languages": ["en"],
                            "formats": {
                                "application/epub+zip": "https://www.gutenberg.org/ebooks/84.epub3.images",
                                "image/jpeg": "https://www.gutenberg.org/cache/epub/84/pg84.cover.medium.jpg",
                            },
                        }
                    ],
                },
            )
        if "archive.org/advancedsearch.php" in url:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "docs": [
                            {
                                "identifier": "frankenstein_1818",
                                "title": "Frankenstein (1818)",
                                "creator": "Mary Shelley",
                                "year": "1818",
                                "language": "eng",
                                "format": ["EPUB", "Text PDF"],
                            }
                        ]
                    }
                },
            )
        if "archive.org/metadata/frankenstein_1818/files" in url:
            return httpx.Response(
                200,
                json={
                    "result": [
                        {"name": "secret.epub", "private": "true"},
                        {"name": "frankenstein_encrypted.epub"},
                        {"name": "frankenstein.acsm"},
                        {"name": "frankenstein_1818.epub"},
                    ]
                },
            )
        return httpx.Response(404, text="")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober.search_books("frankenstein", category="fiction"))
    assert res["count"] == 2
    assert res["sources_used"] == ["gutenberg", "archive"]
    g_hit = next(r for r in res["results"] if r["source"] == "gutenberg")
    a_hit = next(r for r in res["results"] if r["source"] == "archive")
    assert "_direct_info" not in g_hit
    assert "_direct_info" not in a_hit
    assert g_hit["format"] == "epub"
    assert a_hit["format"] == "epub"
    assert len(g_hit["md5"]) == 32
    assert len(a_hit["md5"]) == 32

    g_ticket = asyncio.run(prober.resolve_download_ticket(g_hit["md5"]))
    assert g_ticket["status"] == "ok"
    assert g_ticket["source"] == "gutenberg"
    assert g_ticket["download_url"] == "https://www.gutenberg.org/ebooks/84.epub3.images"

    a_ticket = asyncio.run(prober.resolve_download_ticket(a_hit["md5"]))
    assert a_ticket["status"] == "ok"
    assert a_ticket["source"] == "archive"
    assert a_ticket["download_url"] == "https://archive.org/download/frankenstein_1818/frankenstein_1818.epub"


def test_mirror_prober_resolve_ticket_falls_back_to_welib_and_skips_captcha(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [{"url": "https://libgen.li", "latency_ms": 20, "healthy": True}],
            "welib": [
                {"url": "https://blocked-welib.example", "latency_ms": 10, "healthy": True, "ddos_guard": False},
                {"url": "https://good-welib.example", "latency_ms": 30, "healthy": True, "ddos_guard": False},
            ],
            "annas": [],
            "gutenberg": [],
            "archive": [],
        },
        "flat_mirrors": {
            "libgen": ["https://libgen.li"],
            "welib": ["https://blocked-welib.example", "https://good-welib.example"],
            "annas": [],
            "gutenberg": [],
            "archive": [],
        },
    }
    prober._last_updated = 9999999999
    target_md5 = "deadbeefdeadbeefdeadbeefdeadbeef"

    async def mock_get(self, url: str, **kwargs):
        if "libgen.li/ads.php" in url:
            return httpx.Response(503, text="down")
        if "blocked-welib.example" in url:
            return httpx.Response(200, text="<html><body>Just a moment... cf-turnstile verify you are human</body></html>")
        if f"good-welib.example/md5/{target_md5}" in url:
            return httpx.Response(
                200,
                text=f'<a href="/slow_download/{target_md5}/0/0">Slow partner server</a>',
            )
        if f"good-welib.example/slow_download/{target_md5}/0/0" in url:
            return httpx.Response(
                200,
                text=f'<a href="https://cdn.example.org/books/{target_md5}.epub">Download now</a>',
            )
        return httpx.Response(404, text="")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    ticket = asyncio.run(prober.resolve_download_ticket(target_md5))
    assert ticket["status"] == "ok"
    assert ticket["source"] == "welib"
    assert ticket["download_url"] == f"https://cdn.example.org/books/{target_md5}.epub"


def test_api_search_source_filter_param(monkeypatch):
    from ordpresse.web.auth import create_session_token

    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Source Filter Tester")
    captured: list[list[str] | None] = []

    async def mock_search_books(self, query, category="all_books", languages=None, sources=None, **kwargs):
        captured.append(sources)
        return {
            "status": "ok",
            "query": query,
            "category": category,
            "languages": languages or [],
            "count": 0,
            "results": [],
            "sources_queried": sources or [],
            "sources_used": [],
        }

    monkeypatch.setattr(MirrorProberService, "search_books", mock_search_books)

    # KOReader endpoint
    r1 = client.get(
        "/api/v1/koreader/lookup?action=annas_search&q=frankenstein&source=welib",
        headers={"X-API-Key": raw_key},
    )
    assert r1.status_code == 200
    assert captured[-1] == ["welib"]

    # Admin store search endpoint
    client.cookies.set("ordpresse_session", create_session_token(db))
    r2 = client.get("/api/v1/store/search?q=frankenstein&source=gutenberg")
    assert r2.status_code == 200
    assert captured[-1] == ["gutenberg"]

    # 'all' collapses to None (query all sources)
    r3 = client.get("/api/v1/store/search?q=frankenstein&source=all")
    assert r3.status_code == 200
    assert captured[-1] is None


def test_luajit21_scraper_welib_parsing_and_fallback(tmp_path):
    from pathlib import Path
    import importlib.util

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

        local welib_html = [[
        <html><body>
          <!--
          <div class="result-card">
            <a href="/md5/a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"><h3>Kongens Fald</h3></a>
            <div class="italic">Johannes V. Jensen</div>
            <div>Danish [da], 1.4 MB, 1901, book.epub</div>
          </div>
          -->
        </body></html>
        ]]
        local parsed = Scraper.parseAnnasHtml(welib_html, "https://welib.org", "welib")
        assert(#parsed == 1, "Expected 1 WeLib hit, got " .. tostring(#parsed))
        assert(parsed[1].source == "welib", "Expected source=welib, got " .. tostring(parsed[1].source))
        assert(parsed[1].download == "welib")
        assert(parsed[1].title == "Kongens Fald", "Got title: " .. tostring(parsed[1].title))
        assert(parsed[1].author == "Johannes V. Jensen", "Got author: " .. tostring(parsed[1].author))
        assert(parsed[1].md5 == "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4")
        assert(parsed[1].format == "epub")
        assert(parsed[1].year == "1901")
        assert(parsed[1].lang == "da")

        -- Challenge / seized pages must return empty results
        local blocked = Scraper.parseAnnasHtml("<html><body>Just a moment...</body></html>", "https://welib.org", "welib")
        assert(#blocked == 0)
        local seized = Scraper.parseAnnasHtml("<html><body>This domain has been seized</body></html>", "https://welib.org", "welib")
        assert(#seized == 0)
        """
    )


def test_mirror_prober_format_filtering_across_all_sources(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [{"url": "https://libgen.li", "latency_ms": 20, "healthy": True}],
            "welib": [{"url": "https://welib.org", "latency_ms": 30, "healthy": True, "ddos_guard": False}],
            "annas": [],
            "gutenberg": [{"url": "https://gutendex.com", "latency_ms": 40, "healthy": True}],
            "archive": [{"url": "https://archive.org", "latency_ms": 50, "healthy": True}],
        },
        "flat_mirrors": {
            "libgen": ["https://libgen.li"],
            "welib": ["https://welib.org"],
            "annas": [],
            "gutenberg": ["https://gutendex.com"],
            "archive": ["https://archive.org"],
        },
    }
    prober._last_updated = 9999999999
    seen_urls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        seen_urls.append(url)
        if "libgen.li" in url:
            return httpx.Response(
                200,
                text="""
                <table id="tablelibgen">
                  <tr>
                    <td><a href="edition.php?id=1">PDF Guide</a></td>
                    <td>Author A</td><td>Pub</td><td>2022</td><td>English</td><td>100</td><td>2 MB</td><td>pdf</td>
                    <td><a href="ads.php?md5=1111111111111111111111111111111a">get</a></td>
                  </tr>
                  <tr>
                    <td><a href="edition.php?id=2">EPUB Guide</a></td>
                    <td>Author A</td><td>Pub</td><td>2022</td><td>English</td><td>100</td><td>1 MB</td><td>epub</td>
                    <td><a href="ads.php?md5=2222222222222222222222222222222b">get</a></td>
                  </tr>
                </table>
                """,
            )
        if "welib.org" in url:
            return httpx.Response(
                200,
                text="""
                <div class="card">
                  <a href="/md5/3333333333333333333333333333333c"><h3>Mastering PDF Workflows</h3></a>
                  <div class="italic">Jane Doe</div>
                  <div>English [en], epub, 1.5 MB, 2023</div>
                </div>
                <div class="card">
                  <a href="/md5/4444444444444444444444444444444d"><h3>Real Manual</h3></a>
                  <div class="italic">John Doe</div>
                  <div>English [en], pdf, 3.0 MB, 2021</div>
                </div>
                """,
            )
        if "gutendex.com" in url:
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 11,
                            "title": "Alice in Wonderland",
                            "authors": [{"name": "Carroll, Lewis"}],
                            "languages": ["en"],
                            "formats": {
                                "text/plain; charset=utf-8": "https://www.gutenberg.org/ebooks/11.txt.utf-8",
                                "application/epub+zip": "https://www.gutenberg.org/ebooks/11.epub3.images",
                            },
                        }
                    ],
                },
            )
        if "archive.org/advancedsearch.php" in url:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "docs": [
                            {
                                "identifier": "sample_doc",
                                "title": "Sample Dual Format",
                                "creator": "Test Author",
                                "year": "2020",
                                "language": "eng",
                                "format": ["EPUB", "Text PDF"],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404, text="")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res_pdf = asyncio.run(prober.search_books("guide", category="all_books", formats=["pdf"]))
    assert res_pdf["formats"] == ["pdf"]
    assert all(r["format"] == "pdf" for r in res_pdf["results"])
    assert any("libgen.li" in u and "ext%3Apdf" in u for u in seen_urls)
    assert any("welib.org" in u and "ext=pdf" in u for u in seen_urls)
    assert not any("gutendex.com" in u for u in seen_urls)
    assert any("archive.org/advancedsearch.php" in u and "Text+PDF" in u for u in seen_urls)
    archive_hit = next(r for r in res_pdf["results"] if r["source"] == "archive")
    assert archive_hit["format"] == "pdf"

    # Format mis-detection guard: "Mastering PDF Workflows" tagged as epub must NOT appear as pdf
    welib_hits = prober._parse_annas_like_html(
        '<div class="card"><a href="/md5/3333333333333333333333333333333c"><h3>Mastering PDF Workflows</h3></a><div>English [en], epub, 1.5 MB, 2023</div></div>',
        "https://welib.org",
        "welib",
    )
    assert len(welib_hits) == 1
    assert welib_hits[0]["format"] == "epub"

    # Gutenberg supports txt when explicitly requested
    seen_urls.clear()
    res_txt = asyncio.run(prober.search_books("alice", sources=["gutenberg"], formats=["txt"]))
    assert res_txt["count"] == 1
    assert res_txt["results"][0]["format"] == "txt"
    assert any("gutendex.com" in u and "mime_type=text%2Fplain" in u for u in seen_urls)


def test_mirror_prober_category_and_33_language_support(monkeypatch):
    import urllib.parse

    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [],
            "welib": [{"url": "https://welib.org", "latency_ms": 20, "healthy": True, "ddos_guard": False}],
            "annas": [],
            "gutenberg": [{"url": "https://gutendex.com", "latency_ms": 30, "healthy": True}],
            "archive": [{"url": "https://archive.org", "latency_ms": 40, "healthy": True}],
        },
        "flat_mirrors": {
            "libgen": [],
            "welib": ["https://welib.org"],
            "annas": [],
            "gutenberg": ["https://gutendex.com"],
            "archive": ["https://archive.org"],
        },
    }
    prober._last_updated = 9999999999
    seen_urls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        seen_urls.append(url)
        if "gutendex.com" in url:
            return httpx.Response(200, json={"count": 0, "results": []})
        if "archive.org" in url:
            return httpx.Response(200, json={"response": {"docs": [
                {"identifier": "untagged_book", "title": "Untagged", "language": "", "format": ["EPUB"]},
                {"identifier": "danish_book", "title": "Danish Comic", "language": "Danish", "format": ["Comic Book ZIP"]},
            ]}})
        return httpx.Response(200, text="<html></html>")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    # all_books omits content= on WeLib; Japanese maps to ja on WeLib & Gutenberg
    asyncio.run(prober.search_books("novel", category="all_books", languages=["japanese"]))
    welib_url = next(u for u in seen_urls if "welib.org" in u)
    assert "content=" not in welib_url
    assert "lang=ja" in welib_url
    gutenberg_url = next(u for u in seen_urls if "gutendex.com" in u)
    assert "languages=ja" in gutenberg_url

    # Comic category + Danish language on Archive uses collection:comics & expanded language:(dan OR Danish OR da)
    # and drops untagged Archive results
    seen_urls.clear()
    res_comic = asyncio.run(prober.search_books("valhalla", category="comic", languages=["danish"], sources=["archive"]))
    archive_url = urllib.parse.unquote_plus(next(u for u in seen_urls if "archive.org" in u))
    assert "collection:comics" in archive_url
    assert "dan OR Danish OR da" in archive_url
    assert res_comic["count"] == 1
    assert res_comic["results"][0]["title"] == "Danish Comic"
    assert res_comic["results"][0]["format"] == "cbz"

    # Arabic maps to ar on WeLib
    seen_urls.clear()
    asyncio.run(prober.search_books("history", category="nonfiction", languages=["arabic"], sources=["welib"]))
    welib_ar = next(u for u in seen_urls if "welib.org" in u)
    assert "content=book_nonfiction" in welib_ar
    assert "lang=ar" in welib_ar


def test_mirror_prober_skips_ddg_welib_in_default_search(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [{"url": "https://libgen.li", "latency_ms": 20, "healthy": True}],
            "welib": [{"url": "https://welib.org", "latency_ms": 25, "healthy": True, "ddos_guard": True}],
            "annas": [],
            "gutenberg": [],
            "archive": [],
        },
        "flat_mirrors": {
            "libgen": ["https://libgen.li"],
            "welib": ["https://welib.org"],
            "annas": [],
            "gutenberg": [],
            "archive": [],
        },
    }
    prober._last_updated = 9999999999
    seen_urls: list[str] = []

    async def mock_get(self, url: str, **kwargs):
        seen_urls.append(url)
        return httpx.Response(200, text="<html></html>")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    # Default multi-source search skips DDG-flagged WeLib
    asyncio.run(prober.search_books("test"))
    assert not any("welib.org" in u for u in seen_urls)

    # Explicit sources=["welib"] still tries it
    seen_urls.clear()
    asyncio.run(prober.search_books("test", sources=["welib"]))
    assert any("welib.org" in u for u in seen_urls)


def test_direct_download_persists_in_sqlite_across_instances(monkeypatch):
    prober_1 = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober_1._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [],
            "welib": [],
            "annas": [],
            "gutenberg": [{"url": "https://gutendex.com", "latency_ms": 30, "healthy": True}],
            "archive": [],
        },
        "flat_mirrors": {
            "libgen": [],
            "welib": [],
            "annas": [],
            "gutenberg": ["https://gutendex.com"],
            "archive": [],
        },
    }
    prober_1._last_updated = 9999999999

    async def mock_get(self, url: str, **kwargs):
        if "gutendex.com" in url:
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 1342,
                            "title": "Pride and Prejudice",
                            "authors": [{"name": "Austen, Jane"}],
                            "languages": ["en"],
                            "formats": {"application/epub+zip": "https://www.gutenberg.org/ebooks/1342.epub3.images"},
                        }
                    ],
                },
            )
        return httpx.Response(404, text="")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober_1.search_books("pride and prejudice", sources=["gutenberg"]))
    assert res["count"] == 1
    md5 = res["results"][0]["md5"]

    # Simulate server restart with a fresh MirrorProberService (empty in-memory cache)
    prober_2 = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    assert md5 not in prober_2._direct_downloads
    ticket = asyncio.run(prober_2.resolve_download_ticket(md5))
    assert ticket["status"] == "ok"
    assert ticket["source"] == "gutenberg"
    assert ticket["download_url"] == "https://www.gutenberg.org/ebooks/1342.epub3.images"


def test_api_search_ext_filter_param(monkeypatch):
    from ordpresse.web.auth import create_session_token

    client = TestClient(app)
    db = Database()
    raw_key, _ = db.create_api_key("Ext Filter Tester")
    captured: list[list[str] | None] = []

    async def mock_search_books(self, query, category="all_books", languages=None, sources=None, formats=None, **kwargs):
        captured.append(formats)
        return {
            "status": "ok",
            "query": query,
            "category": category,
            "languages": languages or [],
            "formats": formats or [],
            "count": 0,
            "results": [],
            "sources_queried": sources or [],
            "sources_used": [],
        }

    monkeypatch.setattr(MirrorProberService, "search_books", mock_search_books)

    r1 = client.get(
        "/api/v1/koreader/lookup?action=annas_search&q=frankenstein&ext=epub&ext=pdf",
        headers={"X-API-Key": raw_key},
    )
    assert r1.status_code == 200
    assert captured[-1] == ["epub", "pdf"]

    client.cookies.set("ordpresse_session", create_session_token(db))
    r2 = client.get("/api/v1/store/search?q=batman&ext=cbz,cbr")
    assert r2.status_code == 200
    assert captured[-1] == ["cbz", "cbr"]

    r3 = client.get("/api/v1/store/search?q=batman&ext=all")
    assert r3.status_code == 200
    assert captured[-1] is None


def test_luajit21_scraper_extensions_and_all_books_params(tmp_path):
    from pathlib import Path
    import importlib.util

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

        -- 1. Title containing "PDF" on an EPUB item must NOT misclassify as pdf
        local tricky_html = [[
        <div class="card">
          <a href="/md5/99998888777766665555444433332222"><h3>Mastering PDF (2nd Ed)</h3></a>
          <div class="italic">Jane Doe</div>
          <div>English [en], epub, 1.2 MB, 2024</div>
        </div>
        ]]
        local p1 = Scraper.parseAnnasHtml(tricky_html, "https://welib.org", "welib")
        assert(#p1 == 1 and p1[1].format == "epub", "Expected epub, got " .. tostring(p1[1] and p1[1].format))

        -- 2. cbr / fb2 / djvu detection
        local djvu_html = [[
        <div class="card">
          <a href="/md5/88887777666655554444333322221111"><h3>Old Scan</h3></a>
          <div class="italic">Archivist</div>
          <div>Russian [ru], djvu, 4.5 MB, 1965</div>
        </div>
        ]]
        local p2 = Scraper.parseAnnasHtml(djvu_html, "https://welib.org", "welib")
        assert(#p2 == 1 and p2[1].format == "djvu", "Expected djvu, got " .. tostring(p2[1] and p2[1].format))

        -- 3. Scraper.search reads Config.getSearchExtensions() and forwards &ext= to Ordpresse server
        local captured_cmds = {}
        local orig_popen = io.popen
        io.popen = function(cmd, mode)
            table.insert(captured_cmds, cmd)
            return {
                read = function() return '{"status":"ok","results":[{"title":"Found","format":"epub","md5":"1234567890abcdef1234567890abcdef"}]}' end,
                close = function() return true end,
            }
        end
        package.loaded["annas.config"] = {
            getSearchCategory = function() return "all_books" end,
            getSearchLanguages = function() return { "danish" } end,
            getSearchExtensions = function() return { "EPUB", "MOBI" } end,
            getSearchOrder = function() return {} end,
        }
        Scraper.getOrdpresseConfig = function()
            return { endpoint_url = "https://ordpresse.example/api/v1/koreader/lookup", api_key = "testkey" }
        end
        local res = Scraper.search("Pippi")
        io.popen = orig_popen
        assert(#res == 1)
        assert(#captured_cmds >= 1)
        assert(captured_cmds[1]:find("&ext=epub", 1, true) ~= nil, "Missing &ext=epub in: " .. captured_cmds[1])
        assert(captured_cmds[1]:find("&ext=mobi", 1, true) ~= nil, "Missing &ext=mobi in: " .. captured_cmds[1])
        assert(captured_cmds[1]:find("&lang=danish", 1, true) ~= nil)
        """
    )


def test_mirror_prober_title_relevance_and_source_status(monkeypatch):
    prober = MirrorProberService(ttl_seconds=3600, timeout=1.0)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [{"url": "https://libgen.li", "latency_ms": 20, "healthy": True}],
            "welib": [{"url": "https://welib.org", "latency_ms": 30, "healthy": True, "ddos_guard": True}],
            "annas": [{"url": "https://annas-archive.pk", "latency_ms": 999, "healthy": False, "ddos_guard": False}],
            "gutenberg": [{"url": "https://gutendex.com", "latency_ms": 40, "healthy": True}],
            "archive": [{"url": "https://archive.org", "latency_ms": 50, "healthy": True}],
        },
        "flat_mirrors": {
            "libgen": ["https://libgen.li"],
            "welib": ["https://welib.org"],
            "annas": [],
            "gutenberg": ["https://gutendex.com"],
            "archive": ["https://archive.org"],
        },
    }
    prober._last_updated = 9999999999

    sample_html = """
    <table id="tablelibgen">
      <tr>
        <td><a href="edition.php?id=1">A Study of Modern Gothic Monsters</a></td>
        <td>Someone Else</td><td>Pub</td><td>2020</td><td>English</td><td>200</td><td>1 MB</td><td>epub</td>
        <td><a href="ads.php?md5=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1">get</a></td>
      </tr>
      <tr>
        <td><a href="edition.php?id=2">Frankenstein</a></td>
        <td>Mary Shelley</td><td>Penguin</td><td>1818</td><td>English</td><td>280</td><td>1 MB</td><td>epub</td>
        <td><a href="ads.php?md5=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb2">get</a></td>
      </tr>
    </table>
    """

    async def mock_get(self, url: str, **kwargs):
        if "libgen.li" in url:
            return httpx.Response(200, text=sample_html)
        if "archive.org" in url:
            return httpx.Response(200, json={"response": {"docs": []}})
        return httpx.Response(404, text="")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    # Search for PDF: Gutenberg skipped_format, WeLib ddg, Anna offline, LibGen ok, Archive empty
    res_pdf = asyncio.run(prober.search_books("Frankenstein", category="all_books", formats=["pdf"]))
    assert res_pdf["source_status"]["gutenberg"] == "skipped_format"
    assert res_pdf["source_status"]["welib"] == "ddg"
    assert res_pdf["source_status"]["annas"] == "offline"
    assert res_pdf["source_status"]["libgen"] == "ok"
    assert res_pdf["source_status"]["archive"] == "empty"

    # Search exact title: "Frankenstein" must rank ahead of loose partial match
    res_title = asyncio.run(prober.search_books("Frankenstein", category="all_books", sources=["libgen"]))
    assert res_title["count"] == 2
    assert res_title["results"][0]["title"] == "Frankenstein"
    assert res_title["source_status"] == {"libgen": "ok"}


def test_luajit21_scraper_zero_result_no_fallthrough_and_source_tag(tmp_path):
    from pathlib import Path
    import importlib.util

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

        -- 1. Server returning {"status":"ok","results":[]} must return {} immediately without client-side curl
        local exec_curl_calls = 0
        local captured_cmds = {}
        Scraper.execCurl = function()
            exec_curl_calls = exec_curl_calls + 1
            return "<table></table>"
        end
        local orig_popen = io.popen
        io.popen = function(cmd, mode)
            table.insert(captured_cmds, cmd)
            return {
                read = function() return '{"status":"ok","count":0,"results":[]}' end,
                close = function() return true end,
            }
        end
        package.loaded["annas.config"] = {
            getSearchCategory = function() return "all_books" end,
            getSearchLanguages = function() return {} end,
            getSearchExtensions = function() return {} end,
            getSearchOrder = function() return {} end,
            getSearchSource = function() return "welib" end,
        }
        Scraper.getOrdpresseConfig = function()
            return { endpoint_url = "https://ordpresse.example/api/v1/koreader/lookup", api_key = "k" }
        end
        local empty_res = Scraper.search("NonexistentBookXYZ")
        io.popen = orig_popen
        assert(type(empty_res) == "table" and #empty_res == 0)
        assert(exec_curl_calls == 0, "Expected 0 client-side execCurl calls on clean server empty response, got " .. tostring(exec_curl_calls))
        assert(#captured_cmds == 1 and captured_cmds[1]:find("&source=welib", 1, true) ~= nil, "Missing &source=welib in: " .. tostring(captured_cmds[1]))

        -- 2. Ui.createBookMenuItem shows source tag for non-LibGen sources while leaving LibGen unchanged
        local u = require("util")
        u.htmlEntitiesToUtf8 = u.htmlEntitiesToUtf8 or function(s) return s end
        u.trim = u.trim or function(s) return tostring(s or ""):match("^%s*(.-)%s*$") end
        package.loaded["annas.gettext"] = function(s) return s end
        package.loaded["annas.config"] = {
            getSearchExtensions = function() return {} end,
            getSearchOrderName = function() return "Most Relevant" end,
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
        package.loaded["annas.menu"] = { new = function(_, o) return o end }

        local Ui = dofile("src/ordpresse/vendor/annas-fetch.koplugin/annas/ui.lua")
        local g_item = Ui.createBookMenuItem({
            title = "Frankenstein",
            author = "Mary Shelley",
            format = "epub",
            source = "gutenberg",
        }, { ui = {} })
        assert(g_item.mandatory == "EPUB \u{00B7} Gutenberg", "Got Gutenberg mandatory: " .. tostring(g_item.mandatory))

        local l_item = Ui.createBookMenuItem({
            title = "Lykke-Per",
            author = "Henrik Pontoppidan",
            format = "epub",
            source = "libgen",
        }, { ui = {} })
        assert(l_item.mandatory == "EPUB", "Expected LibGen mandatory without suffix, got: " .. tostring(l_item.mandatory))
        """
    )





