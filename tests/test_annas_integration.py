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
    assert res.headers["x-plugin-version"] == "1.2.15-ordpresse"
    assert 'filename="annas-fetch.koplugin.zip"' in res.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(res.content), "r") as zf:
        names = zf.namelist()
        assert "annas-fetch.koplugin/_meta.lua" in names
        assert "annas-fetch.koplugin/main.lua" in names
        assert "annas-fetch.koplugin/annas/ota.lua" in names
        assert "annas-fetch.koplugin/src/scraper.lua" in names

        meta = zf.read("annas-fetch.koplugin/_meta.lua").decode("utf-8")
        assert "1.2.15-ordpresse" in meta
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





