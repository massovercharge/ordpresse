--[[
    Ordpresse Avisen — Web-til-EPUB ('Læs Senere' & Artikel-Henter) (v1.7.1)
    Henter nye vaskede artikel-EPUB'er fra Ordpresse-serveren ned i Artikler/ og åbner den nyeste.
    Nul konfiguration: bruger automatisk ordpresse.koplugin/config.lua.
--]]

local ConfirmBox = require("ui/widget/confirmbox")
local DataStorage = require("datastorage")
local InfoMessage = require("ui/widget/infomessage")
local NetworkMgr = require("ui/network/manager")
local ReaderUI = require("apps/reader/readerui")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local http = require("socket.http")
local json = require("json")
local lfs = require("libs/libkoreader-lfs")
local ltn12 = require("ltn12")
local util = require("util")
local _ = require("gettext")

local ok_https, https = pcall(require, "ssl.https")
local ok_url, socket_url = pcall(require, "socket.url")

local function isReadableCaFile(path)
    if type(path) ~= "string" or path == "" then return false end
    local f = io.open(path, "rb")
    if not f then return false end
    local chunk = f:read(64)
    f:close()
    return chunk ~= nil and #chunk > 0
end

local function applyTlsOptions(req_tbl, cfg)
    local bridge = package.loaded["ordpresse.bridge"] or package.loaded["ordpresse_bridge"]
    if not bridge then
        local ok_b, b = pcall(require, "ordpresse_bridge")
        if ok_b and type(b) == "table" then bridge = b end
    end
    if type(bridge) == "table" and bridge.applyTlsOptions then
        return bridge:applyTlsOptions(req_tbl, cfg or (bridge.getConfig and bridge:getConfig() or nil))
    end
    if type(cfg) == "table" and cfg.tls_verify == false then
        req_tbl.verify = "none"
        return req_tbl
    end
    local candidates = {}
    if type(cfg) == "table" and type(cfg.cafile) == "string" and cfg.cafile ~= "" then
        table.insert(candidates, cfg.cafile)
    end
    if DataStorage and DataStorage.getDataDir then
        local ok_dd, data_dir = pcall(DataStorage.getDataDir, DataStorage)
        if ok_dd and type(data_dir) == "string" and data_dir ~= "" then
            data_dir = data_dir:gsub("/+$", "")
            table.insert(candidates, data_dir .. "/plugins/ordpresse.koplugin/ca-bundle.crt")
            table.insert(candidates, data_dir .. "/data/ca-bundle.crt")
            table.insert(candidates, data_dir .. "/certs/ca-bundle.crt")
        end
    end
    table.insert(candidates, "plugins/ordpresse.koplugin/ca-bundle.crt")
    if os and os.getenv then
        local env_file = os.getenv("SSL_CERT_FILE")
        if env_file and env_file ~= "" then table.insert(candidates, env_file) end
        local env_curl = os.getenv("CURL_CA_BUNDLE")
        if env_curl and env_curl ~= "" then table.insert(candidates, env_curl) end
    end
    table.insert(candidates, "data/ca-bundle.crt")
    table.insert(candidates, "certs/ca-bundle.crt")
    table.insert(candidates, "/etc/ssl/certs/ca-certificates.crt")
    table.insert(candidates, "/etc/ssl/certs/ca-bundle.crt")
    table.insert(candidates, "/etc/pki/tls/certs/ca-bundle.crt")
    table.insert(candidates, "/etc/ssl/cert.pem")
    for _, p in ipairs(candidates) do
        if isReadableCaFile(p) then
            req_tbl.verify = "peer"
            req_tbl.cafile = p
            return req_tbl
        end
    end
    req_tbl.verify = "none"
    return req_tbl
end

local OrdpresseAvisen = WidgetContainer:extend{
    name = "ordpresse_avisen",
    is_doc_only = false,
}

function OrdpresseAvisen:init()
    if self.ui and self.ui.menu then
        self.ui.menu:registerToMainMenu(self)
    end
    self:onDispatcherRegisterActions()
end

function OrdpresseAvisen:onDispatcherRegisterActions()
    if self._dispatcher_registered then return end
    local ok_disp, Dispatcher = pcall(require, "dispatcher")
    if not ok_disp or not Dispatcher or not Dispatcher.registerAction then return end
    self._dispatcher_registered = true
    pcall(Dispatcher.registerAction, Dispatcher, "ordpresse_avisen_fetch", {
        category = "none",
        event = "OrdpresseAvisenFetch",
        title = _("Ordpresse Avisen: Hent 'Læs Senere'-artikler"),
        general = true,
    })
end

function OrdpresseAvisen:onOrdpresseAvisenFetch()
    NetworkMgr:runWhenConnected(function()
        self:fetchNewArticles()
    end)
    return true
end

function OrdpresseAvisen:getArticlesIndexPath()
    return self:getArticlesDir() .. "/.ordpresse_articles_index.json"
end

function OrdpresseAvisen:loadArticlesIndex()
    local f = io.open(self:getArticlesIndexPath(), "rb")
    if not f then return {} end
    local raw = f:read("*a")
    f:close()
    if not raw or raw == "" then return {} end
    local ok_dec, idx = pcall(json.decode, raw)
    if ok_dec and type(idx) == "table" then
        return idx
    end
    return {}
end

function OrdpresseAvisen:saveArticlesIndex(idx)
    local path = self:getArticlesIndexPath()
    local ok_enc, encoded = pcall(json.encode, idx or {})
    if not ok_enc or type(encoded) ~= "string" then return false end
    local tmp_path = path .. ".tmp"
    local f = io.open(tmp_path, "wb")
    if not f then return false end
    local ok_w = f:write(encoded)
    local ok_c = f:close()
    if not ok_w or ok_c == false then
        pcall(os.remove, tmp_path)
        return false
    end
    local ok_mv = os.rename(tmp_path, path)
    if not ok_mv then
        pcall(os.remove, tmp_path)
        return false
    end
    return true
end

function OrdpresseAvisen:httpPost(url_str, api_key)
    local is_https = url_str:sub(1, 8) == "https://"
    local req_fn = http.request
    if is_https then
        if not ok_https or not https then
            return false, "tls_unavailable"
        end
        https.TIMEOUT = 15
        req_fn = https.request
    else
        http.TIMEOUT = 15
    end
    local chunks = {}
    local ok, _res, code = pcall(function()
        local req_tbl = {
            url = url_str,
            method = "POST",
            headers = {
                ["X-API-Key"] = api_key or "",
                ["Content-Length"] = "0",
                ["Connection"] = "close",
            },
            sink = ltn12.sink.table(chunks),
        }
        if is_https then
            applyTlsOptions(req_tbl)
        end
        return req_fn(req_tbl)
    end)
    return ok and _res ~= nil, code
end

function OrdpresseAvisen:markArticleReadOnServer(md5)
    local cfg = self:loadConfig()
    if not cfg or not md5 or md5 == "" then return false end
    local esc_md5 = (ok_url and socket_url and socket_url.escape) and socket_url.escape(md5) or md5
    local post_url = cfg.server_url .. "/api/v1/koreader/articles/" .. esc_md5 .. "/read"
    local ok, code = self:httpPost(post_url, cfg.api_key)
    return ok and code == 200
end

function OrdpresseAvisen:flushPendingReads()
    if NetworkMgr and NetworkMgr.isConnected and not NetworkMgr:isConnected() then return 0 end
    local idx = self:loadArticlesIndex()
    local changed = false
    local sent = 0
    for _, entry in pairs(idx) do
        if type(entry) == "table" and entry.pending_read and entry.md5 and entry.md5 ~= "" then
            if self:markArticleReadOnServer(entry.md5) then
                entry.marked_read = true
                entry.pending_read = false
                changed = true
                sent = sent + 1
            end
        end
    end
    if changed then
        self:saveArticlesIndex(idx)
    end
    return sent
end

function OrdpresseAvisen:onNetworkConnected()
    pcall(function() self:flushPendingReads() end)
end

function OrdpresseAvisen:onCloseDocument()
    if not self.ui or not self.ui.document or not self.ui.document.file then return end
    local doc_path = self.ui.document.file
    local idx = self:loadArticlesIndex()
    local entry = idx[doc_path]
    if type(entry) ~= "table" or not entry.md5 or entry.md5 == "" or entry.marked_read then
        return
    end
    local pct = 0
    if self.ui.rolling and self.ui.rolling.getLastPercent then
        pct = tonumber(self.ui.rolling:getLastPercent()) or 0
    end
    if pct == 0 and self.ui.doc_settings and self.ui.doc_settings.readSetting then
        pct = tonumber(self.ui.doc_settings:readSetting("percent_finished")) or 0
    end
    if pct >= 0.90 then
        if NetworkMgr and NetworkMgr.isConnected and NetworkMgr:isConnected() and self:markArticleReadOnServer(entry.md5) then
            entry.marked_read = true
            entry.pending_read = false
        else
            entry.pending_read = true
        end
        self:saveArticlesIndex(idx)
    end
end

function OrdpresseAvisen:maybeDisableWifi()
    local ok_bridge, bridge = pcall(require, "ordpresse_bridge")
    if ok_bridge and type(bridge) == "table" and bridge.maybeDisableWifi then
        pcall(bridge.maybeDisableWifi, bridge)
    end
end

function OrdpresseAvisen:loadConfig()
    local ok_bridge, bridge = pcall(require, "ordpresse_bridge")
    if ok_bridge and type(bridge) == "table" and bridge.getConfig then
        local bcfg = bridge:getConfig()
        if bcfg and bcfg.api_key and (bcfg.server_url or bcfg.endpoint_url) then
            local base = (bcfg.server_url or bcfg.endpoint_url:gsub("/api/v1/koreader/.*$", "")):gsub("/+$", "")
            return { server_url = base, api_key = bcfg.api_key }
        end
    end

    local paths = {
        DataStorage:getDataDir() .. "/plugins/ordpresse.koplugin/config.lua",
        "plugins/ordpresse.koplugin/config.lua",
    }
    for _, p in ipairs(paths) do
        local ok, cfg = pcall(dofile, p)
        if ok and type(cfg) == "table" and cfg.api_key and (cfg.server_url or cfg.endpoint_url) then
            local base = (cfg.server_url or cfg.endpoint_url:gsub("/api/v1/koreader/.*$", "")):gsub("/+$", "")
            return { server_url = base, api_key = cfg.api_key }
        end
    end
    return nil
end

function OrdpresseAvisen:getArticlesDir()
    local home_dir = G_reader_settings and G_reader_settings:readSetting("home_dir") or DataStorage:getDataDir()
    local dir = home_dir:gsub("/+$", "") .. "/Artikler"
    util.makePath(dir)
    return dir
end

function OrdpresseAvisen:httpGet(req_url, api_key, sink)
    local is_https = type(req_url) == "string" and req_url:sub(1, 8) == "https://"
    local req_fn = http.request
    if is_https then
        if not ok_https or not https then
            return false, "tls_unavailable"
        end
        https.TIMEOUT = 25
        req_fn = https.request
    else
        http.TIMEOUT = 25
    end
    local ok, res, code = pcall(function()
        local req_tbl = {
            url = req_url,
            method = "GET",
            headers = {
                ["X-API-Key"] = api_key or "",
                ["Connection"] = "close",
            },
            sink = sink,
        }
        if is_https then
            applyTlsOptions(req_tbl)
        end
        return req_fn(req_tbl)
    end)
    return ok and res ~= nil, code
end

function OrdpresseAvisen:addToMainMenu(menu_items)
    menu_items.ordpresse_avisen = {
        text = _("[Avis] Hent 'Læs Senere'-artikler"),
        sorting_hint = "tools",
        callback = function()
            NetworkMgr:runWhenConnected(function()
                self:fetchNewArticles()
            end)
        end,
    }
end

function OrdpresseAvisen:fetchNewArticles()
    local cfg = self:loadConfig()
    if not cfg then
        UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        return
    end

    local loading = InfoMessage:new{ text = _("[Avis] Henter nye artikler fra Ordpresse...") }
    UIManager:show(loading)
    UIManager:forceRePaint()

    local chunks = {}
    local list_url = cfg.server_url .. "/api/v1/koreader/articles?unread_only=true"
    local ok, code = self:httpGet(list_url, cfg.api_key, ltn12.sink.table(chunks))
    UIManager:close(loading)

    if not ok or code ~= 200 then
        UIManager:show(InfoMessage:new{
            text = _("Kunne ikke hente artikellisten (HTTP ") .. tostring(code or "fejl") .. ").",
        })
        return
    end

    local dec_ok, payload = pcall(json.decode, table.concat(chunks))
    local articles = (dec_ok and type(payload) == "table" and payload.articles) or {}
    if #articles == 0 then
        UIManager:show(InfoMessage:new{
            text = _("[✓] Ingen nye ulæste artikler i din 'Læs Senere'-kø."),
        })
        return
    end

    local target_dir = self:getArticlesDir()
    local downloaded = 0
    local newest_path = nil
    local newest_title = nil
    local downloaded_items = {}
    local idx = self:loadArticlesIndex()
    local idx_changed = false

    for _, art in ipairs(articles) do
        local fn = tostring(art.filename or (tostring(art.md5 or "artikel") .. ".epub"))
        fn = fn:gsub("[^%w%._%-]", "_"):gsub("^%.+", "")
        if fn == "" or fn == "." or fn == ".." then
            fn = "artikel.epub"
        end
        local dest_path = target_dir .. "/" .. fn
        local raw_md5 = tostring(art.md5 or "")
        local esc_md5 = (ok_url and socket_url and socket_url.escape) and socket_url.escape(raw_md5) or raw_md5
        local dl_url = cfg.server_url .. "/opds/articles/download/" .. esc_md5

        local available = false
        if lfs.attributes(dest_path, "mode") ~= "file" then
            local tmp_path = dest_path .. ".tmp"
            local out_f = io.open(tmp_path, "wb")
            if out_f then
                local dl_ok, dl_code = self:httpGet(dl_url, cfg.api_key, ltn12.sink.file(out_f))
                pcall(function() out_f:close() end)
                local sz = lfs.attributes(tmp_path, "size") or 0
                if dl_ok and dl_code == 200 and sz > 200 then
                    pcall(os.remove, dest_path)
                    local mv_ok = os.rename(tmp_path, dest_path)
                    if mv_ok then
                        downloaded = downloaded + 1
                        available = true
                        if not newest_path then
                            newest_path = dest_path
                            newest_title = art.title or fn
                        end
                    else
                        pcall(os.remove, tmp_path)
                    end
                else
                    pcall(os.remove, tmp_path)
                end
            end
        else
            available = true
            if not newest_path then
                newest_path = dest_path
                newest_title = art.title or fn
            end
        end

        if available then
            table.insert(downloaded_items, {
                path = dest_path,
                title = art.title or fn,
                md5 = raw_md5,
            })
            if raw_md5 ~= "" and not idx[dest_path] then
                idx[dest_path] = {
                    md5 = raw_md5,
                    title = art.title or fn,
                    marked_read = false,
                    pending_read = false,
                }
                idx_changed = true
            end
        end
    end

    if idx_changed then
        self:saveArticlesIndex(idx)
    end
    self:flushPendingReads()

    if #downloaded_items >= 2 then
        local ok_menu, Menu = pcall(require, "ui/widget/menu")
        if ok_menu and Menu then
            local picker
            local menu_items = {}
            for _idx, item in ipairs(downloaded_items) do
                table.insert(menu_items, {
                    text = "[Avis] " .. tostring(item.title),
                    mandatory = _("Åbn"),
                    callback = function()
                        if picker then pcall(function() UIManager:close(picker) end) end
                        ReaderUI:showReader(item.path)
                    end,
                })
            end
            picker = Menu:new{
                title = string.format(_("Hentede %d artikler til Artikler/"), downloaded),
                item_table = menu_items,
                is_borderless = true,
                is_popout = false,
            }
            UIManager:show(picker)
            self:maybeDisableWifi()
            return
        end
    end

    if newest_path then
        UIManager:show(ConfirmBox:new{
            text = string.format(
                _("[✓] Hentede %d nye artikler til Artikler/.\n\nVil du åbne '%s' nu?"),
                downloaded,
                tostring(newest_title or "nyeste artikel")
            ),
            ok_text = _("[>] Åbn artikel"),
            cancel_text = _("Senere"),
            ok_callback = function()
                ReaderUI:showReader(newest_path)
            end,
        })
        self:maybeDisableWifi()
    else
        UIManager:show(InfoMessage:new{
            text = _("[!] Kunne ikke downloade artiklerne. Tjek Wi-Fi-forbindelsen."),
        })
    end
end

return OrdpresseAvisen
