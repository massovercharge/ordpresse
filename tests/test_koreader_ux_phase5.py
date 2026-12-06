"""LuaJIT 2.1 VM tests for KOReader Plugin UX Improvements (v1.6.0-ux)."""

from __future__ import annotations

import json as py_json
from pathlib import Path
import sqlite3
import sys
import zipfile

from ordpresse.db import Database

sys.path.insert(0, str(Path(__file__).parent))
from test_lua_vm_v160 import KOReaderTestEnv, _lua_to_py


class KOReaderUXTestEnv(KOReaderTestEnv):
    """Extends KOReaderTestEnv with UX widget shims (Menu, Dispatcher, BottomContainer, TextBoxWidget, settings, offline toggle)."""

    def __init__(self, tmp_path: Path, client=None, api_key: str = "", device_name: str = "Kindle UX"):
        self.online = True
        self.wifi_disabled_count = 0
        self.http_calls: list[tuple[str, str, dict]] = []
        self.reader_settings: dict[str, object] = {}
        self.dispatcher_actions: dict[str, dict] = {}
        super().__init__(tmp_path, client=client, api_key=api_key, device_name=device_name)

    def _py_http_request(self, req_url: str, method: str, headers_tbl, body_str):
        headers = {}
        if headers_tbl is not None:
            for k, v in headers_tbl.items():
                headers[str(k)] = str(v)
        self.http_calls.append(((method or "GET").upper(), req_url, headers))
        if not self.online:
            return "connection refused", b"", self.lua.table_from({})
        return super()._py_http_request(req_url, method, headers_tbl, body_str)

    def _install_koreader_shims(self):
        super()._install_koreader_shims()
        env = self

        def py_sqlite_open_rw(db_path: str, mode: str = "rw"):
            conn = sqlite3.connect(db_path)

            def exec_sql(_self_obj, sql: str):
                conn.executescript(sql)
                conn.commit()
                return True

            def prepare(_self_obj, sql: str):
                bound_args: list[object] = []
                cur = None

                def bind(_stmt, *args):
                    nonlocal bound_args
                    bound_args = list(args)
                    return _stmt

                def step(_stmt):
                    nonlocal cur
                    if cur is None:
                        cur = conn.execute(sql, bound_args)
                        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE")):
                            conn.commit()
                    row = cur.fetchone()
                    if row is None:
                        return None
                    return env.lua.table_from(list(row))

                def rows_iter(_stmt):
                    nonlocal cur
                    if cur is None:
                        cur = conn.execute(sql, bound_args)
                    rows_list = cur.fetchall()
                    idx = 0

                    def nxt(*_args):
                        nonlocal idx
                        if idx >= len(rows_list):
                            return None
                        r = rows_list[idx]
                        idx += 1
                        return env.lua.table_from(list(r))

                    return nxt

                def close_stmt(_stmt):
                    if cur is not None:
                        cur.close()

                return env.lua.table_from({
                    "bind": bind,
                    "step": step,
                    "rows": rows_iter,
                    "close": close_stmt,
                })

            return env.lua.table_from({
                "exec": exec_sql,
                "prepare": prepare,
                "close": lambda _self_obj: conn.close(),
            })

        def py_is_online():
            return env.online

        def py_disable_wifi():
            env.wifi_disabled_count += 1

        def py_read_setting(_self, key: str):
            return env.reader_settings.get(str(key))

        def py_save_setting(_self, key: str, val):
            env.reader_settings[str(key)] = val

        def py_is_true(_self, key: str):
            return bool(env.reader_settings.get(str(key)))

        def py_flip(_self, key: str):
            k = str(key)
            env.reader_settings[k] = not bool(env.reader_settings.get(k))
            return env.reader_settings[k]

        def py_register_action(action_id: str, spec):
            env.dispatcher_actions[str(action_id)] = _lua_to_py(spec)

        g = self.lua.globals()
        g._PY_SQLITE_OPEN = py_sqlite_open_rw
        g._PY_IS_ONLINE = py_is_online
        g._PY_DISABLE_WIFI = py_disable_wifi
        g._PY_READ_SETTING = py_read_setting
        g._PY_SAVE_SETTING = py_save_setting
        g._PY_IS_TRUE = py_is_true
        g._PY_FLIP_SETTING = py_flip
        g._PY_REGISTER_ACTION = py_register_action

        self.lua.execute(
            """
            local function makeUxWidgetClass(kind)
                local cls = { _kind = kind }
                cls.__index = cls
                function cls:new(o)
                    o = o or {}
                    o._kind = kind
                    return setmetatable(o, self)
                end
                function cls:extend(o)
                    o = o or {}
                    o.__index = o
                    return setmetatable(o, { __index = self })
                end
                return cls
            end

            package.loaded["ui/widget/menu"] = makeUxWidgetClass("Menu")
            package.loaded["ui/widget/container/bottomcontainer"] = makeUxWidgetClass("BottomContainer")
            package.loaded["ui/widget/textboxwidget"] = makeUxWidgetClass("TextBoxWidget")
            package.loaded["docsettings"] = {
                getSidecarDir = function(_, doc_path) return tostring(doc_path) .. ".sdr" end,
            }
            local ltn12 = package.loaded["ltn12"]
            if ltn12 and ltn12.source and not ltn12.source.file then
                ltn12.source.file = function(fh)
                    return function()
                        local chunk = fh:read(4096)
                        if not chunk then
                            pcall(function() fh:close() end)
                            return nil
                        end
                        return chunk
                    end
                end
            end

            package.loaded["dispatcher"] = {
                registerAction = function(self, id, spec)
                    _PY_REGISTER_ACTION(id, spec)
                end,
            }

            package.loaded["ui/network/manager"] = {
                isConnected = function() return _PY_IS_ONLINE() end,
                runWhenConnected = function(_, cb)
                    if cb then cb() end
                end,
                willRerunWhenOnline = function() return false end,
                disableWifi = function() _PY_DISABLE_WIFI() end,
                turnOffWifi = function() _PY_DISABLE_WIFI() end,
            }

            G_reader_settings = {
                readSetting = _PY_READ_SETTING,
                saveSetting = _PY_SAVE_SETTING,
                isTrue = _PY_IS_TRUE,
                flipNilOrFalse = _PY_FLIP_SETTING,
            }

            -- Udvid lfs.dir for MultiConfirm / directory listing hvis nødvendigt
            local ok_lfs, lfs = pcall(require, "libs/libkoreader-lfs")
            if ok_lfs and lfs and not lfs.dir then
                lfs.dir = function() return function() return nil end, nil end
            end
            """
        )


def test_menu_consolidation_dispatcher_and_opds_dedup(tmp_path, client):
    """Test 1: Ordpresse bruger én ordpresse_hub undermenu, registrerer Dispatcher, og OPDS undgår duplikat."""
    db = Database()
    raw_key, _ = db.create_api_key("UX Menu Kindle")
    env = KOReaderUXTestEnv(tmp_path, client=client, api_key=raw_key)

    ordpresse = env.load_ordpresse_plugin()
    ordpresse.init(ordpresse)

    # Hovedmenu må kun have én ordpresse_hub-post med alle undermenuer
    menu_items = env.lua.table_from({})
    ordpresse.addToMainMenu(ordpresse, menu_items)
    py_menu = _lua_to_py(menu_items)
    assert list(py_menu.keys()) == ["ordpresse_hub"]
    sub_texts = [item["text"] for item in py_menu["ordpresse_hub"]["sub_item_table"]]
    assert any("Manuelt ordopslag" in t for t in sub_texts)
    assert any("Ordpresse Butik" in t for t in sub_texts)
    assert any("OPDS" in t for t in sub_texts)
    assert any("Diagnostik" in t for t in sub_texts)
    assert any("Sluk Wi-Fi automatisk" in t for t in sub_texts)

    # Toggle for auto-disable Wi-Fi via menu callback
    wifi_item = py_menu["ordpresse_hub"]["sub_item_table"][-1]
    assert wifi_item["checked_func"]() is False
    wifi_item["callback"]()
    assert wifi_item["checked_func"]() is True
    assert env.reader_settings["ordpresse_auto_disable_wifi"] is True

    # Dispatcher-handlinger er registreret
    assert "ordpresse_lookup_manual" in env.dispatcher_actions
    assert "ordpresse_open_store" in env.dispatcher_actions
    assert "ordpresse_diagnostics" in env.dispatcher_actions

    # Indlæs OPDS-pluginet nu hvor ordpresse.bridge er aktiv -> ingen duplikat i hovedmenuen!
    opds_cls = env.lua.eval('dofile("src/ordpresse/vendor/ordpresse_opds.koplugin/main.lua")')
    opds = opds_cls.new(opds_cls, env.lua.table_from({
        "ui": env.lua.table_from({"menu": env.lua.table_from({"registerToMainMenu": lambda *a: None})}),
    }))
    opds.init(opds)
    assert "ordpresse_opds_sync" in env.dispatcher_actions

    opds_menu = env.lua.table_from({})
    opds.addToMainMenu(opds, opds_menu)
    assert _lua_to_py(opds_menu) == {}

    # Legacy ordpresse_opds (v1.0.0 uden bridge-tjek) skal undertrykkes uanset rækkefølge:
    # 1) Legacy kører FØR Ordpresse: ordpresse_opds_sync ryddes af Ordpresse:addToMainMenu
    legacy_before = env.lua.table_from({
        "name": "ordpresse_opds",
        "addToMainMenu": lambda self_obj, mi: mi.__setitem__("ordpresse_opds_sync", env.lua.table_from({"text": "[?] Ordpresse: Forbind OPDS Bogkatalog"})),
    })
    menu_before = env.lua.table_from({})
    legacy_before.addToMainMenu(legacy_before, menu_before)
    assert "ordpresse_opds_sync" in _lua_to_py(menu_before)
    ordpresse.addToMainMenu(ordpresse, menu_before)
    assert "ordpresse_opds_sync" not in _lua_to_py(menu_before)

    # 2) Legacy kører EFTER Ordpresse: addToMainMenu på legacy-widget i registered_widgets / ui.ordpresse_opds deaktiveres
    legacy_after = env.lua.table_from({
        "name": "ordpresse_opds",
        "addToMainMenu": lambda self_obj, mi: mi.__setitem__("ordpresse_opds_sync", env.lua.table_from({"text": "[?] Ordpresse: Forbind OPDS Bogkatalog"})),
    })
    legacy_ui_field = env.lua.table_from({
        "name": "ordpresse_opds",
        "addToMainMenu": lambda self_obj, mi: mi.__setitem__("ordpresse_opds_sync", env.lua.table_from({"text": "[?] Ordpresse: Forbind OPDS Bogkatalog"})),
    })
    ordpresse.ui = env.lua.table_from({
        "ordpresse_opds": legacy_ui_field,
        "menu": env.lua.table_from({
            "registerToMainMenu": lambda *a: None,
            "registered_widgets": env.lua.table_from([legacy_after]),
        }),
    })
    menu_after = env.lua.table_from({})
    ordpresse.addToMainMenu(ordpresse, menu_after)
    legacy_after.addToMainMenu(legacy_after, menu_after)
    legacy_ui_field.addToMainMenu(legacy_ui_field, menu_after)
    assert "ordpresse_opds_sync" not in _lua_to_py(menu_after)


def test_local_dict_cache_viewer_actions_vocab_builder_and_diagnostics(tmp_path, client):
    """Test 2: Enhedslokal ordbogscache, direkte TextViewer-handlinger -> Glosebog & Opdater, samt Diagnostik."""
    db = Database()
    raw_key, _ = db.create_api_key("UX Dict Kindle")
    env = KOReaderUXTestEnv(tmp_path, client=client, api_key=raw_key)
    ordpresse = env.load_ordpresse_plugin()

    # 1. Første opslag rammer FastAPI TestClient og skriver til ordpresse_dict_cache.json
    ordpresse.performLookup(ordpresse, "hej")
    assert any("/api/v1/koreader/lookup?q=hej" in url for _, url, _ in env.http_calls)

    cache_file = env.data_dir / "cache" / "ordpresse_dict_cache.json"
    assert cache_file.is_file()
    cache_json = py_json.loads(cache_file.read_text(encoding="utf-8"))
    assert "hej" in cache_json["entries"]

    first_viewer = next(w["widget"] for w in reversed(env.shown_widgets) if w["kind"] == "TextViewer")
    btn_row = _lua_to_py(first_viewer["buttons_table"])[0]
    btn_labels = [b["text"] for b in btn_row]
    assert btn_labels == ["[+] Gem i Glosebog", "[Ord] Slå andet ord op", "[↻] Opdater"]

    # Klik på [+] Gem i Glosebog -> skal gemmes i settings/vocabulary_builder.sqlite3
    btn_row[0]["callback"]()
    vb_path = env.settings_dir / "vocabulary_builder.sqlite3"
    assert vb_path.is_file()
    conn = sqlite3.connect(str(vb_path))
    words = [r[0] for r in conn.execute("SELECT word FROM vocabulary").fetchall()]
    conn.close()
    assert "hej" in words

    # 2. Andet opslag skal bruge enhedslokal cache med 0 HTTP-kald!
    calls_before = len(env.http_calls)
    env.shown_widgets.clear()
    ordpresse.performLookup(ordpresse, "hej")
    assert len(env.http_calls) == calls_before
    cached_viewer = next(w["widget"] for w in reversed(env.shown_widgets) if w["kind"] == "TextViewer")
    assert "Lokal Cache" in str(cached_viewer["title"])

    # Klik på [↻] Opdater tvinger friskt online-kald (force_online = true)
    refresh_row = _lua_to_py(cached_viewer["buttons_table"])[0]
    refresh_row[2]["callback"]()
    assert len(env.http_calls) == calls_before + 1

    # 3. Diagnostik-visning viser TLS, ping i ms, cache-tæller og kø-tællere
    env.shown_widgets.clear()
    ordpresse.showDiagnosticsDialog(ordpresse)
    diag = next(w["widget"] for w in reversed(env.shown_widgets) if w["kind"] == "TextViewer")
    diag_txt = str(diag["text"])
    assert "[i] Ordpresse Diagnostik" in str(diag["title"])
    assert "Lokal ordbogscache: 1 / 400 ord" in diag_txt
    assert "Server-ping: OK (" in diag_txt
    assert "ms)" in diag_txt
    assert "Ventende læsestatus (KoSync): 0" in diag_txt


def test_paginated_store_menu_category_filter_and_multi_install(tmp_path, client):
    """Test 3: Butikken bruger pagineret Menu, kategorifiltre og 'Fortsæt i Butik' uden tvungen genstart."""
    db = Database()
    raw_key, _ = db.create_api_key("UX Store Kindle")
    env = KOReaderUXTestEnv(tmp_path, client=client, api_key=raw_key)
    ordpresse = env.load_ordpresse_plugin()

    ordpresse.openPluginStore(ordpresse)
    assert env.shown_widgets[-1]["kind"] == "Menu"
    store_menu = env.shown_widgets[-1]["widget"]
    all_items = _lua_to_py(store_menu["item_table"])

    # Kategorifiltre og højrestillet mandatory-status
    cat_patches = next(it for it in all_items if "Kategori: Patches" in it["text"])
    all_pkg_rows = [it for it in all_items if "Kategori:" not in it["text"]]
    assert len(all_pkg_rows) >= 2
    assert all(it.get("mandatory") for it in all_pkg_rows)

    # Skift til "Patches" -> filtrerer ned til kun patches
    env.shown_widgets.clear()
    cat_patches["callback"]()
    filtered_menu = env.shown_widgets[-1]["widget"]
    filtered_items = _lua_to_py(filtered_menu["item_table"])
    pkg_rows = [it for it in filtered_items if "Kategori:" not in it["text"]]
    assert 1 <= len(pkg_rows) < len(all_pkg_rows)
    assert any("Bundlinje" in it["text"] or "Ex Libris" in it["text"] or "Læsevisning" in it["text"] for it in pkg_rows)

    # Installer en patch -> vælg "Fortsæt i Butik" i stedet for tvungen genstart
    patch_pkg = env.lua.table_from({
        "id": "patch-clean-statusbar",
        "name": "[Patch] Typografisk Bundlinje (Statusbar)",
        "description": "Rolig bundlinje",
        "version": "1.7.0",
        "author": "Ordpresse",
        "category": "patch",
        "target_type": "patch",
        "pkg_type": "patch",
        "target_dir": "patches",
        "koplugin_name": "2-ordpresse-clean-statusbar.lua",
        "target_name": "2-ordpresse-clean-statusbar.lua",
        "can_uninstall": True,
    })
    env.shown_widgets.clear()
    ordpresse.installPlugin(ordpresse, patch_pkg)
    confirm = env.shown_widgets[-1]["widget"]
    assert confirm["cancel_text"] == "Fortsæt i Butik"
    assert env.restarted is False

    # Klik på "Fortsæt i Butik" -> genåbner butik med genstart-banner for 1 ændring!
    env.shown_widgets.clear()
    confirm["cancel_callback"]()
    reopened = env.shown_widgets[-1]["widget"]
    reopened_items = _lua_to_py(reopened["item_table"])
    assert any("Genstart KOReader nu (1 ændringer)" in it["text"] for it in reopened_items)


def test_kosync_offline_queue_flush_end_of_book_and_auto_wifi(tmp_path, client):
    """Test 4: KoSync lægger i kø offline, tømmer ved netværk, prompter ved bogslut og kan slukke Wi-Fi."""
    db = Database()
    key_a, _ = db.create_api_key("UX KoSync Kindle")
    env = KOReaderUXTestEnv(tmp_path, client=client, api_key=key_a, device_name="UX KoSync Kindle")

    # Indlæs bro først så Bridge:maybeDisableWifi() er registreret
    env.load_ordpresse_plugin()
    env.reader_settings["ordpresse_auto_disable_wifi"] = True

    kosync_cls = env.lua.eval('dofile("src/ordpresse/vendor/ordpresse-kosync.koplugin/main.lua")')
    pct_holder = [0.35]
    inst = kosync_cls.new(kosync_cls, env.lua.table_from({
        "ui": env.lua.table_from({
            "document": env.lua.table_from({
                "file": "/books/offline_test.epub",
                "getXPointer": lambda *a: "/body/DocFragment[3]/body/p[2]",
            }),
            "doc_props": env.lua.table_from({"display_title": "Offline Bog", "authors": "Forfatter"}),
            "rolling": env.lua.table_from({"getLastPercent": lambda *a: pct_holder[0]}),
        }),
    }))
    inst.init(inst)
    assert "ordpresse_kosync_push" in env.dispatcher_actions
    assert "ordpresse_kosync_pull" in env.dispatcher_actions

    # 1. Offline: onCloseDocument og opdatering koalescerer i ordpresse_sync_queue.json
    env.online = False
    inst.onCloseDocument(inst)
    pct_holder[0] = 0.55
    inst.pushProgress(inst, True, False)

    queue_file = env.settings_dir / "ordpresse_sync_queue.json"
    assert queue_file.is_file()
    q_items = py_json.loads(queue_file.read_text(encoding="utf-8"))
    assert len(q_items) == 1  # Koalesceret for samme bog!
    assert abs(float(q_items[0]["percentage"]) - 55.0) < 0.5

    # 2. Online igen -> onNetworkConnected tømmer køen mod serveren og sletter kø-filen
    env.online = True
    inst.onNetworkConnected(inst)
    assert not queue_file.exists()
    assert any(m == "PUT" and "/api/v1/koreader/sync/progress" in u for m, u, _ in env.http_calls)

    # Interaktiv push med ordpresse_auto_disable_wifi = true slukker Wi-Fi!
    wifi_before = env.wifi_disabled_count
    inst.pushProgress(inst, True, False)
    assert env.wifi_disabled_count == wifi_before + 1

    # 3. onEndOfBook viser Goodreads-prompt præcis én gang pr. bog
    env.shown_widgets.clear()
    inst.onEndOfBook(inst)
    assert len(env.shown_widgets) == 1
    assert env.shown_widgets[0]["kind"] == "ConfirmBox"
    assert "Goodreads" in str(env.shown_widgets[0]["widget"]["text"])

    inst.onEndOfBook(inst)
    assert len(env.shown_widgets) == 1  # Ignoreret pga. _finish_prompted!


def test_udklip_offline_avisen_picker_auto_read_and_bogdoktor_quotes(tmp_path, client, auth_client):
    """Test 5: Udklip offline-kø, Avisen menu-vælger + >=90% auto-læst samt Bogdoktor anførselstegn."""
    db = Database()
    raw_key, _ = db.create_api_key("UX Suite Kindle")
    env = KOReaderUXTestEnv(tmp_path, client=client, api_key=raw_key, device_name="UX Suite Kindle")
    env.load_ordpresse_plugin()

    # --- A. ordpresse-udklip offline-markør & flush ---
    udklip_cls = env.lua.eval('dofile("src/ordpresse/vendor/ordpresse-udklip.koplugin/main.lua")')
    udklip = udklip_cls.new(udklip_cls, env.lua.table_from({
        "ui": env.lua.table_from({
            "doc_props": env.lua.table_from({"display_title": "Udklip Bog", "authors": "Test"}),
            "doc_settings": env.lua.table_from({"data": env.lua.table_from({"annotations": env.lua.table_from([])})}),
        }),
    }))
    udklip.init(udklip)
    assert "ordpresse_udklip_sync" in env.dispatcher_actions

    env.online = False
    udklip.onCloseDocument(udklip)
    pending_udklip = env.settings_dir / "ordpresse_udklip_pending.json"
    assert pending_udklip.is_file()

    env.online = True
    udklip.onNetworkConnected(udklip)
    assert not pending_udklip.exists()
    assert any(m == "POST" and "/api/v1/koreader/udklip/sync" in u for m, u, _ in env.http_calls)

    # --- B. ordpresse-avisen pagineret vælger (>=2 artikler) + auto-markér læst (>=90%) ---
    art1 = auth_client.post("/api/v1/articles", json={
        "title": "UX Artikel Et",
        "author": "Weekendavisen",
        "raw_content": "Første artikelindhold med god dansk prosa.\n\nEndnu et afsnit for længdens skyld.",
    }).json()["article"]
    art2 = auth_client.post("/api/v1/articles", json={
        "title": "UX Artikel To",
        "author": "Zetland",
        "raw_content": "Anden artikelindhold med god dansk prosa.\n\nEndnu et afsnit for længdens skyld.",
    }).json()["article"]

    try:
        avisen_cls = env.lua.eval('dofile("src/ordpresse/vendor/ordpresse-avisen.koplugin/main.lua")')
        avisen = avisen_cls.new(avisen_cls, env.lua.table_from({}))
        avisen.init(avisen)
        assert "ordpresse_avisen_fetch" in env.dispatcher_actions

        env.shown_widgets.clear()
        avisen.fetchNewArticles(avisen)
        assert env.shown_widgets[-1]["kind"] == "Menu"
        menu_items = _lua_to_py(env.shown_widgets[-1]["widget"]["item_table"])
        assert len(menu_items) >= 2

        idx_file = env.data_dir / "Artikler" / ".ordpresse_articles_index.json"
        assert idx_file.is_file()
        idx_data = py_json.loads(idx_file.read_text(encoding="utf-8"))
        downloaded_path = next(p for p, meta in idx_data.items() if meta.get("md5") == art1["md5"])

        # Luk artiklen offline ved 95% læst -> sætter pending_read = true
        env.online = False
        avisen_reader = avisen_cls.new(avisen_cls, env.lua.table_from({
            "ui": env.lua.table_from({
                "document": env.lua.table_from({"file": downloaded_path}),
                "rolling": env.lua.table_from({"getLastPercent": lambda *a: 0.95}),
            }),
        }))
        avisen_reader.onCloseDocument(avisen_reader)
        idx_after_close = py_json.loads(idx_file.read_text(encoding="utf-8"))
        assert idx_after_close[downloaded_path]["pending_read"] is True

        # Online igen -> onNetworkConnected flusher POST /api/v1/koreader/articles/{md5}/read
        env.online = True
        avisen_reader.onNetworkConnected(avisen_reader)
        idx_after_flush = py_json.loads(idx_file.read_text(encoding="utf-8"))
        assert idx_after_flush[downloaded_path]["marked_read"] is True
        assert idx_after_flush[downloaded_path]["pending_read"] is False
        assert any(
            m == "POST" and f"/api/v1/koreader/articles/{art1['md5']}/read" in u
            for m, u, _ in env.http_calls
        )
    finally:
        auth_client.delete(f"/api/v1/articles/{art1['md5']}")
        auth_client.delete(f"/api/v1/articles/{art2['md5']}")

    # --- C. bogdoktor anførselstegn toggle + X-Laundry-Quote-Style header ---
    epub_path = env.tmp_path / "quote_test.epub"
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr("OEBPS/content.opf", '<?xml version="1.0"?><package version="2.0"><metadata><dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">Test</dc:title><dc:language xmlns:dc="http://purl.org/dc/elements/1.1/">da</dc:language></metadata><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
        zf.writestr("OEBPS/ch1.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>"Hej" sagde hun.</p></body></html>')

    bogdoktor_cls = env.lua.eval('dofile("src/ordpresse/vendor/bogdoktor.koplugin/main.lua")')
    bog = bogdoktor_cls.new(bogdoktor_cls, env.lua.table_from({
        "ui": env.lua.table_from({
            "menu": env.lua.table_from({"registerToMainMenu": lambda *a: None}),
            "document": env.lua.table_from({"file": str(epub_path)}),
            "rolling": env.lua.table_from({"getLastPercent": lambda *a: 0.1, "onGotoPercent": lambda *a: None}),
            "doc_settings": env.lua.table_from({"saveSetting": lambda *a: None, "flush": lambda *a: None}),
            "reloadDocument": lambda *a: None,
        }),
    }))
    bog.init(bog)
    assert "bogdoktor_quick_clean" in env.dispatcher_actions
    assert bog.getQuoteStyle(bog) == "guillemets"
    assert bog.toggleQuoteStyle(bog) == "baseline"
    assert env.reader_settings["ordpresse_laundry_quote_style"] == "baseline"

    bog.runRemoteLaundry(bog, bog.loadOrdpresseConfig(bog), str(epub_path), False)
    laundry_calls = [hdrs for m, u, hdrs in env.http_calls if "/api/v1/koreader/laundry" in u]
    assert len(laundry_calls) >= 1
    assert laundry_calls[-1].get("X-Laundry-Quote-Style") == "baseline"


def test_exlibris_screensaver_uses_bottom_container_and_textboxwidget(tmp_path):
    """Test 6: Ex Libris screensaver-patch bruger BottomContainer + TextBoxWidget og bevarer child-layout."""
    env = KOReaderUXTestEnv(tmp_path)
    res = env.lua.execute(
        """
        package.loaded["ffi/blitbuffer"] = { COLOR_WHITE = 1, COLOR_BLACK = 0 }
        package.loaded["device"] = { screen = { scaleBySize = function(_, v) return v end, getWidth = function() return 1072 end, getSize = function() return { w = 1072, h = 1448 } end } }
        package.loaded["ui/font"] = { getFace = function(_, n, s) return { n, s } end }
        local function wcls(t)
            local c = { _wtype = t }
            function c:new(o) o = o or {}; o._wtype = t; return setmetatable(o, { __index = c }) end
            return c
        end
        package.loaded["ui/widget/container/centercontainer"] = wcls("CenterContainer")
        package.loaded["ui/widget/container/bottomcontainer"] = wcls("BottomContainer")
        package.loaded["ui/widget/container/framecontainer"] = wcls("FrameContainer")
        package.loaded["ui/widget/overlapgroup"] = wcls("OverlapGroup")
        package.loaded["ui/widget/textwidget"] = wcls("TextWidget")
        package.loaded["ui/widget/textboxwidget"] = wcls("TextBoxWidget")
        package.loaded["ui/widget/verticalgroup"] = wcls("VerticalGroup")
        package.loaded["ui/widget/verticalspan"] = wcls("VerticalSpan")
        local Screensaver = { show = function(self) self.screensaver_widget = { _orig = true } end }
        package.loaded["ui/screensaver"] = Screensaver

        dofile("src/ordpresse/vendor/patches/2-ordpresse-exlibris-screensaver.lua")

        local ss = {
            ui = {
                document = {},
                doc_props = { display_title = "En meget lang dansk roman om livet på heden", authors = "Steen Steensen Blicher" },
                rolling = { getLastPercent = function() return 0.67 end },
            },
        }
        Screensaver.show(ss)
        return ss.screensaver_widget[2]._wtype,
               ss.screensaver_widget[2][1][1][1].text,
               ss.screensaver_widget[2][1][1][3]._wtype,
               ss.screensaver_widget[2][1][1][3].text,
               ss.screensaver_widget[2][1][1][4].text
        """
    )
    container_type, header_txt, title_widget_type, title_txt, meta_txt = res
    assert container_type == "BottomContainer"
    assert header_txt == "— EX LIBRIS · ORDPRESSE —"
    assert title_widget_type == "TextBoxWidget"
    assert "Blicher" in meta_txt and "67 %" in meta_txt
    assert "hed" in title_txt
