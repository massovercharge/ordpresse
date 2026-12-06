"""Regression tests for Fase 4: KOReader Lua security/runtime fixes, Docker, packaging & public URL config."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
import httpx
import pytest

from ordpresse.db import Database
from ordpresse.web.app import app
from ordpresse.web.plugin_builder import BRIDGE_LUA, MAIN_LUA, _escape_lua_string, build_koplugin_zip
from ordpresse.web.plugin_store import StorePlugin, fetch_and_flatten_external_plugin


def _load_vm_helper():
    spec = importlib.util.spec_from_file_location(
        "test_lua_vm_v160", Path(__file__).parent / "test_lua_vm_v160.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.KOReaderTestEnv


# ---------------------------------------------------------------------------
# 1. Core Bridge & Ordpresse Plugin LuaJIT Tests
# ---------------------------------------------------------------------------


def test_luajit21_bridge_retry_allocates_fresh_buffers_and_enforces_tls(tmp_path):
    KOReaderTestEnv = _load_vm_helper()
    env = KOReaderTestEnv(tmp_path)
    lua = env.lua

    # Write a realistic ca-bundle.crt into ordpresse.koplugin so findCaFile finds it deterministically
    ca_bundle = env.plugins_dir / "ordpresse.koplugin" / "ca-bundle.crt"
    ca_bundle.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n", encoding="utf-8")

    custom_ca = tmp_path / "custom-ca.pem"
    custom_ca.write_text("-----BEGIN CERTIFICATE-----\nCUSTOM\n-----END CERTIFICATE-----\n", encoding="utf-8")

    bridge_path = str(env.plugins_dir / "ordpresse.koplugin" / "bridge.lua")
    lua.globals()._TEST_BRIDGE_PATH = bridge_path
    lua.globals()._TEST_CA_BUNDLE = str(ca_bundle)
    lua.globals()._TEST_CUSTOM_CA = str(custom_ca)
    lua.execute(
        """
        local attempts = 0
        local seen_verify = nil
        local seen_cafile = nil
        local seen_bodies = {}
        package.loaded["ssl.https"] = {
            TIMEOUT = 10,
            request = function(opts)
                attempts = attempts + 1
                seen_verify = opts.verify
                seen_cafile = opts.cafile
                local parts = {}
                if opts.source then
                    while true do
                        local c = opts.source()
                        if not c then break end
                        table.insert(parts, c)
                    end
                end
                table.insert(seen_bodies, table.concat(parts))
                if attempts == 1 then
                    if opts.sink then opts.sink("PARTIAL_") end
                    return nil, "timeout"
                end
                if opts.sink then opts.sink('{"ok":true}') end
                return 1, 200, {}
            end,
        }
        local Bridge = dofile(_TEST_BRIDGE_PATH)
        local ok, data, code = Bridge:request({
            url = "https://ordpresse.example.com/api/v1/test",
            method = "POST",
            body = '{"hello":"world"}',
        })
        assert(ok == true, "expected retry to succeed")
        assert(code == 200)
        assert(data.ok == true, "response body must not be contaminated by failed first attempt")
        assert(seen_verify == "peer", "must pass verify=peer for https")
        assert(type(seen_cafile) == "string" and seen_cafile == _TEST_CA_BUNDLE, "must pass discovered ca-bundle.crt as cafile")
        local f_check = io.open(seen_cafile, "rb")
        assert(f_check ~= nil, "seen_cafile must be readable")
        f_check:close()
        assert(seen_bodies[1] == '{"hello":"world"}' and seen_bodies[2] == '{"hello":"world"}', "retry must allocate fresh ltn12 source")

        -- Custom cafile in config overrides discovered bundle
        local tbl_custom = {}
        Bridge:applyTlsOptions(tbl_custom, { cafile = _TEST_CUSTOM_CA })
        assert(tbl_custom.verify == "peer" and tbl_custom.cafile == _TEST_CUSTOM_CA, "cfg.cafile must override default CA bundle")

        -- tls_verify = false disables peer verification
        local tbl_noverify = {}
        Bridge:applyTlsOptions(tbl_noverify, { tls_verify = false })
        assert(tbl_noverify.verify == "none", "tls_verify=false must set verify=none")

        -- Fail closed if ssl.https missing on https://
        package.loaded["ssl.https"] = false
        Bridge = dofile(_TEST_BRIDGE_PATH)
        local ok_tls, _, code_tls = Bridge:request({ url = "https://ordpresse.example.com/test" })
        assert(ok_tls == false and code_tls == "tls_unavailable", "must fail closed when ssl.https is absent")
        """
    )


def test_luajit21_embedded_lexcache_opds_preservation_sha256_and_traversal(tmp_path):
    KOReaderTestEnv = _load_vm_helper()
    env = KOReaderTestEnv(tmp_path)
    lua = env.lua
    ordpresse = env.load_ordpresse_plugin()

    # 1. Archiver iterate() + extractToMemory(entry.path) + arc:close()
    lua.globals()._TEST_ORD = ordpresse
    lua.execute(
        """
        local closed = false
        package.loaded["ffi/archiver"] = {
            Reader = {
                new = function()
                    return {
                        open = function(_, p) return true end,
                        iterate = function()
                            local done = false
                            return function()
                                if done then return nil end
                                done = true
                                return { path = "META-INF/ordpresse_lexcache.json" }
                            end
                        end,
                        extractToMemory = function(_, p)
                            assert(p == "META-INF/ordpresse_lexcache.json", "expected entry.path")
                            return '{"kjøbmand":{"headword":"Kjøbmand","pos":"sb.","definition":"handlende"}}'
                        end,
                        close = function() closed = true end,
                    }
                end,
            },
        }
        -- Reload MAIN_LUA so ok_archiver picks up mocked ffi/archiver
        local cls = dofile(_PY_DATA_DIR .. "/plugins/ordpresse.koplugin/main.lua")
        local inst = cls:new{ path = _PY_DATA_DIR .. "/plugins/ordpresse.koplugin" }
        local entry = inst:lookupInEmbeddedBookCache("/books/test.epub", "kjøbmand")
        assert(entry ~= nil and entry.headword == "Kjøbmand")
        assert(closed == true, "arc:close() must be called")
        """
    )

    # 2. OPDS catalog setup must preserve third-party /opds servers!
    lua.execute(
        """
        local saved_tables = {}
        local fake_opds = {
            servers = {
                { title = "Calibre Bibliotek", url = "http://calibre.local:8080/opds" },
            },
            catalogs = {
                { title = "Standard Ebooks", url = "https://standardebooks.org/feeds/opds" },
            },
        }
        package.loaded["luasettings"] = {
            open = function(_, path)
                return {
                    readSetting = function(_, k) return fake_opds[k] end,
                    saveSetting = function(_, k, v) saved_tables[k] = v end,
                    flush = function() end,
                }
            end,
        }
        local cls = dofile(_PY_DATA_DIR .. "/plugins/ordpresse.koplugin/main.lua")
        local inst = cls:new{ path = _PY_DATA_DIR .. "/plugins/ordpresse.koplugin" }
        local ok, _ = inst:setupOpdsCatalog()
        assert(ok == true)
        assert(#saved_tables.servers == 2, "must append Ordpresse without overwriting Calibre")
        assert(saved_tables.servers[1].title == "Calibre Bibliotek")
        assert(saved_tables.servers[2].title == "Den Danske Ordpresse")
        assert(#saved_tables.catalogs == 2, "must append Ordpresse without overwriting Standard Ebooks")
        """
    )

    # 3. downloadAndApplyUpdate rejects mismatched SHA-256
    lua.execute(
        r"""
        package.loaded["ffi/sha2"] = {
            sha256 = function(_) return string.rep("a", 64) end,
        }
        local cls = dofile(_PY_DATA_DIR .. "/plugins/ordpresse.koplugin/main.lua")
        local inst = cls:new{ path = _PY_DATA_DIR .. "/plugins/ordpresse.koplugin" }
        inst.httpGet = function()
            local fake_main = string.rep("-- lua code\n", 80) .. "return {}"
            return true, true, 200, '{"version":"9.9.9","main_lua":"' .. fake_main:gsub("\n", "\\n") .. '","sha256":"' .. string.rep("b", 64) .. '"}'
        end
        inst:downloadAndApplyUpdate("9.9.9")
        """
    )
    assert any("SHA-256" in str(w["widget"]["text"] or "") for w in env.shown_widgets)

    # 4. findPackageDest blocks malicious target_dir traversal in MAIN_LUA source
    assert "ALLOWED_PKG_DIRS" in MAIN_LUA
    assert "unzip -Z1" in MAIN_LUA


def test_luajit21_patches_varargs_and_nonmutating_statusbar(tmp_path):
    KOReaderTestEnv = _load_vm_helper()
    env = KOReaderTestEnv(tmp_path)
    lua = env.lua

    # Statusbar patch must NOT mutate the original persisted settings table reference
    lua.execute(
        """
        local orig_tbl = { items_separator = " | " }
        local ReaderFooter = {
            init = function(self) self.settings = orig_tbl end,
        }
        package.loaded["apps/reader/modules/readerfooter"] = ReaderFooter
        dofile("src/ordpresse/vendor/patches/2-ordpresse-clean-statusbar.lua")
        local footer = {}
        ReaderFooter.init(footer)
        assert(orig_tbl.items_separator == " | ", "original persisted settings table must remain untouched")
        assert(footer.settings.items_separator == "   ·   ")
        assert(footer.settings.progress_style_thin == true)

        -- Ex Libris screensaver patch closes orig_widget and shows wrapped widget
        local closed_widgets, shown_widgets = {}, {}
        package.loaded["ui/uimanager"] = {
            close = function(_, w) table.insert(closed_widgets, w) end,
            show = function(_, w) table.insert(shown_widgets, w) end,
        }
        local function mkW(kind)
            return { new = function(_, o) o._wtype = kind return o end }
        end
        package.loaded["ffi/blitbuffer"] = { COLOR_WHITE = 255, COLOR_BLACK = 0 }
        package.loaded["ui/font"] = { getFace = function(_, n, s) return n .. ":" .. tostring(s) end }
        package.loaded["ui/widget/container/centercontainer"] = mkW("CenterContainer")
        package.loaded["ui/widget/container/framecontainer"] = mkW("FrameContainer")
        package.loaded["ui/widget/overlapgroup"] = mkW("OverlapGroup")
        package.loaded["ui/widget/textwidget"] = mkW("TextWidget")
        package.loaded["ui/widget/verticalgroup"] = mkW("VerticalGroup")
        package.loaded["ui/widget/verticalspan"] = mkW("VerticalSpan")
        local orig_w = { _wtype = "OrigSS" }
        local Screensaver = { show = function(self) self.screensaver_widget = orig_w end }
        package.loaded["ui/screensaver"] = Screensaver
        dofile("src/ordpresse/vendor/patches/2-ordpresse-exlibris-screensaver.lua")
        local ss = { ui = { document = {}, doc_props = { title = "Bog" }, rolling = { getLastPercent = function() return 0.5 end } } }
        Screensaver.show(ss)
        assert(#closed_widgets == 1 and closed_widgets[1] == orig_w)
        assert(#shown_widgets == 1 and shown_widgets[1] == ss.screensaver_widget)
        """
    )


def test_luajit21_annas_fetch_security_and_fixes(tmp_path):
    KOReaderTestEnv = _load_vm_helper()
    env = KOReaderTestEnv(tmp_path)
    lua = env.lua

    scraper_src = Path("src/ordpresse/vendor/annas-fetch.koplugin/src/scraper.lua").read_text(encoding="utf-8")
    assert " -k " not in scraper_src, "curl -k must be completely removed"
    assert "/tmp/annas_cookies.txt" not in scraper_src

    lua.execute(
        r"""
        package.path = "src/ordpresse/vendor/annas-fetch.koplugin/?.lua;src/ordpresse/vendor/annas-fetch.koplugin/annas/?.lua;" .. package.path
        local Scraper = dofile("src/ordpresse/vendor/annas-fetch.koplugin/src/scraper.lua")

        -- Invalid scheme rejected before shell command
        assert(Scraper.execCurl("file:///etc/passwd", 5) == nil)
        assert(Scraper.execCurl("https://ok.example/test;rm -rf /", 5) == nil)

        -- Invalid MD5 rejected cleanly
        local res_bad = Scraper.download_book({ md5 = "not-valid-md5", title = "T" }, "/tmp")
        assert(res_bad:find("Failed", 1, true) ~= nil)

        -- force_refresh_domains returns (bool, string)
        local ok, msg = force_refresh_domains()
        assert(type(ok) == "boolean" and type(msg) == "string")

        -- Shims for multisearch_dialog dependencies
        package.loaded["ffi/blitbuffer"] = { COLOR_WHITE = 255, COLOR_BLACK = 0 }
        package.loaded["ffi/sha2"] = { md5 = function(s) return "0000" end }
        package.loaded["ui/size"] = { border = { window = 1 }, padding = { default = 5 } }
        package.loaded["ui/geometry"] = { new = function(_, o) return o or {} end }
        package.loaded["annas.gettext"] = function(s) return s end
        package.loaded["annas.cache"] = {}
        package.loaded["annas.menu"] = {}
        package.loaded["ui/widget/iconbutton"] = {}
        package.loaded["ui/widget/titlebar"] = {}
        package.loaded["ui/widget/toggleswitch"] = {}
        package.loaded["ui/widget/horizontalgroup"] = {}
        package.loaded["ui/widget/verticalgroup"] = {}
        package.loaded["ui/widget/container/framecontainer"] = {}

        -- Multisearch dialog nil guard (no crash on missing book)
        local dlg_cls = dofile("src/ordpresse/vendor/annas-fetch.koplugin/annas/multisearch_dialog.lua")
        dlg_cls.books = {}
        dlg_cls:onMenuHold({ book_index = 999 })
        """
    )


# ---------------------------------------------------------------------------
# 2. Docker, Packaging, Public URL & Store SHA-256 Verification Tests
# ---------------------------------------------------------------------------


def test_docker_packaging_and_no_hardcoded_domain(tmp_path, monkeypatch):
    # 1. Packaging completeness
    assert Path("src/ordpresse/web/__init__.py").is_file()
    assert Path(".dockerignore").is_file()
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert '"ordpresse.web"' in pyproject

    # 2. Dockerfile & compose hardening
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "USER ordpresse" in dockerfile
    assert "MANIFEST.in" in dockerfile
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert "${HOST_BIND:-127.0.0.1}:${HOST_PORT:-18088}:8088" in compose
    assert ":-ordpresse" not in compose
    assert "no-new-privileges:true" in compose

    # 3. No hardcoded ordpresse.seame.click anywhere in src/
    offenders = []
    for path in Path("src").rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            try:
                txt = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if "seame.click" in txt:
                offenders.append(str(path))
    assert offenders == [], f"Hardcoded domain left in src/: {offenders}"

    # 4. ORDPRESSE_PUBLIC_URL propagated to pages & build_koplugin_zip
    monkeypatch.setenv("ORDPRESSE_PUBLIC_URL", "https://reader.minbog.dk/")
    zip_bytes = build_koplugin_zip("Min Kindle", "ord_test123", "")
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        cfg_lua = zf.read("ordpresse.koplugin/config.lua").decode("utf-8")
        assert "ordpresse.koplugin/ca-bundle.crt" in zf.namelist()
        ca_bytes = zf.read("ordpresse.koplugin/ca-bundle.crt")
        assert b"BEGIN CERTIFICATE" in ca_bytes
    assert "https://reader.minbog.dk/api/v1/koreader/lookup" in cfg_lua

    assert "\\0" not in _escape_lua_string("abc\x00def") and "\x00" not in _escape_lua_string("abc\x00def")

    client = TestClient(app)
    res_home = client.get("/")
    assert res_home.status_code == 200
    assert "https://reader.minbog.dk" in res_home.text


def test_plugin_store_enforces_expected_sha256(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDPRESSE_DATA_DIR", str(tmp_path))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("wrapper/main.lua", "-- plugin\nreturn {}")
        zf.writestr("wrapper/_meta.lua", "return { version = '1.0' }")
    pkg_bytes = buf.getvalue()
    wrong_hash = "0" * 64

    class MockClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url, **kwargs):
            return httpx.Response(200, content=pkg_bytes, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    plugin = StorePlugin(
        id="sha-check-plug",
        name="SHA Test",
        description="Test",
        version="1.0.0",
        author="Test",
        github_repo="example/repo",
        koplugin_name="shacheck.koplugin",
        zipball_url="https://github.com/example/repo/archive/refs/heads/main.zip",
        expected_sha256=wrong_hash,
    )

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        asyncio.run(fetch_and_flatten_external_plugin(plugin))

    plugin.expected_sha256 = hashlib.sha256(pkg_bytes).hexdigest()
    res = asyncio.run(fetch_and_flatten_external_plugin(plugin))
    with zipfile.ZipFile(io.BytesIO(res)) as zf:
        assert "shacheck.koplugin/main.lua" in zf.namelist()
