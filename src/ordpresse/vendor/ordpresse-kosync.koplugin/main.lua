--[[
    Ordpresse Læse-Synk (v1.7.2)
    1-kliks læseposition-synkronisering mod Ordpresse-serveren (Kindle, Kobo, CrossPoint & mobil).
    Nul konfiguration: bruger automatisk ordpresse.koplugin/config.lua.
--]]

local AUTO_SYNC_MIN_PERCENT = 2.0

local ButtonDialog = require("ui/widget/buttondialog")
local ConfirmBox = require("ui/widget/confirmbox")
local DataStorage = require("datastorage")
local InfoMessage = require("ui/widget/infomessage")
local NetworkMgr = require("ui/network/manager")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local http = require("socket.http")
local json = require("json")
local ltn12 = require("ltn12")
local url = require("socket.url")
local util = require("util")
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

local OrdpresseKosync = WidgetContainer:extend{
    name = "ordpresse_kosync",
    is_doc_only = true,
}

function OrdpresseKosync:init()
    self.session_start_ts = os.time()
    self._finish_prompted = false
    if self.ui and self.ui.menu then
        self.ui.menu:registerToMainMenu(self)
    end
    self:onDispatcherRegisterActions()
end

function OrdpresseKosync:onDispatcherRegisterActions()
    if self._dispatcher_registered then return end
    local ok_disp, Dispatcher = pcall(require, "dispatcher")
    if not ok_disp or not Dispatcher or not Dispatcher.registerAction then return end
    self._dispatcher_registered = true
    pcall(Dispatcher.registerAction, Dispatcher, "ordpresse_kosync_push", {
        category = "none",
        event = "OrdpresseKosyncPush",
        title = _("Ordpresse Læse-Synk: Send læseposition"),
        general = true,
    })
    pcall(Dispatcher.registerAction, Dispatcher, "ordpresse_kosync_pull", {
        category = "none",
        event = "OrdpresseKosyncPull",
        title = _("Ordpresse Læse-Synk: Hent læseposition"),
        general = true,
    })
end

function OrdpresseKosync:onOrdpresseKosyncPush()
    NetworkMgr:runWhenConnected(function()
        self:pushProgress(true, false)
    end)
    return true
end

function OrdpresseKosync:onOrdpresseKosyncPull()
    NetworkMgr:runWhenConnected(function()
        self:pullProgress(true)
    end)
    return true
end

local SYNC_QUEUE_MAX = 50

function OrdpresseKosync:getSyncQueuePath()
    local settings_dir = (DataStorage and DataStorage.getSettingsDir) and DataStorage:getSettingsDir() or "./settings"
    return settings_dir .. "/ordpresse_sync_queue.json"
end

function OrdpresseKosync:loadOfflineQueue()
    local f = io.open(self:getSyncQueuePath(), "rb")
    if not f then return {} end
    local raw = f:read("*a")
    f:close()
    if not raw or raw == "" then return {} end
    local ok_dec, arr = pcall(json.decode, raw)
    if ok_dec and type(arr) == "table" then
        return arr
    end
    return {}
end

function OrdpresseKosync:saveOfflineQueue(queue)
    local path = self:getSyncQueuePath()
    if not queue or #queue == 0 then
        pcall(os.remove, path)
        return true
    end
    local ok_enc, encoded = pcall(json.encode, queue)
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

function OrdpresseKosync:getOfflineQueueCount()
    return #self:loadOfflineQueue()
end

function OrdpresseKosync:enqueueOfflineState(state)
    if type(state) ~= "table" then return end
    local queue = self:loadOfflineQueue()
    local filtered = {}
    for _, item in ipairs(queue) do
        local same_md5 = (state.partial_md5 and state.partial_md5 ~= "" and item.partial_md5 == state.partial_md5)
        local same_title = ((not state.partial_md5 or state.partial_md5 == "") and state.title and item.title == state.title)
        if not same_md5 and not same_title then
            table.insert(filtered, item)
        end
    end
    table.insert(filtered, state)
    while #filtered > SYNC_QUEUE_MAX do
        table.remove(filtered, 1)
    end
    self:saveOfflineQueue(filtered)
end

function OrdpresseKosync:maybeDisableWifi()
    local bridge = package.loaded["ordpresse.bridge"]
    if bridge and bridge.maybeDisableWifi then
        pcall(bridge.maybeDisableWifi, bridge)
    end
end

function OrdpresseKosync:flushOfflineQueue(interactive)
    local queue = self:loadOfflineQueue()
    if #queue == 0 then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("[✓] Ingen ventende læsepositioner i køen.") })
        end
        return 0
    end
    local cfg = self:loadConfig()
    if not cfg then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        end
        return 0
    end
    if NetworkMgr and NetworkMgr.isConnected and not NetworkMgr:isConnected() then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Offline: offline-kø afventer forbindelse.") })
        end
        return 0
    end

    local req_url = cfg.server_url .. "/api/v1/koreader/sync/progress"
    local remaining = {}
    local sent_count = 0
    for i, item in ipairs(queue) do
        local body = json.encode(item)
        local ok, code = self:httpRequest(req_url, "PUT", cfg.api_key, body)
        if ok and code == 200 then
            sent_count = sent_count + 1
        else
            for j = i, #queue do
                table.insert(remaining, queue[j])
            end
            break
        end
    end
    self:saveOfflineQueue(remaining)

    if interactive then
        if #remaining == 0 then
            UIManager:show(InfoMessage:new{
                text = string.format(_("[✓] Sendte %d ventende læseposition(er) fra offline-køen."), sent_count),
            })
            self:maybeDisableWifi()
        else
            UIManager:show(InfoMessage:new{
                text = string.format(_("Sendte %d; %d venter stadig i køen."), sent_count, #remaining),
            })
        end
    end
    return sent_count
end

function OrdpresseKosync:loadConfig()
    local ok_bridge, bridge = pcall(require, "ordpresse_bridge")
    if ok_bridge and type(bridge) == "table" and bridge.getConfig then
        local bcfg = bridge:getConfig()
        if bcfg and bcfg.api_key and (bcfg.server_url or bcfg.endpoint_url) then
            local base = (bcfg.server_url or bcfg.endpoint_url:gsub("/api/v1/koreader/.*$", "")):gsub("/+$", "")
            return {
                server_url = base,
                api_key = bcfg.api_key,
                device_name = bcfg.device_name or "KOReader",
            }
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
            return {
                server_url = base,
                api_key = cfg.api_key,
                device_name = cfg.device_name or "KOReader",
            }
        end
    end
    return nil
end

function OrdpresseKosync:httpRequest(req_url, method, api_key, body_str)
    local is_https = type(req_url) == "string" and req_url:sub(1, 8) == "https://"
    local req_fn = http.request
    if is_https then
        if not ok_https or not https then
            return false, "tls_unavailable", ""
        end
        https.TIMEOUT = 10
        req_fn = https.request
    else
        http.TIMEOUT = 10
    end

    local headers = {
        ["X-API-Key"] = api_key or "",
        ["Accept"] = "application/json",
        ["Connection"] = "close",
    }
    local source = nil
    if body_str then
        source = ltn12.source.string(body_str)
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = tostring(#body_str)
    end

    local resp_chunks = {}
    local ok, res, code = pcall(function()
        local req_tbl = {
            url = req_url,
            method = method,
            headers = headers,
            source = source,
            sink = ltn12.sink.table(resp_chunks),
        }
        if is_https then
            applyTlsOptions(req_tbl, self:loadConfig())
        end
        return req_fn(req_tbl)
    end)
    if not ok or not res then
        return false, nil, ""
    end
    return true, code, table.concat(resp_chunks)
end

function OrdpresseKosync:extractIsbn()
    local props = (self.ui and self.ui.doc_props) or {}
    local raw_id = props.identifiers
    local text = ""
    if type(raw_id) == "string" then
        text = raw_id
    elseif type(raw_id) == "table" then
        local parts = {}
        for _, v in pairs(raw_id) do
            table.insert(parts, tostring(v))
        end
        text = table.concat(parts, " ")
    end
    local isbn13 = text:match("97[89][0-9%-]+")
    if isbn13 then
        return isbn13:gsub("%-", "")
    end
    local isbn10 = text:match("[0-9][0-9%-]+[0-9Xx]")
    if isbn10 and #isbn10:gsub("%-", "") == 10 then
        return isbn10:gsub("%-", "")
    end
    return ""
end

function OrdpresseKosync:getBookProgressState(is_close)
    if not self.ui or not self.ui.document then return nil end
    local doc_path = self.ui.document.file
    local props = self.ui.doc_props or {}
    local title = props.display_title or props.title or ""
    local author = props.authors or ""
    local partial_md5 = doc_path and util.partialMD5(doc_path) or ""

    local percentage = 0.0
    local xpointer = ""
    if self.ui.rolling then
        percentage = (self.ui.rolling:getLastPercent() or 0) * 100.0
        if self.ui.document.getXPointer then
            local ok_xp, xp = pcall(function() return self.ui.document:getXPointer() end)
            if ok_xp and type(xp) == "string" then
                xpointer = xp
            end
        end
    elseif self.ui.paging and self.ui.document.getPageCount then
        local cur_p = self.ui.paging.current_page or 1
        local total_p = self.ui.document:getPageCount() or 1
        if total_p > 0 then
            percentage = (cur_p / total_p) * 100.0
        end
    end

    local session_seconds = 0
    if self.session_start_ts then
        session_seconds = math.max(0, os.time() - self.session_start_ts)
    end

    return {
        partial_md5 = partial_md5,
        title = title,
        author = author,
        isbn = self:extractIsbn(),
        percentage = percentage,
        xpointer = xpointer,
        session_seconds = session_seconds,
        is_close = is_close and true or false,
    }
end

function OrdpresseKosync:shouldAutoSync(state)
    if type(state) ~= "table" then return false end
    local pct = tonumber(state.percentage) or 0
    return pct >= AUTO_SYNC_MIN_PERCENT
end

function OrdpresseKosync:pushProgress(interactive, is_close)
    local cfg = self:loadConfig()
    if not cfg then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        end
        return
    end
    local state = self:getBookProgressState(is_close)
    if not state then return end
    if not interactive and not self:shouldAutoSync(state) then
        return
    end

    if NetworkMgr and NetworkMgr.isConnected and not NetworkMgr:isConnected() then
        self:enqueueOfflineState(state)
        if interactive then
            UIManager:show(InfoMessage:new{
                text = string.format(_("[!] Offline: læseposition lagt i kø (%d ventende)."), self:getOfflineQueueCount()),
            })
        end
        return
    end

    local body = json.encode(state)
    local req_url = cfg.server_url .. "/api/v1/koreader/sync/progress"
    local ok, code, raw = self:httpRequest(req_url, "PUT", cfg.api_key, body)

    if not ok or code ~= 200 then
        self:enqueueOfflineState(state)
        if interactive then
            UIManager:show(InfoMessage:new{
                text = string.format(_("Lagt i offline-kø (HTTP %s). Sendes automatisk ved netværk."), tostring(code or "fejl")),
            })
        end
        return
    end

    if interactive then
        local msg = string.format(_("[✓] Læseposition gemt (%.1f %%)."), state.percentage)
        local dec_ok, data = pcall(json.decode, raw or "")
        if dec_ok and type(data) == "table" and type(data.goodreads) == "table" then
            local gr_st = data.goodreads.status
            if gr_st == "needs_review" then
                msg = msg .. "\n" .. _("[GR] Flere udgaver fundet – vælg udgave i menuen.")
            elseif gr_st == "needs_auth" then
                msg = msg .. "\n" .. _("[!] Goodreads-cookie er udløbet (sat i kø).")
            end
        end
        UIManager:show(InfoMessage:new{ text = msg })
        if self:getOfflineQueueCount() == 0 then
            self:maybeDisableWifi()
        end
    end
end

function OrdpresseKosync:pullProgress(interactive)
    local cfg = self:loadConfig()
    if not cfg then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        end
        return
    end
    local state = self:getBookProgressState()
    if not state then return end

    local req_url = string.format(
        "%s/api/v1/koreader/sync/progress?md5=%s&title=%s&author=%s",
        cfg.server_url,
        url.escape(state.partial_md5 or ""),
        url.escape(state.title or ""),
        url.escape(state.author or "")
    )
    local ok, code, raw = self:httpRequest(req_url, "GET", cfg.api_key, nil)
    if not ok or code ~= 200 then
        if interactive then
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke hente læseposition (HTTP ") .. tostring(code or "fejl") .. ").",
            })
        end
        return
    end

    local dec_ok, data = pcall(json.decode, raw)
    if not dec_ok or type(data) ~= "table" or not data.found then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Ingen gemt læseposition fundet for denne bog endnu.") })
        end
        return
    end

    local remote_pct = tonumber(data.percentage) or 0.0
    local diff = remote_pct - (state.percentage or 0.0)
    local remote_device = tostring(data.device_name or "anden enhed")

    if not interactive and (diff <= 0.3 or remote_device == cfg.device_name) then
        return
    end

    if interactive and math.abs(diff) <= 0.3 then
        UIManager:show(InfoMessage:new{
            text = string.format(_("[✓] Du er allerede opdateret (%.1f %%)."), state.percentage),
        })
        return
    end

    UIManager:show(ConfirmBox:new{
        text = string.format(
            _("[↻] Du læste videre på '%s' (%.1f %%). Vil du hoppe dertil?"),
            remote_device,
            remote_pct
        ),
        ok_text = _("[>] Hop dertil"),
        cancel_text = _("Bliv her"),
        ok_callback = function()
            if data.xpointer and data.xpointer ~= "" and self.ui.rolling and self.ui.rolling.onGotoXPointer then
                pcall(function() self.ui.rolling:onGotoXPointer(data.xpointer) end)
            elseif self.ui.rolling and self.ui.rolling.onGotoPercent then
                pcall(function() self.ui.rolling:onGotoPercent(remote_pct) end)
            elseif self.ui.paging and self.ui.document.getPageCount then
                local total = self.ui.document:getPageCount() or 1
                local target_p = math.max(1, math.floor((remote_pct / 100.0) * total + 0.5))
                pcall(function() self.ui.paging:onGotoPage(target_p) end)
            end
        end,
    })
end

function OrdpresseKosync:chooseGoodreadsEdition()
    local cfg = self:loadConfig()
    if not cfg then
        UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        return
    end
    local state = self:getBookProgressState(false)
    if not state then return end

    local req_url = string.format(
        "%s/api/v1/koreader/goodreads/status?md5=%s&title=%s&author=%s&isbn=%s",
        cfg.server_url,
        url.escape(state.partial_md5 or ""),
        url.escape(state.title or ""),
        url.escape(state.author or ""),
        url.escape(state.isbn or "")
    )
    local ok, code, raw = self:httpRequest(req_url, "GET", cfg.api_key, nil)
    if not ok or code ~= 200 then
        UIManager:show(InfoMessage:new{
            text = _("[!] Kunne ikke hente Goodreads-udgaver (HTTP ") .. tostring(code or "fejl") .. ").",
        })
        return
    end
    local dec_ok, data = pcall(json.decode, raw or "")
    if not dec_ok or type(data) ~= "table" then
        UIManager:show(InfoMessage:new{ text = _("[!] Ugyldigt svar fra Ordpresse-server.") })
        return
    end
    if data.status == "disabled" then
        UIManager:show(InfoMessage:new{ text = _("[i] Goodreads-synk er ikke aktiveret i Ordpresse Web UI.") })
        return
    end
    if data.status == "needs_auth" then
        UIManager:show(InfoMessage:new{ text = _("[!] Goodreads-cookie mangler eller er udløbet i Web UI.") })
        return
    end
    if data.status == "matched" and type(data.mapping) == "table" and (not data.candidates or #data.candidates <= 1) then
        local m = data.mapping
        UIManager:show(InfoMessage:new{
            text = string.format(
                _("[✓] Bundet til Goodreads:\n%s\n%s · %s s. · %s"),
                tostring(m.matched_title or state.title),
                tostring(m.matched_edition or "Udgave"),
                tostring(m.matched_pages or "?"),
                tostring(m.matched_year or "")
            ),
        })
        return
    end

    local candidates = data.candidates or {}
    if #candidates == 0 then
        UIManager:show(InfoMessage:new{
            text = _("[!] Ingen Goodreads-udgaver fundet. Vælg udgave via Ordpresse Web UI."),
        })
        return
    end

    local buttons = {}
    local dlg
    for _idx, cand in ipairs(candidates) do
        local prefix = cand.in_want_to_read and "[WTR] " or ""
        local pages = (cand.num_pages and cand.num_pages > 0) and (tostring(cand.num_pages) .. " s.") or "? s."
        local fmt = (cand.edition_format and cand.edition_format ~= "") and cand.edition_format or "Udgave"
        local yr = (cand.pub_year and cand.pub_year ~= "") and cand.pub_year or ""
        local label = string.format("%s%s (%s · %s%s)", prefix, tostring(cand.title or ""), fmt, pages, yr ~= "" and (" · " .. yr) or "")
        local bid = tostring(cand.goodreads_book_id or "")
        table.insert(buttons, {
            {
                text = label,
                callback = function()
                    if dlg then UIManager:close(dlg) end
                    local body = json.encode({
                        partial_md5 = state.partial_md5,
                        title = state.title,
                        author = state.author,
                        goodreads_book_id = bid,
                    })
                    local r_ok, r_code = self:httpRequest(cfg.server_url .. "/api/v1/koreader/goodreads/resolve", "POST", cfg.api_key, body)
                    if r_ok and r_code == 200 then
                        UIManager:show(InfoMessage:new{ text = _("[✓] Goodreads-udgave gemt og synkroniseret.") })
                    else
                        UIManager:show(InfoMessage:new{ text = _("[!] Kunne ikke binde udgave (HTTP ") .. tostring(r_code or "fejl") .. ")." })
                    end
                end,
            },
        })
    end
    table.insert(buttons, {
        {
            text = _("Annuller"),
            callback = function()
                if dlg then UIManager:close(dlg) end
            end,
        },
    })
    dlg = ButtonDialog:new{
        title = _("[GR] Vælg Goodreads-udgave:"),
        buttons = buttons,
    }
    UIManager:show(dlg)
end

function OrdpresseKosync:markGoodreadsFinishedDialog()
    local cfg = self:loadConfig()
    if not cfg then
        UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        return
    end
    local state = self:getBookProgressState(true)
    if not state then return end

    local dlg
    local function send_finish(rating)
        if dlg then UIManager:close(dlg) end
        local body = json.encode({
            partial_md5 = state.partial_md5,
            title = state.title,
            author = state.author,
            isbn = state.isbn,
            percentage = 100.0,
            rating = rating,
        })
        local ok, code, raw = self:httpRequest(cfg.server_url .. "/api/v1/koreader/goodreads/finish", "POST", cfg.api_key, body)
        if ok and code == 200 then
            local dec_ok, data = pcall(json.decode, raw or "")
            local st = (dec_ok and type(data) == "table") and data.status or ""
            if st == "needs_review" then
                UIManager:show(InfoMessage:new{ text = _("[GR] Færdigmarkering sat i kø – vælg udgave først.") })
            elseif st == "needs_auth" then
                UIManager:show(InfoMessage:new{ text = _("[!] Goodreads-cookie udløbet – færdigmarkering sat i kø.") })
            else
                local r_txt = rating and (" (" .. tostring(rating) .. "/5)") or ""
                UIManager:show(InfoMessage:new{ text = _("[✓] Bog markeret som læst på Goodreads") .. r_txt .. "." })
            end
        else
            UIManager:show(InfoMessage:new{ text = _("[!] Goodreads-fejl (HTTP ") .. tostring(code or "fejl") .. ")." })
        end
    end

    dlg = ButtonDialog:new{
        title = _("[GR] Marker som færdig & giv stjerner:"),
        buttons = {
            {{ text = _("[5/5] Mesterværk"), callback = function() send_finish(5) end }},
            {{ text = _("[4/5] Rigtig god"), callback = function() send_finish(4) end }},
            {{ text = _("[3/5] God"), callback = function() send_finish(3) end }},
            {{ text = _("[2/5] Okay"), callback = function() send_finish(2) end }},
            {{ text = _("[1/5] Dårlig"), callback = function() send_finish(1) end }},
            {{ text = _("[✓] Færdig uden bedømmelse"), callback = function() send_finish(nil) end }},
            {{ text = _("Annuller"), callback = function() if dlg then UIManager:close(dlg) end end }},
        },
    }
    UIManager:show(dlg)
end

function OrdpresseKosync:syncGoodreadsNow()
    local cfg = self:loadConfig()
    if not cfg then
        UIManager:show(InfoMessage:new{ text = _("Ordpresse-konfiguration mangler.") })
        return
    end
    local state = self:getBookProgressState(false)
    if not state then return end

    local body = json.encode({
        partial_md5 = state.partial_md5,
        title = state.title,
        author = state.author,
        isbn = state.isbn,
        percentage = state.percentage,
        force = true,
    })
    local ok, code, raw = self:httpRequest(cfg.server_url .. "/api/v1/koreader/goodreads/sync", "POST", cfg.api_key, body)
    if not ok or code ~= 200 then
        UIManager:show(InfoMessage:new{ text = _("[!] Kunne ikke synkronisere til Goodreads (HTTP ") .. tostring(code or "fejl") .. ")." })
        return
    end
    local dec_ok, data = pcall(json.decode, raw or "")
    local st = (dec_ok and type(data) == "table") and data.status or "ukendt"
    if st == "synced" then
        UIManager:show(InfoMessage:new{ text = string.format(_("[✓] Goodreads opdateret (%.0f %%)."), state.percentage) })
    elseif st == "needs_review" then
        self:chooseGoodreadsEdition()
    elseif st == "needs_auth" then
        UIManager:show(InfoMessage:new{ text = _("[!] Goodreads-session udløbet – opdater cookie i Web UI.") })
    elseif st == "disabled" then
        UIManager:show(InfoMessage:new{ text = _("[i] Goodreads-synk er slået fra i Web UI.") })
    else
        UIManager:show(InfoMessage:new{ text = _("[↻] Goodreads-status: ") .. tostring(st) })
    end
end

function OrdpresseKosync:onCloseDocument()
    if NetworkMgr and NetworkMgr.isConnected and NetworkMgr:isConnected() then
        pcall(function() self:pushProgress(false, true) end)
    else
        pcall(function()
            local state = self:getBookProgressState(true)
            if state and self:shouldAutoSync(state) then self:enqueueOfflineState(state) end
        end)
    end
end

function OrdpresseKosync:onSuspend()
    if NetworkMgr and NetworkMgr.isConnected and NetworkMgr:isConnected() then
        pcall(function() self:pushProgress(false, false) end)
    else
        pcall(function()
            local state = self:getBookProgressState(false)
            if state and self:shouldAutoSync(state) then self:enqueueOfflineState(state) end
        end)
    end
end

function OrdpresseKosync:onNetworkConnected()
    pcall(function() self:flushOfflineQueue(false) end)
end

function OrdpresseKosync:onEndOfBook()
    if self._finish_prompted then return end
    self._finish_prompted = true
    UIManager:show(ConfirmBox:new{
        text = _("Tillykke med bogen! Vil du markere den som færdiglæst og bedømme den på Goodreads?"),
        ok_text = _("[GR] Ja, bedøm"),
        cancel_text = _("Ikke nu"),
        ok_callback = function()
            NetworkMgr:runWhenConnected(function()
                self:markGoodreadsFinishedDialog()
            end)
        end,
    })
end

function OrdpresseKosync:onReaderReady()
    self.session_start_ts = os.time()
    self._finish_prompted = false
    if NetworkMgr and NetworkMgr:isConnected() then
        UIManager:scheduleIn(0.8, function()
            pcall(function() self:flushOfflineQueue(false) end)
            pcall(function() self:pullProgress(false) end)
        end)
    end
end

function OrdpresseKosync:onResume()
    self.session_start_ts = os.time()
    if NetworkMgr and NetworkMgr:isConnected() then
        UIManager:scheduleIn(1.0, function()
            pcall(function() self:pullProgress(false) end)
        end)
    end
end

function OrdpresseKosync:addToMainMenu(menu_items)
    menu_items.ordpresse_kosync = {
        text = _("[Synk] Ordpresse Læse-Synk"),
        sorting_hint = "tools",
        sub_item_table = {
            {
                text = _("[↻] Hent seneste læseposition"),
                callback = function()
                    NetworkMgr:runWhenConnected(function()
                        self:pullProgress(true)
                    end)
                end,
            },
            {
                text = _("[>] Send nuværende læseposition"),
                callback = function()
                    NetworkMgr:runWhenConnected(function()
                        self:pushProgress(true, false)
                    end)
                end,
            },
            {
                text = _("[GR] Synkroniser til Goodreads nu"),
                callback = function()
                    NetworkMgr:runWhenConnected(function()
                        self:syncGoodreadsNow()
                    end)
                end,
            },
            {
                text = _("[GR] Vælg Goodreads-udgave"),
                callback = function()
                    NetworkMgr:runWhenConnected(function()
                        self:chooseGoodreadsEdition()
                    end)
                end,
            },
            {
                text = _("[GR] Marker som færdig & bedøm"),
                callback = function()
                    NetworkMgr:runWhenConnected(function()
                        self:markGoodreadsFinishedDialog()
                    end)
                end,
            },
            {
                text_func = function()
                    return string.format(_("[↻] Send offline-kø (%d)"), self:getOfflineQueueCount())
                end,
                callback = function()
                    NetworkMgr:runWhenConnected(function()
                        self:flushOfflineQueue(true)
                    end)
                end,
            },
        },
    }
end

return OrdpresseKosync
