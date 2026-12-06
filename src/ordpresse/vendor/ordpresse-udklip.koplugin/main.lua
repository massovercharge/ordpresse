--[[
    Ordpresse Højdepunkter & Glosebog-Synk (v1.7.1)
    Samler bogens markeringer/noter samt KOReaders Vocabulary Builder og sender dem til Ordpresse Web UI.
    Nul konfiguration: bruger automatisk ordpresse.koplugin/config.lua.
--]]

local DataStorage = require("datastorage")
local InfoMessage = require("ui/widget/infomessage")
local NetworkMgr = require("ui/network/manager")
local SQ3 = require("lua-ljsqlite3/init")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local http = require("socket.http")
local json = require("json")
local lfs = require("libs/libkoreader-lfs")
local ltn12 = require("ltn12")
local _ = require("gettext")

local ok_https, https = pcall(require, "ssl.https")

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

local OrdpresseUdklip = WidgetContainer:extend{
    name = "ordpresse_udklip",
    is_doc_only = false,
}

function OrdpresseUdklip:init()
    if self.ui and self.ui.menu then
        self.ui.menu:registerToMainMenu(self)
    end
    self:onDispatcherRegisterActions()
end

function OrdpresseUdklip:onDispatcherRegisterActions()
    if self._dispatcher_registered then return end
    local ok_disp, Dispatcher = pcall(require, "dispatcher")
    if not ok_disp or not Dispatcher or not Dispatcher.registerAction then return end
    self._dispatcher_registered = true
    pcall(Dispatcher.registerAction, Dispatcher, "ordpresse_udklip_sync", {
        category = "none",
        event = "OrdpresseUdklipSync",
        title = _("Ordpresse: Synkroniser Højdepunkter & Glosebog"),
        general = true,
    })
end

function OrdpresseUdklip:onOrdpresseUdklipSync()
    NetworkMgr:runWhenConnected(function()
        self:syncAllToServer(true)
    end)
    return true
end

function OrdpresseUdklip:getPendingMarkerPath()
    local settings_dir = (DataStorage and DataStorage.getSettingsDir) and DataStorage:getSettingsDir() or "./settings"
    return settings_dir .. "/ordpresse_udklip_pending.json"
end

function OrdpresseUdklip:hasPendingSync()
    return lfs.attributes(self:getPendingMarkerPath(), "mode") == "file"
end

function OrdpresseUdklip:markPendingSync()
    local path = self:getPendingMarkerPath()
    local f = io.open(path, "wb")
    if f then
        f:write(json.encode({ pending = true, ts = os.time() }))
        f:close()
    end
end

function OrdpresseUdklip:clearPendingSync()
    pcall(os.remove, self:getPendingMarkerPath())
end

function OrdpresseUdklip:maybeDisableWifi()
    local ok_bridge, bridge = pcall(require, "ordpresse_bridge")
    if ok_bridge and type(bridge) == "table" and bridge.maybeDisableWifi then
        pcall(bridge.maybeDisableWifi, bridge)
    end
end

function OrdpresseUdklip:loadConfig()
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

function OrdpresseUdklip:addToMainMenu(menu_items)
    menu_items.ordpresse_udklip = {
        text = _("[Noter] Synkroniser Højdepunkter & Glosebog"),
        sorting_hint = "tools",
        callback = function()
            NetworkMgr:runWhenConnected(function()
                self:syncAllToServer(true)
            end)
        end,
    }
end

function OrdpresseUdklip:onCloseDocument()
    -- Lydløs baggrunds-synk af bogens markeringer hvis Wi-Fi er tændt; ellers gem ventemarkør
    if NetworkMgr and NetworkMgr.isConnected and NetworkMgr:isConnected() then
        local ok_call, ok_sync = pcall(function() return self:syncAllToServer(false) end)
        if not ok_call or not ok_sync then
            self:markPendingSync()
        end
    else
        self:markPendingSync()
    end
end

function OrdpresseUdklip:onNetworkConnected()
    if self:hasPendingSync() then
        pcall(function() self:syncAllToServer(false) end)
    end
end

function OrdpresseUdklip:readVocabBuilderWords()
    local db_path = DataStorage:getSettingsDir() .. "/vocabulary_builder.sqlite3"
    if lfs.attributes(db_path, "mode") ~= "file" then return {} end

    local words = {}
    local ok, conn = pcall(SQ3.open, db_path, "ro")
    if not ok or not conn then return {} end

    local ok_q, stmt = pcall(function()
        return conn:prepare([[
            SELECT v.word, v.prev_context, v.next_context, v.create_time, b.title
            FROM vocabulary v
            LEFT JOIN book_title b ON v.title_id = b.id
            ORDER BY v.create_time DESC LIMIT 300
        ]])
    end)
    if ok_q and stmt then
        pcall(function()
            for row in stmt:rows() do
                table.insert(words, {
                    word = row[1],
                    context = (row[2] or "") .. " [" .. (row[1] or "") .. "] " .. (row[3] or ""),
                    created_at = tonumber(row[4]) or 0,
                    book_title = row[5] or "",
                })
            end
        end)
        pcall(stmt.close, stmt)
    end
    pcall(conn.close, conn)
    return words
end

function OrdpresseUdklip:syncAllToServer(interactive)
    local cfg = self:loadConfig()
    if not cfg then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        end
        return
    end

    local annotations = {}
    if self.ui and self.ui.doc_settings and self.ui.doc_settings.data then
        annotations = self.ui.doc_settings.data.annotations or {}
    end
    local vocab_words = self:readVocabBuilderWords()

    local payload = {
        book_title = self.ui and self.ui.doc_props and (self.ui.doc_props.display_title or self.ui.doc_props.title) or nil,
        book_author = self.ui and self.ui.doc_props and self.ui.doc_props.authors or nil,
        annotations = (#annotations > 0) and annotations or nil,
        vocab_words = (#vocab_words > 0) and vocab_words or nil,
    }

    local ok_enc, body = pcall(json.encode, payload)
    if not ok_enc or type(body) ~= "string" then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Kunne ikke serialisere udklip til JSON.") })
        end
        return
    end

    local req_url = cfg.server_url .. "/api/v1/koreader/udklip/sync"
    local is_https = req_url:sub(1, 8) == "https://"
    local req_fn = http.request
    if is_https then
        if not ok_https or not https then
            if interactive then
                UIManager:show(InfoMessage:new{ text = _("TLS/HTTPS er ikke tilgængelig på enheden.") })
            end
            return
        end
        https.TIMEOUT = 20
        req_fn = https.request
    else
        http.TIMEOUT = 20
    end

    local function executeSync(loading)
        local resp_chunks = {}
        local ok_req, _res, code = pcall(function()
            local req_tbl = {
                url = req_url,
                method = "POST",
                headers = {
                    ["X-API-Key"] = cfg.api_key,
                    ["Content-Type"] = "application/json",
                    ["Content-Length"] = tostring(#body),
                    ["Connection"] = "close",
                },
                source = ltn12.source.string(body),
                sink = ltn12.sink.table(resp_chunks),
            }
            if is_https then
                applyTlsOptions(req_tbl, cfg)
            end
            return req_fn(req_tbl)
        end)

        if loading then
            pcall(function() UIManager:close(loading) end)
        end

        local succeeded = (ok_req and code == 200)
        if succeeded then
            self:clearPendingSync()
        else
            self:markPendingSync()
        end

        if interactive then
            if succeeded then
                UIManager:show(InfoMessage:new{
                    text = string.format(
                        _("[✓] Synkroniseret til Ordpresse Web UI!\n\n• Bogens citater: %d\n• Ord i glosebog: %d"),
                        #(payload.annotations or {}),
                        #(payload.vocab_words or {})
                    ),
                })
                self:maybeDisableWifi()
            else
                UIManager:show(InfoMessage:new{ text = _("Synkronisering fejlede (HTTP ") .. tostring(code or "fejl") .. ")." })
            end
        end
        return succeeded
    end

    if interactive then
        local loading = InfoMessage:new{ text = _("[Noter] Synkroniserer højdepunkter og glosebog...") }
        UIManager:show(loading)
        UIManager:scheduleIn(0.05, function()
            executeSync(loading)
        end)
        return true
    end

    return executeSync(nil)
end

return OrdpresseUdklip
