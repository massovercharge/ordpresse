"""In-memory generation of the zero-config ordpresse.koplugin.zip for KOReader."""

import io
import re
import zipfile

from ordpresse.config import get_public_url

PLUGIN_VERSION = "1.7.1"
PLUGIN_RELEASE_NOTES = "Ny v1.7.1: TLS/SSL CA-bundle fix (løser certificate verify failed på Kindle/Kobo), skjuler gammelt OPDS-menupunkt fra v1.6.0 samt rettelse til Annas Fetch OTA-sti."

META_LUA = """local _ = require("gettext")
return {
    name = "ordpresse",
    fullname = _("Den Danske Ordpresse (Online Opslag & Butik)"),
    description = _("Slå danske og historiske 1700-1900-tals ord op via din private Ordpresse-server og administrer plugins, patches og ressourcer."),
    version = "1.7.1",
}
"""

BRIDGE_LUA = """-- Ordpresse Bridge: Shared API client, Wi-Fi orchestration, and network helper for KOReader
-- Accessible via require("ordpresse_bridge"), package.loaded["ordpresse.bridge"], or dofile("plugins/ordpresse.koplugin/bridge.lua")

local InfoMessage = require("ui/widget/infomessage")
local NetworkMgr = require("ui/network/manager")
local UIManager = require("ui/uimanager")
local json = require("json")
local ltn12 = require("ltn12")
local socket = require("socket")
local http = require("socket.http")
local url = require("socket.url")
local _ = require("gettext")

local ok_https, https = pcall(require, "ssl.https")
local ok_su, socketutil = pcall(require, "socketutil")
local ok_ds, DataStorage = pcall(require, "datastorage")
local ok_lfs, lfs = pcall(require, "libs/libkoreader-lfs")

local plugin_dir = (debug.getinfo(1, "S").source:match("@?(.*/)") or "./")
local ok_cfg, config = pcall(dofile, plugin_dir .. "config.lua")
if not ok_cfg or type(config) ~= "table" then
    config = { endpoint_url = "", api_key = "", device_name = "default", timeout_seconds = 10 }
end

local Bridge = {
    version = "1.7.1",
    config = config,
}

local function isReadableCaFile(path)
    if type(path) ~= "string" or path == "" then return false end
    local f = io.open(path, "rb")
    if not f then return false end
    local chunk = f:read(64)
    f:close()
    return chunk ~= nil and #chunk > 0
end

function Bridge:findCaFile(cfg)
    if type(cfg) == "table" and type(cfg.cafile) == "string" and cfg.cafile ~= "" then
        if isReadableCaFile(cfg.cafile) then
            return cfg.cafile, nil
        end
    end

    if self._ca_probed then
        return self._cached_cafile, self._cached_capath
    end

    local candidates = {
        plugin_dir .. "ca-bundle.crt",
        plugin_dir .. "cacert.pem",
    }
    if os and os.getenv then
        local env_file = os.getenv("SSL_CERT_FILE")
        if env_file and env_file ~= "" then table.insert(candidates, env_file) end
        local env_curl = os.getenv("CURL_CA_BUNDLE")
        if env_curl and env_curl ~= "" then table.insert(candidates, env_curl) end
    end

    table.insert(candidates, "data/ca-bundle.crt")
    table.insert(candidates, "certs/ca-bundle.crt")
    table.insert(candidates, "data/cacert.pem")
    table.insert(candidates, "certs/cacert.pem")

    if ok_ds and DataStorage then
        if DataStorage.getFullDataDir then
            local ok_fdd, full_dir = pcall(DataStorage.getFullDataDir, DataStorage)
            if ok_fdd and type(full_dir) == "string" and full_dir ~= "" then
                full_dir = full_dir:gsub("/+$", "")
                table.insert(candidates, full_dir .. "/data/ca-bundle.crt")
                table.insert(candidates, full_dir .. "/certs/ca-bundle.crt")
                table.insert(candidates, full_dir .. "/data/cacert.pem")
            end
        end
        if DataStorage.getDataDir then
            local ok_dd, data_dir = pcall(DataStorage.getDataDir, DataStorage)
            if ok_dd and type(data_dir) == "string" and data_dir ~= "" then
                data_dir = data_dir:gsub("/+$", "")
                table.insert(candidates, data_dir .. "/data/ca-bundle.crt")
                table.insert(candidates, data_dir .. "/certs/ca-bundle.crt")
                table.insert(candidates, data_dir .. "/data/cacert.pem")
                table.insert(candidates, data_dir .. "/plugins/ordpresse.koplugin/ca-bundle.crt")
            end
        end
    end

    table.insert(candidates, "plugins/ordpresse.koplugin/ca-bundle.crt")
    table.insert(candidates, "/etc/ssl/certs/ca-certificates.crt")
    table.insert(candidates, "/etc/ssl/certs/ca-bundle.crt")
    table.insert(candidates, "/etc/pki/tls/certs/ca-bundle.crt")
    table.insert(candidates, "/etc/ssl/cert.pem")
    table.insert(candidates, "/etc/ssl/ca-bundle.pem")
    table.insert(candidates, "/usr/share/ssl/certs/ca-bundle.crt")

    for _, p in ipairs(candidates) do
        if isReadableCaFile(p) then
            self._cached_cafile = p
            self._cached_capath = nil
            self._ca_probed = true
            return p, nil
        end
    end

    local capath = nil
    if ok_lfs and lfs and lfs.attributes then
        local dir_candidates = {}
        if os and os.getenv then
            local env_dir = os.getenv("SSL_CERT_DIR")
            if env_dir and env_dir ~= "" then table.insert(dir_candidates, env_dir) end
        end
        table.insert(dir_candidates, "/system/etc/security/cacerts")
        table.insert(dir_candidates, "/etc/ssl/certs")
        for _, d in ipairs(dir_candidates) do
            if lfs.attributes(d, "mode") == "directory" then
                capath = d
                break
            end
        end
    end

    self._cached_cafile = nil
    self._cached_capath = capath
    self._ca_probed = true
    return nil, capath
end

function Bridge:applyTlsOptions(req_tbl, cfg)
    if type(cfg) == "table" and cfg.tls_verify == false then
        req_tbl.verify = "none"
        return req_tbl
    end
    local cafile, capath = self:findCaFile(cfg)
    if cafile then
        req_tbl.verify = "peer"
        req_tbl.cafile = cafile
    elseif capath then
        req_tbl.verify = "peer"
        req_tbl.capath = capath
    else
        req_tbl.verify = "none"
    end
    return req_tbl
end

function Bridge:getConfig()
    if not self.config or self.config.endpoint_url == "" then
        local _, fresh_cfg = pcall(dofile, plugin_dir .. "config.lua")
        if fresh_cfg and type(fresh_cfg) == "table" then
            self.config = fresh_cfg
        end
    end
    return self.config or config
end

function Bridge:isConfigured()
    local cfg = self:getConfig()
    return type(cfg.endpoint_url) == "string" and cfg.endpoint_url ~= ""
end

function Bridge:runWhenOnline(callback)
    if not callback then return false end
    if NetworkMgr and NetworkMgr.runWhenConnected then
        NetworkMgr:runWhenConnected(callback)
        return true
    elseif NetworkMgr and NetworkMgr.willRerunWhenOnline then
        if NetworkMgr:willRerunWhenOnline(callback) then
            return true
        end
    end
    callback()
    return true
end

function Bridge:request(opts)
    opts = opts or {}
    local cfg = self:getConfig()
    local req_url = opts.url
    if not req_url or req_url == "" then
        req_url = cfg.endpoint_url
        local sep = req_url:find("?") and "&" or "?"
        if opts.action and opts.action ~= "" then
            req_url = req_url .. sep .. "action=" .. url.escape(opts.action)
            sep = "&"
        end
        if opts.params and type(opts.params) == "table" then
            for k, v in pairs(opts.params) do
                if v ~= nil then
                    req_url = req_url .. sep .. url.escape(tostring(k)) .. "=" .. url.escape(tostring(v))
                    sep = "&"
                end
            end
        end
    end

    local method = (opts.method or "GET"):upper()
    local body = opts.body
    local base_timeout = tonumber(cfg.timeout_seconds) or 10
    if base_timeout < 10 then base_timeout = 10 end
    local block_timeout = tonumber(opts.timeout) or base_timeout
    if block_timeout < base_timeout then block_timeout = base_timeout end
    local total_timeout = block_timeout + 15

    local is_https = req_url:sub(1, 8) == "https://"
    local request_fn = http.request
    if is_https then
        if not ok_https or not https then
            return false, nil, "tls_unavailable", ""
        end
        https.TIMEOUT = block_timeout
        request_fn = https.request
    else
        http.TIMEOUT = block_timeout
    end

    local headers = {
        ["X-API-Key"] = cfg.api_key or "",
        ["Accept"] = "application/json, */*",
        ["User-Agent"] = "KOReader-Ordpresse-Bridge/" .. self.version,
        ["Connection"] = "close",
    }
    local has_body = body and type(body) == "string" and #body > 0
    if has_body then
        headers["Content-Length"] = tostring(#body)
        headers["Content-Type"] = opts.content_type or "application/json"
    end
    if opts.headers and type(opts.headers) == "table" then
        for hk, hv in pairs(opts.headers) do
            headers[hk] = hv
        end
    end

    local function doAttempt()
        local resp_body = {}
        local sink
        if ok_su and socketutil and socketutil.table_sink then
            sink = socketutil.table_sink(resp_body)
        else
            sink = ltn12.sink.table(resp_body)
        end

        local source = nil
        if has_body then
            source = ltn12.source.string(body)
        end

        if ok_su and socketutil and socketutil.set_timeout then
            pcall(socketutil.set_timeout, socketutil, block_timeout, total_timeout)
        end

        local ok, res, code_or_err = pcall(function()
            local req_tbl = {
                url = req_url,
                method = method,
                headers = headers,
                source = source,
                sink = sink,
            }
            if is_https then
                self:applyTlsOptions(req_tbl, cfg)
            end
            return request_fn(req_tbl)
        end)

        if ok_su and socketutil and socketutil.reset_timeout then
            pcall(socketutil.reset_timeout, socketutil)
        end

        return ok, res, code_or_err, table.concat(resp_body)
    end

    local ok, res, status_code, raw_res = doAttempt()
    if not ok or not res then
        pcall(socket.sleep, 0.3)
        ok, res, status_code, raw_res = doAttempt()
    end

    if not ok or not res or status_code ~= 200 then
        return false, nil, status_code or "timeout", raw_res
    end

    if opts.raw then
        return true, raw_res, status_code, nil
    end

    local decode_ok, decoded = pcall(json.decode, raw_res)
    if decode_ok and type(decoded) == "table" then
        return true, decoded, status_code, nil
    end
    return true, raw_res, status_code, nil
end

function Bridge:httpGet(req_url, timeout_override)
    local ok, data, code, raw = self:request({
        url = req_url,
        timeout = timeout_override,
        raw = true,
    })
    return ok, ok, code, (ok and data or raw)
end

function Bridge:apiCall(action, params, callback, options)
    options = options or {}
    if not self:isConfigured() then
        if not options.silent then
            UIManager:show(InfoMessage:new{ text = _("Ordpresse mangler server-adresse i config.lua.") })
        end
        if callback then callback(nil, "unconfigured") end
        return
    end

    self:runWhenOnline(function()
        local loading = nil
        if options.loading_text and options.loading_text ~= "" then
            loading = InfoMessage:new{ text = options.loading_text }
            UIManager:show(loading)
        end

        UIManager:scheduleIn(0.05, function()
            local ok, data, code, raw = self:request({
                action = action,
                params = params,
                timeout = options.timeout,
                method = options.method or "GET",
                body = options.body,
                raw = options.raw or false,
            })

            if loading then
                pcall(function() UIManager:close(loading) end)
            end

            if not ok then
                if not options.silent then
                    local msg = options.error_text or (_("Fejl ved serverkald (") .. tostring(code or "afbrudt") .. _(")."))
                    UIManager:show(InfoMessage:new{ text = msg })
                end
                if callback then callback(nil, code or "error") end
                return
            end

            if callback then callback(data, nil) end
        end)
    end)
end

function Bridge:maybeDisableWifi()
    if not G_reader_settings or not G_reader_settings.isTrue then return false end
    if not G_reader_settings:isTrue("ordpresse_auto_disable_wifi") then return false end
    if NetworkMgr and NetworkMgr.disableWifi then
        pcall(NetworkMgr.disableWifi, NetworkMgr)
        return true
    elseif NetworkMgr and NetworkMgr.turnOffWifi then
        pcall(NetworkMgr.turnOffWifi, NetworkMgr)
        return true
    end
    return false
end

function Bridge:runAsync(loading_text, work_fn, done_fn)
    local loading = nil
    if loading_text and loading_text ~= "" then
        loading = InfoMessage:new{ text = loading_text }
        UIManager:show(loading)
    end
    UIManager:scheduleIn(0.05, function()
        local ok_work, a, b, c = pcall(work_fn)
        if loading then
            pcall(function() UIManager:close(loading) end)
        end
        if done_fn then
            if ok_work then
                done_fn(a, b, c)
            else
                done_fn(false, a, nil)
            end
        end
    end)
end

package.loaded["ordpresse.bridge"] = Bridge
package.loaded["ordpresse_bridge"] = Bridge

return Bridge
"""

MAIN_LUA_TEMPLATE = """local ConfirmBox = require("ui/widget/confirmbox")
local InfoMessage = require("ui/widget/infomessage")
local NetworkMgr = require("ui/network/manager")
local TextViewer = require("ui/widget/textviewer")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local json = require("json")
local ltn12 = require("ltn12")
local socket = require("socket")
local http = require("socket.http")
local url = require("socket.url")
local _ = require("gettext")

local PLUGIN_VERSION = "1.7.1"
local ok_util, util = pcall(require, "util")
local ok_ffiutil, ffiUtil = pcall(require, "ffi/util")
local ok_lfs, lfs = pcall(require, "libs/libkoreader-lfs")
local ok_archiver, Archiver = pcall(require, "ffi/archiver")
local ok_device, Device = pcall(require, "device")
local ok_ds, DataStorage = pcall(require, "datastorage")

local plugin_dir = (debug.getinfo(1, "S").source:match("@?(.*/)") or "./")
local ok_cfg, config = pcall(dofile, plugin_dir .. "config.lua")
if not ok_cfg or type(config) ~= "table" then
    config = { endpoint_url = "", api_key = "", timeout_seconds = 10 }
end

local Ordpresse = WidgetContainer:extend{
    name = "ordpresse",
    version = PLUGIN_VERSION,
    is_doc_only = false,
}

local function cleanWord(raw_word)
    local word = (raw_word or ""):gsub("^%s+", ""):gsub("%s+$", "")
    if ok_util and util and util.cleanupSelectedText then
        local ok, cleaned = pcall(util.cleanupSelectedText, word)
        if ok and type(cleaned) == "string" and cleaned ~= "" then
            word = cleaned:gsub("^%s+", ""):gsub("%s+$", "")
        end
    end
    return word
end

local function closeWidgetSafe(widget)
    if widget then
        pcall(function() UIManager:close(widget) end)
    end
end

local function getPluginDir(self)
    if self and type(self.path) == "string" and self.path ~= "" then
        return self.path:gsub("/+$", "") .. "/"
    end
    if plugin_dir:sub(-1) == "/" then
        return plugin_dir
    end
    return plugin_dir .. "/"
end

local function shellEscapeArg(str)
    str = tostring(str or "")
    if ok_util and util and util.shell_escape then
        return util.shell_escape({ str })
    end
    return "'" .. str:gsub("'", "'\\\\''") .. "'"
end

local function ensureDir(path)
    if not path or path == "" then return false end
    if ok_util and util and util.makePath then
        local ok, res = pcall(util.makePath, path)
        if ok and res then return true end
    end
    local ret = os.execute("mkdir -p " .. shellEscapeArg(path))
    return ret == 0 or ret == true
end

local function removePath(path)
    if not path or path == "" or path == "/" then return false end
    if ok_lfs and lfs and lfs.attributes then
        local mode = lfs.attributes(path, "mode")
        if mode == nil then
            pcall(os.remove, path)
            return lfs.attributes(path, "mode") == nil
        elseif mode == "file" then
            local ok = os.remove(path)
            if ok then return true end
        elseif mode == "directory" and ok_ffiutil and ffiUtil and ffiUtil.purgeDir then
            local ok_p, res_p = pcall(ffiUtil.purgeDir, path)
            if ok_p and res_p then return true end
        end
    end
    local ret = os.execute("rm -rf " .. shellEscapeArg(path))
    return ret == 0 or ret == true
end

local function writeFileSafe(path, content)
    local f, err = io.open(path, "wb")
    if not f then
        return false, err
    end
    local ok_w, err_w = f:write(content)
    local ok_c, err_c = f:close()
    if not ok_w or ok_c == false then
        pcall(os.remove, path)
        return false, err_w or err_c or "write failed"
    end
    return true
end

local function writeFileAtomic(path, content)
    local tmp_path = path .. ".tmp"
    local ok_w, err_w = writeFileSafe(tmp_path, content)
    if not ok_w then
        return false, err_w
    end
    local ok_mv, err_mv = os.rename(tmp_path, path)
    if not ok_mv then
        pcall(os.remove, tmp_path)
        return false, err_mv
    end
    return true
end

local EMBEDDED_BRIDGE_CODE = [===[__EMBEDDED_BRIDGE_LUA__]===]

-- Indlaes og registrer Ordpresse Bridge for sekundære plugins (med self-healing bootstrap ved OTA opdatering fra v1.2.2)
local ok_bridge, Bridge = pcall(dofile, plugin_dir .. "bridge.lua")
if (not ok_bridge or type(Bridge) ~= "table") and type(EMBEDDED_BRIDGE_CODE) == "string" and #EMBEDDED_BRIDGE_CODE > 50 then
    writeFileAtomic(plugin_dir .. "bridge.lua", EMBEDDED_BRIDGE_CODE)
    ok_bridge, Bridge = pcall(dofile, plugin_dir .. "bridge.lua")
end
if ok_bridge and type(Bridge) == "table" then
    package.loaded["ordpresse.bridge"] = Bridge
    package.loaded["ordpresse_bridge"] = Bridge
end

local function validateLuaSyntax(code_str)
    if type(code_str) ~= "string" or code_str == "" then
        return false, "empty lua code"
    end
    if ok_util and util and util.checkLuaSyntax then
        local syntax_err = util.checkLuaSyntax(code_str)
        if syntax_err then
            return false, syntax_err
        end
        return true
    end
    if loadstring then
        local fn, err = loadstring(code_str)
        if not fn then
            return false, err
        end
    end
    return true
end

function Ordpresse:triggerRestart()
    if ok_device and Device and Device.canRestart and not Device:canRestart() then
        UIManager:show(InfoMessage:new{
            text = _("Genstart venligst KOReader manuelt for at aktivere ændringen."),
        })
        return
    end
    UIManager:nextTick(function()
        if self.ui and self.ui.menu and self.ui.menu.exitOrRestart then
            local ok_exit = pcall(function()
                self.ui.menu:exitOrRestart(function()
                    if UIManager.restartKOReader then
                        UIManager:restartKOReader()
                    end
                end)
            end)
            if ok_exit then
                return
            end
        end
        if UIManager.restartKOReader then
            UIManager:restartKOReader()
        else
            UIManager:show(InfoMessage:new{
                text = _("Genstart venligst KOReader manuelt for at fuldføre ændringen."),
            })
        end
    end)
end

function Ordpresse:init()
    if self.ui and self.ui.menu and self.ui.menu.registerToMainMenu then
        self.ui.menu:registerToMainMenu(self)
    end
    self:registerHooks()
    self:onDispatcherRegisterActions()
end

function Ordpresse:onDispatcherRegisterActions()
    if self._dispatcher_registered then return end
    local ok_disp, Dispatcher = pcall(require, "dispatcher")
    if not ok_disp or not Dispatcher or not Dispatcher.registerAction then return end
    self._dispatcher_registered = true
    pcall(Dispatcher.registerAction, Dispatcher, "ordpresse_lookup_manual", {
        category = "none",
        event = "OrdpresseLookup",
        title = _("Ordpresse: Manuelt ordopslag"),
        general = true,
    })
    pcall(Dispatcher.registerAction, Dispatcher, "ordpresse_open_store", {
        category = "none",
        event = "OrdpresseStore",
        title = _("Ordpresse: Åbn Butik"),
        general = true,
    })
    pcall(Dispatcher.registerAction, Dispatcher, "ordpresse_diagnostics", {
        category = "none",
        event = "OrdpresseStatus",
        title = _("Ordpresse: Systemstatus & Diagnostik"),
        general = true,
    })
end

function Ordpresse:onOrdpresseLookup()
    self:showManualLookupDialog()
    return true
end

function Ordpresse:onOrdpresseStore()
    self:openPluginStore()
    return true
end

function Ordpresse:onOrdpresseStatus()
    self:showDiagnosticsDialog()
    return true
end

function Ordpresse:onReaderReady()
    if self.ui and self.ui.menu and self.ui.menu.registerToMainMenu then
        self.ui.menu:registerToMainMenu(self)
    end
    self:registerHooks()
end

function Ordpresse:registerHooks()
    if not self.ui then return end

    if self.ui.menu and self.ui.menu.registerToMainMenu then
        pcall(function() self.ui.menu:registerToMainMenu(self) end)
    end

    if self.ui.highlight and self.ui.highlight.addToHighlightDialog then
        pcall(function()
            self.ui.highlight:addToHighlightDialog("09_ordpresse_online", function(this)
                return {
                    text = _("[Ord] Slå op i Ordpresse (Online)"),
                    enabled = true,
                    callback = function()
                        local word = ""
                        if this.selected_text then
                            if type(this.selected_text) == "table" and this.selected_text.text then
                                word = this.selected_text.text
                            elseif type(this.selected_text) == "string" then
                                word = this.selected_text
                            end
                        end
                        if this.onClose then
                            pcall(function() this:onClose() end)
                        end
                        self:performLookup(word)
                    end,
                }
            end)
        end)
    end

    if self.ui.dictionary and self.ui.dictionary.addToDictButtons then
        pcall(function()
            self.ui.dictionary:addToDictButtons({
                id = "ordpresse_online",
                menu_text = _("Ordpresse Online"),
                text = _("[Ord] Ordpresse Online"),
                insert_first = true,
                font_bold = true,
                callback = function(dict_popup)
                    local word = dict_popup.word or dict_popup.lookupword or ""
                    self:performLookup(word)
                end,
            })
            self._dict_hooked = true
        end)
    end
end

function Ordpresse:onDictButtonsReady(dict_popup, buttons)
    if self._dict_hooked then return end
    if type(buttons) ~= "table" then return end

    for _, row in ipairs(buttons) do
        if type(row) == "table" then
            for _, btn in ipairs(row) do
                if type(btn) == "table" and btn.id == "ordpresse_online" then
                    return
                end
            end
        end
    end

    table.insert(buttons, 1, {
        {
            id = "ordpresse_online",
            text = _("[Ord] Ordpresse Online"),
            font_bold = true,
            callback = function()
                local word = dict_popup.word or dict_popup.lookupword or ""
                self:performLookup(word)
            end,
        }
    })
end

function Ordpresse:addToMainMenu(menu_items)
    -- Skjul evt. efterladt menupunkt fra ældre ordpresse_opds.koplugin (v1.0.0 / v1.6.0)
    menu_items.ordpresse_opds_sync = nil
    if self.ui then
        if type(self.ui.ordpresse_opds) == "table" then
            self.ui.ordpresse_opds.addToMainMenu = function() end
        end
        if self.ui.menu and type(self.ui.menu.registered_widgets) == "table" then
            for _, w in ipairs(self.ui.menu.registered_widgets) do
                if type(w) == "table" and w.name == "ordpresse_opds" then
                    w.addToMainMenu = function() end
                end
            end
        end
    end

    menu_items.ordpresse_hub = {
        text = _("Den Danske Ordpresse"),
        sorting_hint = "more_tools",
        sub_item_table = {
            {
                text = _("[Ord] Manuelt ordopslag"),
                callback = function()
                    self:showManualLookupDialog()
                end,
            },
            {
                text = _("[Butik] Ordpresse Butik (Plugins & Ressourcer)"),
                callback = function()
                    self:openPluginStore()
                end,
            },
            {
                text = _("[OPDS] Forbind OPDS Bogkatalog"),
                callback = function()
                    local ok, msg = self:setupOpdsCatalog()
                    UIManager:show(InfoMessage:new{ text = msg })
                end,
            },
            {
                text = _("[↻] Søg efter opdateringer"),
                callback = function()
                    self:checkForUpdates(true)
                end,
            },
            {
                text = _("[i] Systemstatus & Diagnostik"),
                callback = function()
                    self:showDiagnosticsDialog()
                end,
            },
            {
                text = _("Sluk Wi-Fi automatisk efter synkronisering"),
                checked_func = function()
                    return G_reader_settings and G_reader_settings.isTrue
                        and G_reader_settings:isTrue("ordpresse_auto_disable_wifi") or false
                end,
                callback = function()
                    if G_reader_settings and G_reader_settings.flipNilOrFalse then
                        G_reader_settings:flipNilOrFalse("ordpresse_auto_disable_wifi")
                    elseif G_reader_settings and G_reader_settings.saveSetting then
                        local cur = G_reader_settings.isTrue and G_reader_settings:isTrue("ordpresse_auto_disable_wifi")
                        G_reader_settings:saveSetting("ordpresse_auto_disable_wifi", not cur)
                    end
                end,
            },
        },
    }
end

local function isOrdpresseOpdsEntry(entry, expected_base_url)
    if type(entry) ~= "table" then return false end
    if (entry.title and entry.title:find("Ordpresse")) or (entry.name and entry.name:find("Ordpresse")) then
        return true
    end
    if type(expected_base_url) == "string" and expected_base_url ~= "" and type(entry.url) == "string" then
        local normalized_base = expected_base_url:gsub("/+$", "")
        if entry.url:find(normalized_base .. "/opds", 1, true) then
            return true
        end
    end
    return false
end

function Ordpresse:setupOpdsCatalog()
    local bridge = package.loaded["ordpresse.bridge"]
    local cfg = config
    if bridge and bridge.getConfig then
        cfg = bridge:getConfig() or config
    end

    local endpoint = (cfg and cfg.endpoint_url) or ""
    local api_key = (cfg and cfg.api_key) or ""

    if endpoint == "" then
        return false, _("Ordpresse server-adresse mangler i config.lua.")
    end

    local base_url = endpoint:match("^(https?://[^/]+)")
    if not base_url then
        base_url = endpoint:gsub("/api/.*", ""):gsub("/lookup.*", "")
    end
    base_url = base_url:gsub("/+$", "")

    local opds_url = base_url .. "/opds"
    if api_key ~= "" then
        opds_url = opds_url .. "?api_key=" .. url.escape(api_key)
    end

    local opds_entry = {
        title = "Den Danske Ordpresse",
        name = "Den Danske Ordpresse",
        url = opds_url,
        username = "",
        password = "",
        sync = false,
    }

    local ok_ds, DataStorage = pcall(require, "datastorage")
    local settings_dir = (ok_ds and DataStorage and DataStorage.getSettingsDir) and DataStorage:getSettingsDir() or "./settings"

    -- 1. Skriv til settings/opds.lua (bruges af KOReader indbyggede opds.koplugin)
    local ok_ls, LuaSettings = pcall(require, "luasettings")
    if ok_ls and LuaSettings then
        local opds_file = settings_dir .. "/opds.lua"
        local ok_open, opds_settings = pcall(LuaSettings.open, LuaSettings, opds_file)
        if ok_open and opds_settings then
            -- Servers
            local servers = opds_settings:readSetting("servers") or {}
            local s_found = false
            for idx, s in ipairs(servers) do
                if isOrdpresseOpdsEntry(s, base_url) then
                    servers[idx] = opds_entry
                    s_found = true
                    break
                end
            end
            if not s_found then
                table.insert(servers, opds_entry)
            end
            opds_settings:saveSetting("servers", servers)

            -- Catalogs
            local catalogs = opds_settings:readSetting("catalogs") or {}
            local c_found = false
            for idx, s in ipairs(catalogs) do
                if isOrdpresseOpdsEntry(s, base_url) then
                    catalogs[idx] = opds_entry
                    c_found = true
                    break
                end
            end
            if not c_found then
                table.insert(catalogs, opds_entry)
            end
            opds_settings:saveSetting("catalogs", catalogs)

            pcall(function() opds_settings:flush() end)
        end
    end

    -- 2. Skriv til G_reader_settings
    if G_reader_settings then
        local servers = G_reader_settings:readSetting("opds_servers") or {}
        local existing_idx = nil
        for idx, s in ipairs(servers) do
            if isOrdpresseOpdsEntry(s, base_url) then
                existing_idx = idx
                break
            end
        end

        if existing_idx then
            servers[existing_idx] = opds_entry
        else
            table.insert(servers, opds_entry)
        end

        G_reader_settings:saveSetting("opds_servers", servers)
        if G_reader_settings.flush then
            pcall(function() G_reader_settings:flush() end)
        end
    end

    return true, _("Ordpresse OPDS-katalog er nu forbundet!\\n\\nFind det i KOReaders topmenu under:\\n'Søg / Netværk' → 'OPDS-kataloger' → 'Den Danske Ordpresse'.")
end

function Ordpresse:showManualLookupDialog()
    local ok_input, InputDialog = pcall(require, "ui/widget/inputdialog")
    if not ok_input or not InputDialog then return end

    local dialog
    dialog = InputDialog:new{
        title = _("Den Danske Ordpresse"),
        input_hint = _("Indtast opslagsord..."),
        buttons = {
            {
                {
                    text = _("Annuller"),
                    id = "close",
                    callback = function()
                        UIManager:close(dialog)
                    end,
                },
                {
                    text = _("Slå op"),
                    is_enter_default = true,
                    callback = function()
                        local word = dialog:getInputText()
                        UIManager:close(dialog)
                        if word and word ~= "" then
                            self:performLookup(word)
                        end
                    end,
                },
            },
        },
    }
    UIManager:show(dialog)
    if dialog.onShowKeyboard then
        pcall(function() dialog:onShowKeyboard() end)
    end
end

function Ordpresse:formatFallback(data)
    if not data or type(data.entries) ~= "table" or #data.entries == 0 then
        return _("Ingen resultater fundet i Den Danske Ordpresse for: ") .. tostring(data and data.query or "")
    end
    local lines = {}
    for i, entry in ipairs(data.entries) do
        local header = entry.headword or data.query or ""
        if entry.homonym_index and #data.entries > 1 then
            header = string.format("%d. %s", entry.homonym_index, header)
        end
        if entry.part_of_speech and entry.part_of_speech ~= "" then
            header = header .. " (" .. entry.part_of_speech .. ")"
        end
        table.insert(lines, header)
        if entry.inflections and entry.inflections ~= "" then
            table.insert(lines, "Bøjning: " .. entry.inflections)
        end
        if type(entry.definitions) == "table" then
            for _, def in ipairs(entry.definitions) do
                table.insert(lines, "  • " .. tostring(def))
            end
        end
        if entry.etymology and entry.etymology ~= "" then
            table.insert(lines, "  [Etymologi / Kontekst]: " .. entry.etymology)
        end
        if i < #data.entries then
            table.insert(lines, "\\n" .. string.rep("─", 28) .. "\\n")
        end
    end
    return table.concat(lines, "\\n")
end

local function isReadableCaFileLocal(path)
    if type(path) ~= "string" or path == "" then return false end
    local f = io.open(path, "rb")
    if not f then return false end
    local chunk = f:read(64)
    f:close()
    return chunk ~= nil and #chunk > 0
end

local function findCaFileFallback(cfg)
    local bridge = package.loaded["ordpresse.bridge"] or package.loaded["ordpresse_bridge"]
    if type(bridge) == "table" and bridge.findCaFile then
        return bridge:findCaFile(cfg)
    end
    if type(cfg) == "table" and type(cfg.cafile) == "string" and cfg.cafile ~= "" then
        if isReadableCaFileLocal(cfg.cafile) then
            return cfg.cafile, nil
        end
    end
    local candidates = {
        plugin_dir .. "ca-bundle.crt",
        plugin_dir .. "cacert.pem",
    }
    if os and os.getenv then
        local env_file = os.getenv("SSL_CERT_FILE")
        if env_file and env_file ~= "" then table.insert(candidates, env_file) end
        local env_curl = os.getenv("CURL_CA_BUNDLE")
        if env_curl and env_curl ~= "" then table.insert(candidates, env_curl) end
    end
    table.insert(candidates, "data/ca-bundle.crt")
    table.insert(candidates, "certs/ca-bundle.crt")
    table.insert(candidates, "data/cacert.pem")
    table.insert(candidates, "certs/cacert.pem")
    if ok_ds and DataStorage and DataStorage.getDataDir then
        local ok_dd, data_dir = pcall(DataStorage.getDataDir, DataStorage)
        if ok_dd and type(data_dir) == "string" and data_dir ~= "" then
            data_dir = data_dir:gsub("/+$", "")
            table.insert(candidates, data_dir .. "/data/ca-bundle.crt")
            table.insert(candidates, data_dir .. "/certs/ca-bundle.crt")
            table.insert(candidates, data_dir .. "/plugins/ordpresse.koplugin/ca-bundle.crt")
        end
    end
    table.insert(candidates, "plugins/ordpresse.koplugin/ca-bundle.crt")
    table.insert(candidates, "/etc/ssl/certs/ca-certificates.crt")
    table.insert(candidates, "/etc/ssl/certs/ca-bundle.crt")
    table.insert(candidates, "/etc/pki/tls/certs/ca-bundle.crt")
    table.insert(candidates, "/etc/ssl/cert.pem")
    for _, p in ipairs(candidates) do
        if isReadableCaFileLocal(p) then
            return p, nil
        end
    end
    if ok_lfs and lfs and lfs.attributes then
        for _, d in ipairs({ "/system/etc/security/cacerts", "/etc/ssl/certs" }) do
            if lfs.attributes(d, "mode") == "directory" then
                return nil, d
            end
        end
    end
    return nil, nil
end

local function applyTlsOptionsFallback(req_tbl, cfg)
    local bridge = package.loaded["ordpresse.bridge"] or package.loaded["ordpresse_bridge"]
    if type(bridge) == "table" and bridge.applyTlsOptions then
        return bridge:applyTlsOptions(req_tbl, cfg)
    end
    if type(cfg) == "table" and cfg.tls_verify == false then
        req_tbl.verify = "none"
        return req_tbl
    end
    local cafile, capath = findCaFileFallback(cfg)
    if cafile then
        req_tbl.verify = "peer"
        req_tbl.cafile = cafile
    elseif capath then
        req_tbl.verify = "peer"
        req_tbl.capath = capath
    else
        req_tbl.verify = "none"
    end
    return req_tbl
end

function Ordpresse:httpGet(req_url, timeout_override)
    local bridge = package.loaded["ordpresse.bridge"]
    if bridge and bridge.httpGet then
        return bridge:httpGet(req_url, timeout_override)
    end

    local base_timeout = tonumber(config.timeout_seconds) or 10
    if base_timeout < 10 then base_timeout = 10 end
    local block_timeout = tonumber(timeout_override) or base_timeout
    if block_timeout < base_timeout then block_timeout = base_timeout end
    local total_timeout = block_timeout + 15

    local is_https = req_url:sub(1, 8) == "https://"
    local request_fn = http.request
    if is_https then
        local ok_https, https = pcall(require, "ssl.https")
        if not ok_https or not https then
            return false, nil, "tls_unavailable", ""
        end
        https.TIMEOUT = block_timeout
        request_fn = https.request
    else
        http.TIMEOUT = block_timeout
    end

    local ok_su, socketutil = pcall(require, "socketutil")

    local function doAttempt()
        local resp_body = {}
        local sink
        if ok_su and socketutil and socketutil.set_timeout then
            pcall(socketutil.set_timeout, socketutil, block_timeout, total_timeout)
        end
        if ok_su and socketutil and socketutil.table_sink then
            sink = socketutil.table_sink(resp_body)
        else
            sink = ltn12.sink.table(resp_body)
        end

        local ok, res, code_or_err = pcall(function()
            local req_tbl = {
                url = req_url,
                method = "GET",
                headers = {
                    ["X-API-Key"] = config.api_key or "",
                    ["Accept"] = "application/json, */*",
                    ["User-Agent"] = "KOReader-Ordpresse/" .. PLUGIN_VERSION,
                    ["Connection"] = "close",
                },
                sink = sink,
            }
            if is_https then
                applyTlsOptionsFallback(req_tbl, config)
            end
            return request_fn(req_tbl)
        end)

        if ok_su and socketutil and socketutil.reset_timeout then
            pcall(socketutil.reset_timeout, socketutil)
        end

        return ok, res, code_or_err, table.concat(resp_body)
    end

    local ok, res, status_code, body = doAttempt()
    if not ok or not res then
        pcall(socket.sleep, 0.3)
        ok, res, status_code, body = doAttempt()
    end

    return ok, res, status_code, body
end

function Ordpresse:lookupInEmbeddedBookCache(doc_path, word_lower)
    if not ok_archiver or not Archiver or not doc_path or not word_lower then return nil end
    if self.cached_book_path ~= doc_path then
        self.cached_book_path = doc_path
        self.book_lexcache = {}
        local ok, arc = pcall(function() return Archiver.Reader:new() end)
        if ok and arc and arc.open and arc:open(doc_path) then
            pcall(function()
                for entry in arc:iterate() do
                    if entry and entry.path == "META-INF/ordpresse_lexcache.json" then
                        local raw = arc:extractToMemory(entry.path)
                        if type(raw) == "string" and #raw > 0 then
                            local dec_ok, parsed = pcall(json.decode, raw)
                            if dec_ok and type(parsed) == "table" then
                                self.book_lexcache = parsed
                            end
                        end
                        break
                    end
                end
            end)
            pcall(arc.close, arc)
        end
    end
    return self.book_lexcache and self.book_lexcache[word_lower] or nil
end

local DICT_CACHE_MAX = 400

local function readFileSafe(path)
    local f = io.open(path, "rb")
    if not f then return nil end
    local content = f:read("*a")
    f:close()
    return content
end

function Ordpresse:getLocalDictCachePath()
    local data_dir = (ok_ds and DataStorage and DataStorage.getDataDir) and DataStorage:getDataDir() or "."
    local cache_dir = data_dir .. "/cache"
    ensureDir(cache_dir)
    return cache_dir .. "/ordpresse_dict_cache.json"
end

function Ordpresse:loadLocalDictCache()
    local raw = readFileSafe(self:getLocalDictCachePath())
    if raw and raw ~= "" then
        local ok_dec, data = pcall(json.decode, raw)
        if ok_dec and type(data) == "table" and type(data.entries) == "table" and type(data.order) == "table" then
            return data
        end
    end
    return { order = {}, entries = {} }
end

function Ordpresse:getLocalDictCache(word_lower)
    if not word_lower or word_lower == "" then return nil end
    local cache = self:loadLocalDictCache()
    return cache.entries and cache.entries[word_lower] or nil
end

function Ordpresse:saveLocalDictCache(word_lower, word_orig, text)
    if not word_lower or word_lower == "" or not text or text == "" then return end
    local cache = self:loadLocalDictCache()
    local new_order = {}
    for _, k in ipairs(cache.order) do
        if k ~= word_lower then
            table.insert(new_order, k)
        end
    end
    table.insert(new_order, word_lower)
    while #new_order > DICT_CACHE_MAX do
        local oldest = table.remove(new_order, 1)
        if oldest then cache.entries[oldest] = nil end
    end
    cache.order = new_order
    cache.entries[word_lower] = {
        word = word_orig,
        text = text,
        ts = os.time(),
    }
    local ok_enc, encoded = pcall(json.encode, cache)
    if ok_enc and type(encoded) == "string" then
        pcall(writeFileAtomic, self:getLocalDictCachePath(), encoded)
    end
end

function Ordpresse:saveWordToVocabBuilder(word)
    word = cleanWord(word)
    if word == "" then
        UIManager:show(InfoMessage:new{ text = _("Intet ord at gemme.") })
        return false
    end

    if self.ui and self.ui.vocabbuilder and self.ui.vocabbuilder.addWord then
        local ok_vb = pcall(function() self.ui.vocabbuilder:addWord(word) end)
        if ok_vb then
            UIManager:show(InfoMessage:new{ text = _("[✓] Gemt i Glosebog: ") .. word, timeout = 2 })
            return true
        end
    end

    local ok_sql, SQ3 = pcall(require, "lua-ljsqlite3/init")
    if not ok_sql or not SQ3 then
        UIManager:show(InfoMessage:new{ text = _("Glosebog (SQLite) er ikke tilgængelig.") })
        return false
    end
    local settings_dir = (ok_ds and DataStorage and DataStorage.getSettingsDir) and DataStorage:getSettingsDir() or "./settings"
    ensureDir(settings_dir)
    local db_path = settings_dir .. "/vocabulary_builder.sqlite3"
    local ok_open, conn = pcall(SQ3.open, db_path)
    if not ok_open or not conn then
        UIManager:show(InfoMessage:new{ text = _("Kunne ikke åbne Glosebog-databasen.") })
        return false
    end

    local book_title = "Ordpresse Opslag"
    if self.ui and self.ui.doc_props then
        book_title = self.ui.doc_props.display_title or self.ui.doc_props.title or book_title
    end
    local now = os.time()
    local saved = false
    pcall(function()
        conn:exec([[
            CREATE TABLE IF NOT EXISTS book_title (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS vocabulary (
                word TEXT PRIMARY KEY,
                title_id INTEGER,
                create_time INTEGER,
                review_time INTEGER,
                due_time INTEGER,
                review_count INTEGER DEFAULT 0,
                streak_count INTEGER DEFAULT 0,
                prev_context TEXT DEFAULT '',
                next_context TEXT DEFAULT ''
            );
        ]])
        local ins_b = conn:prepare("INSERT OR IGNORE INTO book_title (title) VALUES (?)")
        if ins_b then ins_b:bind(book_title); ins_b:step(); ins_b:close() end
        local sel_b = conn:prepare("SELECT id FROM book_title WHERE title = ?")
        local title_id = 1
        if sel_b then
            sel_b:bind(book_title)
            local r = sel_b:step()
            if r and r[1] then title_id = tonumber(r[1]) or 1 end
            sel_b:close()
        end
        local ins_w = conn:prepare([[
            INSERT OR IGNORE INTO vocabulary (word, title_id, create_time, review_time, due_time, review_count, streak_count, prev_context, next_context)
            VALUES (?, ?, ?, ?, ?, 0, 0, '', '')
        ]])
        if ins_w then
            ins_w:bind(word, title_id, now, now, now)
            ins_w:step()
            ins_w:close()
            saved = true
        end
    end)
    pcall(conn.close, conn)

    if saved then
        UIManager:show(InfoMessage:new{ text = _("[✓] Gemt i Glosebog: ") .. word, timeout = 2 })
    else
        UIManager:show(InfoMessage:new{ text = _("Kunne ikke gemme ordet i Glosebogen.") })
    end
    return saved
end

function Ordpresse:showLookupResult(word, title, text, opts)
    opts = opts or {}
    local viewer
    local action_row = {
        {
            text = _("[+] Gem i Glosebog"),
            callback = function()
                self:saveWordToVocabBuilder(word)
            end,
        },
        {
            text = _("[Ord] Slå andet ord op"),
            callback = function()
                closeWidgetSafe(viewer)
                self:showManualLookupDialog()
            end,
        },
        {
            text = _("[↻] Opdater"),
            callback = function()
                closeWidgetSafe(viewer)
                self:performLookup(word, true)
            end,
        },
    }
    viewer = TextViewer:new{
        title = title,
        text = text,
        buttons_table = { action_row },
    }
    UIManager:show(viewer)
end

function Ordpresse:showDiagnosticsDialog()
    local endpoint = config.endpoint_url or ""
    local api_key = config.api_key or ""
    local active_cfg = config
    local bridge = package.loaded["ordpresse.bridge"]
    if bridge and bridge.getConfig then
        local bcfg = bridge:getConfig()
        if bcfg and bcfg.endpoint_url and bcfg.endpoint_url ~= "" then
            endpoint = bcfg.endpoint_url
            api_key = bcfg.api_key or api_key
            active_cfg = bcfg
        end
    end

    local tls_status
    if endpoint:sub(1, 8) == "https://" then
        if type(active_cfg) == "table" and active_cfg.tls_verify == false then
            tls_status = "HTTPS (TLS verifikation slået fra)"
        else
            local cafile, capath = findCaFileFallback(active_cfg)
            if cafile then
                tls_status = "HTTPS (TLS verify=peer, CA: " .. cafile .. ")"
            elseif capath then
                tls_status = "HTTPS (TLS verify=peer, CA-mappe: " .. capath .. ")"
            else
                tls_status = "HTTPS (ingen CA-bundle fundet — verify=none)"
            end
        end
    elseif endpoint:sub(1, 7) == "http://" then
        tls_status = "HTTP (lokalt netværk)"
    else
        tls_status = "Ikke konfigureret"
    end

    local cache = self:loadLocalDictCache()
    local cache_count = #(cache.order or {})

    local settings_dir = (ok_ds and DataStorage and DataStorage.getSettingsDir) and DataStorage:getSettingsDir() or "./settings"
    local sync_pending = 0
    local raw_sq = readFileSafe(settings_dir .. "/ordpresse_sync_queue.json")
    if raw_sq then
        local ok_d, arr = pcall(json.decode, raw_sq)
        if ok_d and type(arr) == "table" then sync_pending = #arr end
    end
    local udklip_pending = (readFileSafe(settings_dir .. "/ordpresse_udklip_pending.json") ~= nil) and "Ja" or "Nej"

    local articles_pending = 0
    local data_dir = (ok_ds and DataStorage and DataStorage.getDataDir) and DataStorage:getDataDir() or "."
    local raw_art = readFileSafe(data_dir .. "/Artikler/.ordpresse_articles_index.json")
    if raw_art then
        local ok_a, idx = pcall(json.decode, raw_art)
        if ok_a and type(idx) == "table" then
            for _, entry in pairs(idx) do
                if type(entry) == "table" and entry.pending_read then
                    articles_pending = articles_pending + 1
                end
            end
        end
    end

    local ping_str = "Ikke testet (offline)"
    if endpoint ~= "" and (not NetworkMgr or not NetworkMgr.isConnected or NetworkMgr:isConnected()) then
        local t0 = socket.gettime and socket.gettime() or os.clock()
        local ok, res, code = self:httpGet(endpoint .. "?action=check_update", 5)
        local t1 = socket.gettime and socket.gettime() or os.clock()
        local ms = math.floor((t1 - t0) * 1000)
        if ok and res and code == 200 then
            ping_str = "OK (" .. tostring(ms) .. " ms)"
        else
            ping_str = "Fejl (" .. tostring(code or "timeout") .. ", " .. tostring(ms) .. " ms)"
        end
    end

    local auto_wifi = (G_reader_settings and G_reader_settings.isTrue and G_reader_settings:isTrue("ordpresse_auto_disable_wifi"))
        and "Aktiveret" or "Deaktiveret"

    local lines = {
        "Den Danske Ordpresse — Systemstatus & Diagnostik",
        string.rep("─", 32),
        "Plugin-version: v" .. PLUGIN_VERSION,
        "Enhedsnavn: " .. tostring(config.device_name or "KOReader"),
        "Server-adresse: " .. (endpoint ~= "" and endpoint or "(mangler)"),
        "Forbindelse / TLS: " .. tls_status,
        "API-nøgle: " .. (api_key ~= "" and "Konfigureret" or "Mangler!"),
        "Server-ping: " .. ping_str,
        "",
        "Lokal ordbogscache: " .. tostring(cache_count) .. " / " .. tostring(DICT_CACHE_MAX) .. " ord",
        "Ventende læsestatus (KoSync): " .. tostring(sync_pending),
        "Ventende udklipssync: " .. udklip_pending,
        "Ventende læst-markeringer (Avisen): " .. tostring(articles_pending),
        "Sluk Wi-Fi efter sync: " .. auto_wifi,
    }
    UIManager:show(TextViewer:new{
        title = _("[i] Ordpresse Diagnostik"),
        text = table.concat(lines, "\\n"),
    })
end

function Ordpresse:performLookup(raw_word, force_online)
    local word = cleanWord(raw_word)
    if word == "" then
        UIManager:show(InfoMessage:new{ text = _("Intet ord valgt.") })
        return
    end

    -- Trin 0: Hurtigt offline-opslag i bogens indlejrede ordbogscache (0 ms, intet Wi-Fi nødvendigt)
    if not force_online and self.ui and self.ui.document and self.ui.document.file then
        local cached = self:lookupInEmbeddedBookCache(self.ui.document.file, word:lower())
        if cached then
            local def_txt = cached.definition or cached.display_text or ""
            local pos_str = cached.pos and (" (" .. cached.pos .. ")") or ""
            local src_str = cached.source and ("\\n\\n[Kilde: " .. cached.source .. " — Offline Bogcache]") or ""
            self:showLookupResult(
                cached.headword or word,
                _("Den Danske Ordpresse (Offline Bogcache): ") .. (cached.headword or word),
                (cached.headword or word) .. pos_str .. "\\n\\n" .. def_txt .. src_str,
                { source = "embedded" }
            )
            return
        end
    end

    -- Trin 1: Enhedslokal vedvarende ordbogscache (hurtigst ved gentagne opslag & offline)
    if not force_online then
        local local_hit = self:getLocalDictCache(word:lower())
        if local_hit and local_hit.text and local_hit.text ~= "" then
            self:showLookupResult(
                local_hit.word or word,
                _("Den Danske Ordpresse (Lokal Cache): ") .. (local_hit.word or word),
                local_hit.text,
                { source = "local_cache" }
            )
            return
        end
    end

    if type(config.endpoint_url) ~= "string" or config.endpoint_url == "" then
        UIManager:show(InfoMessage:new{ text = _("Ordpresse mangler server-adresse i config.lua.") })
        return
    end

    if NetworkMgr and NetworkMgr.willRerunWhenOnline then
        if NetworkMgr:willRerunWhenOnline(function() self:performLookup(word, force_online) end) then
            return
        end
    end

    local loading = InfoMessage:new{
        text = _("[Ord] Slår '") .. word .. _("' op i Ordpresse..."),
    }
    UIManager:show(loading)

    UIManager:scheduleIn(0.05, function()
        local req_url = string.format("%s?q=%s", config.endpoint_url, url.escape(word))
        local ok, res, status_code, body = self:httpGet(req_url)

        closeWidgetSafe(loading)

        if not ok or not res or status_code ~= 200 then
            local err_msg = tostring(status_code or "timeout")
            if status_code == 401 then
                err_msg = _("Ugyldig API-nøgle.")
            elseif status_code == 429 then
                err_msg = _("For mange forespørgsler (hastighedsgrænse nået).")
            end
            UIManager:show(InfoMessage:new{
                text = _("Fejl under opslag (") .. err_msg .. _(")."),
            })
            return
        end

        local decode_ok, parsed = pcall(json.decode, body)
        if not decode_ok or type(parsed) ~= "table" then
            UIManager:show(InfoMessage:new{ text = _("Ugyldigt svar fra Ordpresse-serveren.") })
            return
        end

        local text = parsed.display_text
        if not text or text == "" then
            text = self:formatFallback(parsed)
        end

        self:saveLocalDictCache(word:lower(), word, text)
        self:showLookupResult(
            word,
            _("Den Danske Ordpresse: ") .. word,
            text,
            { source = "online" }
        )
    end)
end

function Ordpresse:checkForUpdates(interactive)
    if type(config.endpoint_url) ~= "string" or config.endpoint_url == "" then
        if interactive then
            UIManager:show(InfoMessage:new{ text = _("Ordpresse mangler server-adresse i config.lua.") })
        end
        return
    end
    if NetworkMgr and NetworkMgr.willRerunWhenOnline then
        if NetworkMgr:willRerunWhenOnline(function() self:checkForUpdates(interactive) end) then
            return
        end
    end

    local loading = InfoMessage:new{
        text = _("[↻] Søger efter opdateringer til Ordpresse..."),
    }
    UIManager:show(loading)

    UIManager:scheduleIn(0.05, function()
        local check_url = string.format("%s?action=check_update&client_version=%s", config.endpoint_url, url.escape(PLUGIN_VERSION))
        local ok, res, status_code, body = self:httpGet(check_url)

        closeWidgetSafe(loading)

        if not ok or not res or status_code ~= 200 then
            local err_msg = tostring(status_code or "timeout")
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke søge efter opdateringer (") .. err_msg .. _(")."),
            })
            return
        end

        local decode_ok, data = pcall(json.decode, body)
        if not decode_ok or type(data) ~= "table" then
            UIManager:show(InfoMessage:new{ text = _("Ugyldigt opdateringssvar fra serveren.") })
            return
        end

        local latest = data.latest_version
        if not latest or latest == PLUGIN_VERSION then
            if interactive then
                UIManager:show(InfoMessage:new{
                    text = _("Du har allerede den nyeste version af Ordpresse (v") .. PLUGIN_VERSION .. _(")."),
                })
            end
            return
        end

        local notes = data.release_notes and ("\\n\\n" .. _("Nyheder:") .. "\\n" .. tostring(data.release_notes)) or ""
        UIManager:show(ConfirmBox:new{
            text = _("Ny version af Ordpresse-pluginet er tilgængelig!") .. "\\n\\n"
                .. _("Nuværende: v") .. PLUGIN_VERSION .. "\\n"
                .. _("Nyeste: v") .. tostring(latest) .. notes .. "\\n\\n"
                .. _("Vil du hente og installere opdateringen nu?"),
            ok_text = _("Opdater nu"),
            cancel_text = _("Senere"),
            ok_callback = function()
                UIManager:nextTick(function()
                    self:downloadAndApplyUpdate(latest)
                end)
            end,
        })
    end)
end

function Ordpresse:downloadAndApplyUpdate(target_version)
    if type(config.endpoint_url) ~= "string" or config.endpoint_url == "" then
        UIManager:show(InfoMessage:new{ text = _("Ordpresse mangler server-adresse i config.lua.") })
        return
    end
    if NetworkMgr and NetworkMgr.willRerunWhenOnline then
        if NetworkMgr:willRerunWhenOnline(function() self:downloadAndApplyUpdate(target_version) end) then
            return
        end
    end

    local loading = InfoMessage:new{
        text = _("[↻] Henter og installerer opdatering..."),
    }
    UIManager:show(loading)

    UIManager:scheduleIn(0.05, function()
        local dl_url = string.format("%s?action=download_update", config.endpoint_url)
        local ok, res, status_code, body = self:httpGet(dl_url, 30)

        closeWidgetSafe(loading)

        if not ok or not res or status_code ~= 200 then
            local err_msg = tostring(status_code or "timeout")
            UIManager:show(InfoMessage:new{
                text = _("Fejl under hentning af opdatering (") .. err_msg .. _(")."),
            })
            return
        end

        local decode_ok, data = pcall(json.decode, body)
        if not decode_ok or type(data) ~= "table" or type(data.main_lua) ~= "string" or #data.main_lua < 500 then
            UIManager:show(InfoMessage:new{ text = _("Modtog ugyldig plugin-kode fra serveren.") })
            return
        end

        local syntax_ok, syntax_err = validateLuaSyntax(data.main_lua)
        if not syntax_ok then
            UIManager:show(InfoMessage:new{
                text = _("Modtog ugyldig Lua-syntaks fra serveren: ") .. tostring(syntax_err),
            })
            return
        end

        if type(data.sha256) == "string" and #data.sha256 == 64 then
            local ok_sha, sha2 = pcall(require, "ffi/sha2")
            if ok_sha and sha2 and type(sha2.sha256) == "function" then
                local ok_h, actual_hash = pcall(sha2.sha256, data.main_lua)
                if not ok_h or type(actual_hash) ~= "string" or actual_hash:lower() ~= data.sha256:lower() then
                    UIManager:show(InfoMessage:new{
                        text = _("Opdateringspakke fejlede SHA-256 integritetstjek og blev afvist."),
                    })
                    return
                end
            end
        end

        local base_dir = getPluginDir(self)
        local file_path = base_dir .. "main.lua"

        -- Sikkerhedskopi af eksisterende kernefiler foer overskrivning
        pcall(function()
            local old_m = io.open(file_path, "rb")
            if old_m then
                local content = old_m:read("*a")
                old_m:close()
                if content then writeFileSafe(base_dir .. ".main.lua.bak", content) end
            end
            local old_meta = io.open(base_dir .. "_meta.lua", "rb")
            if old_meta then
                local content = old_meta:read("*a")
                old_meta:close()
                if content then writeFileSafe(base_dir .. "._meta.lua.bak", content) end
            end
            local old_b = io.open(base_dir .. "bridge.lua", "rb")
            if old_b then
                local content = old_b:read("*a")
                old_b:close()
                if content then writeFileSafe(base_dir .. ".bridge.lua.bak", content) end
            end
        end)

        local write_ok, write_err = writeFileAtomic(file_path, data.main_lua)
        if not write_ok then
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke gemme opdatering: ") .. tostring(write_err),
            })
            return
        end

        if type(data.meta_lua) == "string" and #data.meta_lua > 50 and validateLuaSyntax(data.meta_lua) then
            writeFileAtomic(base_dir .. "_meta.lua", data.meta_lua)
        end

        if type(data.bridge_lua) == "string" and #data.bridge_lua > 50 and validateLuaSyntax(data.bridge_lua) then
            writeFileAtomic(base_dir .. "bridge.lua", data.bridge_lua)
        end

        local shown_version = tostring(data.version or target_version or "")
        UIManager:show(ConfirmBox:new{
            text = _("[✓] Ordpresse er opdateret til v") .. shown_version .. _("!") .. "\\n\\n"
                .. _("KOReader skal genstartes for at aktivere den nye version.") .. "\\n"
                .. _("Vil du genstarte KOReader nu?"),
            ok_text = _("Genstart nu"),
            cancel_text = _("Senere"),
            ok_callback = function()
                self:triggerRestart()
            end,
        })
    end)
end

-- ===================================================================
-- [Butik] Pakke-inspektion, Versions-tjek og Mappe-routing
-- ===================================================================

local ALLOWED_PKG_DIRS = {
    ["plugins"] = true,
    ["patches"] = true,
    ["fonts"] = true,
    ["data/hyph"] = true,
}

local function findPackageDest(item)
    local data_dir = (ok_ds and DataStorage and DataStorage.getDataDir) and DataStorage:getDataDir() or "./"
    local cat = item.category or "utility"
    local target_type = item.target_type or item.pkg_type or (cat == "patch" and "patch" or (cat == "resources" and "font" or "plugin"))
    local rel_dir = item.target_dir
    if not rel_dir or not ALLOWED_PKG_DIRS[rel_dir] then
        if target_type == "patch" then
            rel_dir = "patches"
        elseif target_type == "font" then
            rel_dir = "fonts"
        elseif target_type == "hyph" then
            rel_dir = "data/hyph"
        else
            rel_dir = "plugins"
        end
    end
    local raw_name = tostring(item.target_name or item.koplugin_name or item.id or "package")
    local safe_name = raw_name:gsub("[^%w%._%-]", "_"):gsub("^%.+", "")
    if safe_name == "" or safe_name == "." or safe_name == ".." then
        safe_name = "ordpresse_pkg"
    end
    local base_dir = data_dir .. "/" .. rel_dir
    local dest_dir = base_dir .. "/" .. safe_name
    local disabled_path = dest_dir .. ".disabled"
    local staging_dir = base_dir .. "/." .. safe_name .. ".tmp"
    local backup_dir = base_dir .. "/." .. safe_name .. ".bak"
    return {
        data_dir = data_dir,
        target_type = target_type,
        rel_dir = rel_dir,
        base_dir = base_dir,
        safe_name = safe_name,
        dest_dir = dest_dir,
        disabled_path = disabled_path,
        staging_dir = staging_dir,
        backup_dir = backup_dir,
    }
end

local function readInstalledVersion(target_type, target_path)
    if target_type == "patch" then
        local pf = io.open(target_path, "r")
        if pf then
            local head = pf:read(512) or ""
            pf:close()
            local ver = head:match("@version%s+([%w%.%-_]+)")
            if ver and ver ~= "" then
                return ver
            end
        end
        return nil
    end

    -- 1. Tjek .version fil først (bruges af fonts, hyph og nyinstallerede plugins)
    local vf = io.open(target_path .. "/.version", "r")
    if vf then
        local line = vf:read("*l")
        vf:close()
        if line and line ~= "" then
            return line:gsub("^%s+", ""):gsub("%s+$", "")
        end
    end

    -- 2. Hvis plugin, læs _meta.lua
    if target_type == "plugin" then
        local mf = io.open(target_path .. "/_meta.lua", "r")
        if mf then
            local mcontent = mf:read("*a")
            mf:close()
            if mcontent then
                local ver = mcontent:match('version%s*=%s*"(.-)"') or mcontent:match("version%s*=%s*'(.-)'")
                if ver and ver ~= "" then
                    return ver
                end
            end
        end
    end
    return nil
end

local function inspectInstalledPackage(item)
    local paths = findPackageDest(item)
    local is_installed = false
    local is_disabled = false
    local installed_version = nil
    local has_backup = false

    if ok_lfs and lfs and lfs.attributes then
        if lfs.attributes(paths.backup_dir, "mode") ~= nil then
            has_backup = true
        end

        local expected_mode = (paths.target_type == "patch") and "file" or "directory"
        local dest_mode = lfs.attributes(paths.dest_dir, "mode")
        local disabled_mode = lfs.attributes(paths.disabled_path, "mode")

        if dest_mode == expected_mode or (paths.target_type ~= "patch" and dest_mode ~= nil) then
            is_installed = true
            is_disabled = false
            installed_version = readInstalledVersion(paths.target_type, paths.dest_dir)
        elseif disabled_mode == expected_mode or (paths.target_type ~= "patch" and disabled_mode ~= nil) then
            is_installed = true
            is_disabled = true
            installed_version = readInstalledVersion(paths.target_type, paths.disabled_path)
        end
    end

    if not is_installed and (item.id == "opds-catalog" or item.target_type == "opds_setting" or item.koplugin_name == "ordpresse_opds.koplugin") then
        local is_configured = false

        -- 1. Tjek opds.lua via LuaSettings
        local ok_ds_local, DataStorageLocal = pcall(require, "datastorage")
        local settings_dir = (ok_ds_local and DataStorageLocal and DataStorageLocal.getSettingsDir) and DataStorageLocal:getSettingsDir() or "./settings"
        local ok_ls, LuaSettings = pcall(require, "luasettings")
        if ok_ls and LuaSettings then
            local opds_file = settings_dir .. "/opds.lua"
            local ok_open, opds_settings = pcall(LuaSettings.open, LuaSettings, opds_file)
            if ok_open and opds_settings then
                local s = opds_settings:readSetting("servers") or opds_settings:readSetting("catalogs")
                if type(s) == "table" then
                    for _, entry in ipairs(s) do
                        if isOrdpresseOpdsEntry(entry, "") then
                            is_configured = true
                            break
                        end
                    end
                end
            end
        end

        -- 2. Tjek G_reader_settings
        if not is_configured and G_reader_settings then
            local servers = G_reader_settings:readSetting("opds_servers") or {}
            for _, s in ipairs(servers) do
                if isOrdpresseOpdsEntry(s, "") then
                    is_configured = true
                    break
                end
            end
        end

        if is_configured then
            return {
                is_installed = true,
                is_disabled = false,
                installed_version = item.version,
                has_backup = has_backup,
                status = "installed",
                paths = paths,
            }
        end
    end

    local status = "not_installed"
    if is_installed then
        if is_disabled then
            status = "disabled"
        elseif installed_version and installed_version ~= "" and item.version and item.version ~= "" then
            if installed_version == item.version then
                status = "installed"
            else
                status = "update_available"
            end
        else
            status = "installed"
        end
    end

    return {
        is_installed = is_installed,
        is_disabled = is_disabled,
        installed_version = installed_version,
        has_backup = has_backup,
        status = status,
        paths = paths,
    }
end

-- ===================================================================
-- [Butik] Katalog, Detaljevisning og Opdater Alle
-- ===================================================================

function Ordpresse:openPluginStore()
    if type(config.endpoint_url) ~= "string" or config.endpoint_url == "" then
        UIManager:show(InfoMessage:new{ text = _("Ordpresse mangler server-adresse i config.lua.") })
        return
    end
    if NetworkMgr and NetworkMgr.willRerunWhenOnline then
        if NetworkMgr:willRerunWhenOnline(function() self:openPluginStore() end) then
            return
        end
    end

    local loading = InfoMessage:new{
        text = _("[Butik] Henter butik-katalog..."),
    }
    UIManager:show(loading)

    UIManager:scheduleIn(0.05, function()
        local catalog_url = string.format("%s?action=store_catalog", config.endpoint_url)
        local ok, res, status_code, body = self:httpGet(catalog_url)

        closeWidgetSafe(loading)

        if not ok or not res or status_code ~= 200 then
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke hente butik-kataloget (") .. tostring(status_code or "timeout") .. _(")."),
            })
            return
        end

        local decode_ok, catalog = pcall(json.decode, body)
        if not decode_ok or type(catalog) ~= "table" then
            UIManager:show(InfoMessage:new{ text = _("Ugyldigt katalog-svar fra serveren.") })
            return
        end

        if #catalog == 0 then
            UIManager:show(InfoMessage:new{ text = _("Butikskataloget er tomt.") })
            return
        end

        self:showPluginCatalog(catalog)
    end)
end

function Ordpresse:showPluginCatalog(catalog)
    self._last_catalog = catalog

    local outdated = {}
    for _, p in ipairs(catalog) do
        p._info = inspectInstalledPackage(p)
        p._status = p._info.status
        p._installed_version = p._info.installed_version
        p._has_backup = p._info.has_backup
        p._paths = p._info.paths
        if p._status == "update_available" then
            table.insert(outdated, p)
        end
    end

    self._store_catalog = catalog
    self._store_category = self._store_category or "all"

    local ok_menu, Menu = pcall(require, "ui/widget/menu")
    if ok_menu and Menu then
        local function matchesCategory(item, cat)
            if not cat or cat == "all" then return true end
            local icat = (item.category or ""):lower()
            local ttype = (item.target_type or item.pkg_type or ""):lower()
            if cat == "plugins" then
                return icat ~= "patch" and icat ~= "resources" and ttype ~= "patch" and ttype ~= "font" and ttype ~= "hyph"
            elseif cat == "patches" then
                return icat == "patch" or ttype == "patch"
            elseif cat == "resources" then
                return icat == "resources" or ttype == "font" or ttype == "hyph"
            end
            return true
        end

        local menu_items = {}
        local cat_tabs = {
            { id = "all", label = _("Alle") },
            { id = "plugins", label = _("Plugins") },
            { id = "patches", label = _("Patches") },
            { id = "resources", label = _("Typografi") },
        }
        for _idx, tab in ipairs(cat_tabs) do
            local active = (self._store_category == tab.id)
            table.insert(menu_items, {
                text = (active and "[•] Kategori: " or "[ ] Kategori: ") .. tab.label,
                mandatory = active and _("Aktiv") or _("Skift"),
                bold = active,
                callback = function()
                    self._store_category = tab.id
                    closeWidgetSafe(self._store_dialog)
                    self._store_dialog = nil
                    self:showPluginCatalog(catalog)
                end,
            })
        end

        if (self._pending_restart_count or 0) > 0 then
            table.insert(menu_items, {
                text = _("[↻] Genstart KOReader nu (") .. tostring(self._pending_restart_count) .. _(" ændringer)"),
                mandatory = _("Genstart"),
                bold = true,
                callback = function()
                    closeWidgetSafe(self._store_dialog)
                    self._store_dialog = nil
                    self:triggerRestart()
                end,
            })
        end

        if #outdated > 0 then
            table.insert(menu_items, {
                text = _("[↻] Opdater alle (") .. tostring(#outdated) .. _(" opdateringer)"),
                mandatory = _("Opdater"),
                bold = true,
                callback = function()
                    closeWidgetSafe(self._store_dialog)
                    self._store_dialog = nil
                    self:updateAllPlugins(outdated)
                end,
            })
        end

        for _idx, p in ipairs(catalog) do
            if matchesCategory(p, self._store_category) then
                local prefix = "[+] "
                local status_col = "~" .. tostring(p.size_estimate_kb or "?") .. " KB"
                if p._status == "update_available" then
                    prefix = "[↻] "
                    status_col = "v" .. tostring(p._installed_version or "?") .. " → v" .. tostring(p.version)
                elseif p._status == "disabled" then
                    prefix = "[||] "
                    status_col = "Pause · v" .. tostring(p._installed_version or p.version)
                elseif p._status == "installed" then
                    prefix = "[✓] "
                    status_col = "v" .. tostring(p._installed_version or p.version)
                end

                table.insert(menu_items, {
                    text = prefix .. p.name,
                    mandatory = status_col,
                    callback = function()
                        self:showPluginDetail(p)
                    end,
                })
            end
        end

        self._store_dialog = Menu:new{
            title = _("Ordpresse Butik (Plugins, Patches & Ressourcer)"),
            item_table = menu_items,
            is_borderless = true,
            is_popout = false,
            close_callback = function()
                self._store_dialog = nil
            end,
        }
        UIManager:show(self._store_dialog)
        return
    end

    local ok_bd, ButtonDialog = pcall(require, "ui/widget/buttondialog")
    if not ok_bd or not ButtonDialog then
        local lines = {}
        if #outdated > 0 then
            table.insert(lines, "=== " .. tostring(#outdated) .. " OPDATERINGER TILGÆNGELIGE ===")
            table.insert(lines, "")
        end
        for _, p in ipairs(catalog) do
            local mark = p._status == "update_available" and "[↻] [Opdater]"
                or (p._status == "disabled" and "[||] [Sat på pause]"
                or (p._status == "installed" and "[✓] [Installeret]" or "[+] [Ny]"))
            table.insert(lines, mark .. " " .. p.name .. " (v" .. p.version .. ")")
            table.insert(lines, "  " .. p.description)
            table.insert(lines, "")
        end
        UIManager:show(TextViewer:new{
            title = _("Ordpresse Butik"),
            text = table.concat(lines, "\\n"),
        })
        return
    end

    local buttons = {}

    -- Top-knap hvis der findes opdateringer
    if #outdated > 0 then
        table.insert(buttons, {
            {
                text = _("[↻] Opdater alle (") .. tostring(#outdated) .. _(" opdateringer)"),
                font_bold = true,
                callback = function()
                    closeWidgetSafe(self._store_dialog)
                    self._store_dialog = nil
                    self:updateAllPlugins(outdated)
                end,
            }
        })
    end

    for _, p in ipairs(catalog) do
        local prefix = "[+] "
        local suffix = "  (v" .. p.version .. ")"
        if p._status == "update_available" then
            prefix = "[↻] "
            local from_ver = p._installed_version and ("v" .. p._installed_version .. " → ") or ""
            suffix = "  (" .. from_ver .. "v" .. p.version .. ")"
        elseif p._status == "disabled" then
            prefix = "[||] "
            suffix = "  (Pause · v" .. (p._installed_version or p.version) .. ")"
        elseif p._status == "installed" then
            prefix = "[✓] "
            suffix = "  (v" .. (p._installed_version or p.version) .. ")"
        end

        table.insert(buttons, {
            {
                text = prefix .. p.name .. suffix,
                callback = function()
                    self:showPluginDetail(p)
                end,
            },
        })
    end

    table.insert(buttons, {
        {
            text = _("Luk"),
            callback = function()
                closeWidgetSafe(self._store_dialog)
                self._store_dialog = nil
            end,
        },
    })

    self._store_dialog = ButtonDialog:new{
        title = _("Ordpresse Butik (Plugins, Patches & Ressourcer)"),
        buttons = buttons,
    }
    UIManager:show(self._store_dialog)
end

function Ordpresse:showPluginDetail(plugin)
    closeWidgetSafe(self._store_dialog)
    self._store_dialog = nil

    -- Gen-inspektér altid frisk tilstand fra filsystemet
    plugin._info = inspectInstalledPackage(plugin)
    plugin._status = plugin._info.status
    plugin._installed_version = plugin._info.installed_version
    plugin._has_backup = plugin._info.has_backup
    plugin._paths = plugin._info.paths

    local category_label = (plugin.category or "utility"):upper()
    if category_label == "RESOURCES" then
        category_label = "RESSOURCER (TYPOGRAFI)"
    elseif category_label == "PATCH" then
        category_label = "USER PATCH (patches/)"
    end

    local target_desc = (plugin._paths and plugin._paths.rel_dir) or "plugins"
    local is_lifecycle_manageable = (plugin._paths and (plugin._paths.target_type == "plugin" or plugin._paths.target_type == "patch"))

    local status_line
    if plugin._status == "update_available" then
        status_line = "[↻] Opdatering tilgængelig! (Installeret: v" .. tostring(plugin._installed_version) .. ")"
    elseif plugin._status == "disabled" then
        status_line = "[||] Installeret, men sat på pause (v" .. tostring(plugin._installed_version or plugin.version) .. ")"
    elseif plugin._status == "installed" then
        status_line = "[✓] Installeret & Aktiv (v" .. tostring(plugin._installed_version or plugin.version) .. ")"
    else
        status_line = "[+] Ikke installeret"
    end

    local detail_lines = {
        plugin.name,
        string.rep("─", 22),
        "Status: " .. status_line,
        "Kategori: " .. category_label,
        "Forfatter: " .. (plugin.author or "ukendt"),
        "Placering: " .. target_desc .. "/" .. (plugin._paths and plugin._paths.safe_name or plugin.koplugin_name),
        "Størrelse: ~" .. tostring(plugin.size_estimate_kb or "?") .. " KB",
        "",
        plugin.description,
    }

    if plugin._has_backup then
        table.insert(detail_lines, "")
        table.insert(detail_lines, "Sikkerhedskopi: [<<] Forrige version gemt og klar til rollback.")
    end

    if plugin.install_note and plugin.install_note ~= "" then
        table.insert(detail_lines, "")
        table.insert(detail_lines, "[i] " .. plugin.install_note)
    end

    local detail_text = table.concat(detail_lines, "\\n")
    local ok_bd, ButtonDialog = pcall(require, "ui/widget/buttondialog")
    if ok_bd and ButtonDialog then
        local pkg_dialog
        local action_buttons = {}

        if plugin._status == "not_installed" then
            table.insert(action_buttons, {
                {
                    text = string.format(_("[+] Installer (~%d KB)"), tonumber(plugin.size_estimate_kb) or 15),
                    is_enter_default = true,
                    callback = function()
                        closeWidgetSafe(pkg_dialog)
                        UIManager:nextTick(function()
                            self:installPlugin(plugin)
                        end)
                    end,
                },
            })
        else
            local update_text = (plugin._status == "update_available")
                and (_("[↻] Opdater til v") .. tostring(plugin.version))
                or (_("[↻] Geninstaller v") .. tostring(plugin.version))

            if is_lifecycle_manageable and plugin.id ~= "ordpresse" then
                local toggle_text = (plugin._status == "disabled") and _("[>] Aktiver") or _("[||] Deaktiver")
                table.insert(action_buttons, {
                    {
                        text = toggle_text,
                        callback = function()
                            closeWidgetSafe(pkg_dialog)
                            self:togglePackageEnable(plugin)
                        end,
                    },
                    {
                        text = update_text,
                        callback = function()
                            closeWidgetSafe(pkg_dialog)
                            UIManager:nextTick(function()
                                self:installPlugin(plugin)
                            end)
                        end,
                    },
                })
            else
                table.insert(action_buttons, {
                    {
                        text = update_text,
                        callback = function()
                            closeWidgetSafe(pkg_dialog)
                            UIManager:nextTick(function()
                                self:installPlugin(plugin)
                            end)
                        end,
                    },
                })
            end

            if plugin.can_uninstall ~= false and plugin.id ~= "ordpresse" then
                table.insert(action_buttons, {
                    {
                        text = _("[×] Afinstaller fra enhed"),
                        callback = function()
                            closeWidgetSafe(pkg_dialog)
                            self:uninstallPackage(plugin)
                        end,
                    },
                })
            end
        end

        if plugin._has_backup then
            table.insert(action_buttons, {
                {
                    text = _("[<<] Gendan forrige (Rollback)"),
                    callback = function()
                        closeWidgetSafe(pkg_dialog)
                        self:confirmRollback(plugin)
                    end,
                },
            })
        end

        table.insert(action_buttons, {
            {
                text = _("Tilbage til butik"),
                callback = function()
                    closeWidgetSafe(pkg_dialog)
                    if self._last_catalog then
                        UIManager:nextTick(function()
                            self:showPluginCatalog(self._last_catalog)
                        end)
                    end
                end,
            },
        })

        pkg_dialog = ButtonDialog:new{
            title = detail_text,
            buttons = action_buttons,
            width_factor = 0.92,
        }
        UIManager:show(pkg_dialog)
        return
    end

    -- Fallback til ConfirmBox hvis ButtonDialog mangler
    local action_text = _("[+] Installer")
    if plugin._status == "update_available" then
        action_text = _("[↻] Opdater til v") .. tostring(plugin.version)
    elseif plugin._status == "installed" or plugin._status == "disabled" then
        action_text = _("[✓] Geninstaller v") .. tostring(plugin.version)
    end

    UIManager:show(ConfirmBox:new{
        text = detail_text,
        ok_text = action_text,
        cancel_text = _("Tilbage"),
        ok_callback = function()
            UIManager:nextTick(function()
                self:installPlugin(plugin)
            end)
        end,
        cancel_callback = function()
            if self._last_catalog then
                UIManager:nextTick(function()
                    self:showPluginCatalog(self._last_catalog)
                end)
            end
        end,
    })
end

-- ===================================================================
-- [Butik] Livscyklus: [||] Deaktiver, [>] Aktiver & [×] Afinstaller
-- ===================================================================

function Ordpresse:togglePackageEnable(plugin)
    if type(plugin) ~= "table" or plugin.id == "ordpresse" then
        UIManager:show(InfoMessage:new{ text = _("Kerne-pluginet 'Den Danske Ordpresse' kan ikke sættes på pause.") })
        return
    end

    local info = inspectInstalledPackage(plugin)
    local paths = info.paths
    if not info.is_installed then return end

    if info.status == "disabled" then
        local ok, err = os.rename(paths.disabled_path, paths.dest_dir)
        if not ok then
            local mv_ret = os.execute("mv " .. shellEscapeArg(paths.disabled_path) .. " " .. shellEscapeArg(paths.dest_dir))
            ok = (mv_ret == 0 or mv_ret == true)
        end
        if ok then
            UIManager:show(ConfirmBox:new{
                text = _("[>] '") .. tostring(plugin.name or plugin.id) .. _("' er nu aktiveret igen.") .. "\\n\\n"
                    .. _("Genstart KOReader for at indlæse pakken.") .. "\\n"
                    .. _("Vil du genstarte KOReader nu?"),
                ok_text = _("Genstart nu"),
                cancel_text = _("Senere"),
                ok_callback = function()
                    self:triggerRestart()
                end,
            })
        else
            UIManager:show(InfoMessage:new{ text = _("Kunne ikke aktivere pakken: ") .. tostring(err or "fejl") })
        end
    else
        removePath(paths.disabled_path)
        local ok, err = os.rename(paths.dest_dir, paths.disabled_path)
        if not ok then
            local mv_ret = os.execute("mv " .. shellEscapeArg(paths.dest_dir) .. " " .. shellEscapeArg(paths.disabled_path))
            ok = (mv_ret == 0 or mv_ret == true)
        end
        if ok then
            UIManager:show(ConfirmBox:new{
                text = _("[||] '") .. tostring(plugin.name or plugin.id) .. _("' er nu sat på pause.") .. "\\n\\n"
                    .. _("Genstart KOReader for at anvende ændringen.") .. "\\n"
                    .. _("Vil du genstarte KOReader nu?"),
                ok_text = _("Genstart nu"),
                cancel_text = _("Senere"),
                ok_callback = function()
                    self:triggerRestart()
                end,
            })
        else
            UIManager:show(InfoMessage:new{ text = _("Kunne ikke deaktivere pakken: ") .. tostring(err or "fejl") })
        end
    end
end

function Ordpresse:uninstallPackage(plugin)
    if type(plugin) ~= "table" or plugin.can_uninstall == false or plugin.id == "ordpresse" then
        UIManager:show(InfoMessage:new{
            text = _("Kerne-pluginet 'Den Danske Ordpresse' kan ikke afinstalleres herfra."),
        })
        return
    end

    local info = inspectInstalledPackage(plugin)
    if not info.is_installed then return end
    local paths = info.paths
    local current_path = (info.status == "disabled") and paths.disabled_path or paths.dest_dir

    UIManager:show(ConfirmBox:new{
        text = _("Vil du afinstallere '") .. tostring(plugin.name or plugin.id) .. _("'?") .. "\\n\\n"
            .. _("Pakken fjernes fra enheden, men kan altid hentes igen fra butikken."),
        ok_text = _("[×] Afinstaller"),
        cancel_text = _("Annuller"),
        ok_callback = function()
            local ok = false
            if paths.target_type == "patch" then
                ok = os.remove(current_path) ~= nil
                pcall(os.remove, paths.dest_dir)
                pcall(os.remove, paths.disabled_path)
                pcall(os.remove, paths.backup_dir)
            else
                ok = removePath(current_path)
                removePath(paths.dest_dir)
                removePath(paths.disabled_path)
                removePath(paths.backup_dir)
            end

            if ok then
                UIManager:show(ConfirmBox:new{
                    text = _("[×] '") .. tostring(plugin.name or plugin.id) .. _("' er afinstalleret.") .. "\\n\\n"
                        .. _("Vil du genstarte KOReader nu?"),
                    ok_text = _("Genstart nu"),
                    cancel_text = _("Senere"),
                    ok_callback = function()
                        self:triggerRestart()
                    end,
                })
            else
                UIManager:show(InfoMessage:new{
                    text = _("Kunne ikke fjerne filerne for ") .. tostring(plugin.name or plugin.id),
                })
            end
        end,
    })
end

-- ===================================================================
-- [Butik] Sikker Installation, Staging, Validering & Rollback
-- ===================================================================

function Ordpresse:installPlugin(plugin, on_finish_callback)
    if type(plugin) ~= "table" or type(plugin.id) ~= "string" then
        if on_finish_callback then on_finish_callback(false) end
        UIManager:show(InfoMessage:new{ text = _("Ugyldige pakke-data.") })
        return
    end

    if plugin.id == "opds-catalog" then
        pcall(function() self:setupOpdsCatalog() end)
    end

    local bridge = package.loaded["ordpresse.bridge"]
    local endpoint = config.endpoint_url
    if bridge and bridge.getConfig then
        local bcfg = bridge:getConfig()
        if bcfg and bcfg.endpoint_url and bcfg.endpoint_url ~= "" then
            endpoint = bcfg.endpoint_url
        end
    end

    if type(endpoint) ~= "string" or endpoint == "" then
        if on_finish_callback then on_finish_callback(false) end
        UIManager:show(InfoMessage:new{ text = _("Ordpresse mangler server-adresse i config.lua.") })
        return
    end

    if NetworkMgr and NetworkMgr.willRerunWhenOnline then
        if NetworkMgr:willRerunWhenOnline(function() self:installPlugin(plugin, on_finish_callback) end) then
            return
        end
    end

    local loading = InfoMessage:new{
        text = _("[+] Henter ") .. tostring(plugin.name or plugin.id) .. _("..."),
    }
    UIManager:show(loading)

    UIManager:scheduleIn(0.05, function()
        local dl_url = string.format(
            "%s?action=store_download&id=%s",
            endpoint,
            url.escape(plugin.id)
        )

        local ok, res, status_code, body = self:httpGet(dl_url, 60)
        closeWidgetSafe(loading)

        if not ok or not res or status_code ~= 200 then
            if on_finish_callback then on_finish_callback(false) end
            UIManager:show(InfoMessage:new{
                text = _("Fejl ved download af pakke (") .. tostring(status_code or "timeout") .. _(")."),
            })
            return
        end

        local target_type = plugin.target_type or plugin.pkg_type or (plugin.category == "patch" and "patch" or (plugin.category == "resources" and "font" or "plugin"))
        local min_size = (target_type == "patch") and 32 or 100
        if not body or #body < min_size then
            if on_finish_callback then on_finish_callback(false) end
            UIManager:show(InfoMessage:new{
                text = _("Modtog tom eller ugyldig pakke-fil."),
            })
            return
        end

        if not ok_ds or not DataStorage or not DataStorage.getDataDir then
            if on_finish_callback then on_finish_callback(false) end
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke tilgå KOReader-datamappen."),
            })
            return
        end

        local data_dir = DataStorage:getDataDir()
        local safe_koplugin = tostring(plugin.target_name or plugin.koplugin_name or plugin.id or "package"):gsub("[^%w%._%-]", "_"):gsub("^%.+", "")
        if safe_koplugin == "" or safe_koplugin == "." or safe_koplugin == ".." then
            safe_koplugin = "ordpresse_pkg"
        end

        -- Særlig hurtigsti til KOReader User Patches (enkeltstående .lua-fil i patches/)
        if target_type == "patch" or plugin.target_dir == "patches" then
            local syntax_ok, syntax_err = validateLuaSyntax(body)
            if not syntax_ok then
                if on_finish_callback then on_finish_callback(false) end
                UIManager:show(InfoMessage:new{
                    text = _("Ugyldig Lua-syntaks i patch: ") .. tostring(syntax_err),
                })
                return
            end

            local patches_dir = data_dir .. "/patches"
            if not ensureDir(patches_dir) then
                if on_finish_callback then on_finish_callback(false) end
                UIManager:show(InfoMessage:new{ text = _("Kunne ikke oprette patches-mappen.") })
                return
            end

            local final_patch = patches_dir .. "/" .. safe_koplugin
            local disabled_patch = final_patch .. ".disabled"
            local backup_patch = patches_dir .. "/." .. safe_koplugin .. ".bak"

            if ok_lfs and lfs and lfs.attributes and lfs.attributes(final_patch, "mode") == "file" then
                pcall(os.remove, backup_patch)
                pcall(os.rename, final_patch, backup_patch)
            end
            pcall(os.remove, disabled_patch)

            local w_ok, w_err = writeFileAtomic(final_patch, body)
            if not w_ok then
                if ok_lfs and lfs and lfs.attributes and lfs.attributes(backup_patch, "mode") == "file" then
                    pcall(os.rename, backup_patch, final_patch)
                end
                if on_finish_callback then on_finish_callback(false) end
                UIManager:show(InfoMessage:new{
                    text = _("Kunne ikke gemme patch-fil: ") .. tostring(w_err),
                })
                return
            end

            if on_finish_callback then
                on_finish_callback(true)
                return
            end

            self._pending_restart_count = (self._pending_restart_count or 0) + 1
            UIManager:show(ConfirmBox:new{
                text = _("[✓] Patchen '") .. tostring(plugin.name or plugin.id) .. _("' (v") .. tostring(plugin.version or "1.7.1") .. _(") er installeret i patches/!") .. "\\n\\n"
                    .. _("KOReader skal genstartes for at aktivere patchen.") .. "\\n"
                    .. _("Vil du genstarte KOReader nu?"),
                ok_text = _("Genstart nu"),
                cancel_text = _("Fortsæt i Butik"),
                ok_callback = function()
                    self:triggerRestart()
                end,
                cancel_callback = function()
                    if self._store_catalog then
                        UIManager:nextTick(function()
                            self:showPluginCatalog(self._store_catalog)
                        end)
                    end
                end,
            })
            return
        end

        local tmp_dir = data_dir .. "/cache"
        if not ensureDir(tmp_dir) then
            if on_finish_callback then on_finish_callback(false) end
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke oprette cache-mappen."),
            })
            return
        end

        -- Bestem målmappe afhængigt af type (plugins, fonts, data/hyph)
        local plugins_dir = data_dir .. "/plugins"
        local staging_dir = plugins_dir .. "/." .. safe_koplugin .. ".tmp"
        local target_dir = plugins_dir .. "/" .. safe_koplugin
        local backup_dir = plugins_dir .. "/." .. safe_koplugin .. ".bak"
        local base_dir = plugins_dir

        if target_type == "font" or plugin.target_dir == "fonts" then
            local fonts_dir = data_dir .. "/fonts"
            ensureDir(fonts_dir)
            base_dir = fonts_dir
            target_dir = fonts_dir .. "/" .. safe_koplugin
            staging_dir = fonts_dir .. "/." .. safe_koplugin .. ".tmp"
            backup_dir = fonts_dir .. "/." .. safe_koplugin .. ".bak"
        elseif target_type == "hyph" or plugin.target_dir == "data/hyph" then
            local hyph_dir = data_dir .. "/data/hyph"
            ensureDir(hyph_dir)
            base_dir = hyph_dir
            target_dir = hyph_dir .. "/" .. safe_koplugin
            staging_dir = hyph_dir .. "/." .. safe_koplugin .. ".tmp"
            backup_dir = hyph_dir .. "/." .. safe_koplugin .. ".bak"
        else
            if not ensureDir(plugins_dir) then
                if on_finish_callback then on_finish_callback(false) end
                UIManager:show(InfoMessage:new{
                    text = _("Kunne ikke oprette plugins-mappen."),
                })
                return
            end
        end

        local zip_path = tmp_dir .. "/ordpresse_" .. safe_koplugin .. ".zip"
        local zip_ok, zip_err = writeFileSafe(zip_path, body)
        if not zip_ok then
            if on_finish_callback then on_finish_callback(false) end
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke gemme pakke-filen: ") .. tostring(zip_err),
            })
            return
        end

        removePath(staging_dir)

        local extract_ok = false
        local extracted_files = 0
        local extract_err = nil

        -- Metode 1: ffi/archiver
        local ok_arc, Archiver = pcall(require, "ffi/archiver")
        if ok_arc and Archiver and Archiver.Reader and ensureDir(staging_dir) then
            local arc_ok, arc_err = pcall(function()
                local reader = Archiver.Reader:new()
                if not reader:open(zip_path) then
                    error(reader.err or "kunne ikke åbne zip-arkiv")
                end
                local prefix = nil
                local run_ok, run_err = pcall(function()
                    for entry in reader:iterate() do
                        local raw_path = entry and entry.path
                        if type(raw_path) == "string" and raw_path ~= "" then
                            local clean_path = raw_path:gsub("^%./+", "")
                            if prefix == nil then
                                prefix = clean_path:match("^([^/]+/)") or ""
                            end

                            local relative = clean_path
                            if prefix ~= "" then
                                if clean_path:sub(1, #prefix) == prefix then
                                    relative = clean_path:sub(#prefix + 1)
                                else
                                    relative = ""
                                end
                            end

                            local is_dir = (entry.mode == "directory") or (relative:sub(-1) == "/")
                            local has_traversal = ("/" .. relative .. "/"):find("/../", 1, true) ~= nil
                            if relative ~= ""
                                and relative:sub(1, 1) ~= "/"
                                and not relative:match("^%.")
                                and not has_traversal then
                                local rel_clean = is_dir and relative:gsub("/+$", "") or relative
                                if rel_clean ~= "" then
                                    local dest = staging_dir .. "/" .. rel_clean
                                    if is_dir then
                                        if not ensureDir(dest) then
                                            error("kunne ikke oprette mappe: " .. rel_clean)
                                        end
                                    elseif entry.mode == "file" or entry.mode == nil then
                                        local parent = dest:match("^(.*)/[^/]+$")
                                        if parent and not ensureDir(parent) then
                                            error("kunne ikke oprette mappe til fil: " .. rel_clean)
                                        end
                                        local entry_size = tonumber(entry.size) or 0
                                        local content
                                        if entry_size == 0 then
                                            content = ""
                                        else
                                            content = reader:extractToMemory(raw_path)
                                            if content == nil then
                                                error(reader.err or ("udpakningsfejl: " .. rel_clean))
                                            end
                                        end
                                        local w_ok, w_err = writeFileSafe(dest, content)
                                        if not w_ok then
                                            error("skrivefejl: " .. tostring(w_err))
                                        end
                                        extracted_files = extracted_files + 1
                                    end
                                end
                            end
                        end
                    end
                end)
                pcall(reader.close, reader)
                if not run_ok then
                    error(run_err)
                end
            end)
            if arc_ok and extracted_files > 0 then
                extract_ok = true
            else
                extract_err = arc_err
                removePath(staging_dir)
                extracted_files = 0
            end
        end

        -- Metode 2: Fallback til system unzip (med Zip Slip-validering)
        if not extract_ok then
            removePath(staging_dir)
            local zip_safe = true
            local list_h = io.popen("unzip -Z1 " .. shellEscapeArg(zip_path) .. " 2>/dev/null")
            if list_h then
                for entry_line in list_h:lines() do
                    if entry_line:sub(1, 1) == "/" or entry_line:find("\\\\", 1, true) or ("/" .. entry_line .. "/"):find("/../", 1, true) then
                        zip_safe = false
                        extract_err = "usikker ZIP-sti (traversal)"
                        break
                    end
                end
                list_h:close()
            end
            local tmp_extract = tmp_dir .. "/ordpresse_extract_" .. safe_koplugin
            removePath(tmp_extract)
            if zip_safe and ensureDir(tmp_extract) then
                local unzip_ret = os.execute("unzip -o -q " .. shellEscapeArg(zip_path) .. " -d " .. shellEscapeArg(tmp_extract))
                if unzip_ret == 0 or unzip_ret == true then
                    local entries = {}
                    if ok_lfs and lfs and lfs.dir then
                        local ok_d, iter, dir_obj = pcall(lfs.dir, tmp_extract)
                        if ok_d then
                            for name in iter, dir_obj do
                                if name ~= "." and name ~= ".." then
                                    table.insert(entries, name)
                                end
                            end
                        end
                    else
                        local handle = io.popen("ls -1A " .. shellEscapeArg(tmp_extract))
                        if handle then
                            for line in handle:lines() do
                                if line ~= "" then
                                    table.insert(entries, line)
                                end
                            end
                            handle:close()
                        end
                    end

                    local src_dir = nil
                    if #entries == 1 then
                        local candidate = tmp_extract .. "/" .. entries[1]
                        if not ok_lfs or not lfs or lfs.attributes(candidate, "mode") == "directory" then
                            src_dir = candidate
                        end
                    elseif #entries > 1 then
                        src_dir = tmp_extract
                    end

                    if src_dir then
                        local mv_ok = os.rename(src_dir, staging_dir)
                        if not mv_ok then
                            local mv_ret = os.execute("mv " .. shellEscapeArg(src_dir) .. " " .. shellEscapeArg(staging_dir))
                            mv_ok = (mv_ret == 0 or mv_ret == true)
                        end
                        if mv_ok then
                            extract_ok = true
                        end
                    end
                end
            end
            removePath(tmp_extract)
        end

        pcall(os.remove, zip_path)

        -- Validering afhængigt af target_type
        if extract_ok and ok_lfs and lfs and lfs.attributes then
            if target_type == "plugin" then
                local has_main = lfs.attributes(staging_dir .. "/main.lua", "mode") == "file"
                local has_meta = lfs.attributes(staging_dir .. "/_meta.lua", "mode") == "file"
                if not has_main and not has_meta then
                    extract_ok = false
                    extract_err = "manglende main.lua/_meta.lua i plugin-arkiv"
                end
            elseif target_type == "font" then
                local has_font = false
                if lfs.dir then
                    local ok_d, iter, dir_obj = pcall(lfs.dir, staging_dir)
                    if ok_d then
                        for fname in iter, dir_obj do
                            local lower = fname:lower()
                            if lower:match("%.ttf$") or lower:match("%.otf$") or lower:match("%.woff$") or lower:match("%.woff2$") then
                                has_font = true
                                break
                            end
                        end
                    end
                else
                    has_font = true
                end
                if not has_font then
                    extract_ok = false
                    extract_err = "ingen skrifttypefiler (.ttf/.otf) fundet i arkivet"
                end
            elseif target_type == "hyph" then
                local has_pattern = false
                if lfs.dir then
                    local ok_d, iter, dir_obj = pcall(lfs.dir, staging_dir)
                    if ok_d then
                        for fname in iter, dir_obj do
                            local lower = fname:lower()
                            if lower:match("%.pat$") or lower:match("%.pattern$") or lower:match("%.tex$") then
                                has_pattern = true
                                break
                            end
                        end
                    end
                else
                    has_pattern = true
                end
                if not has_pattern then
                    extract_ok = false
                    extract_err = "ingen orddelingsmønstre (.pattern/.pat) fundet i arkivet"
                end
            end
        end

        if not extract_ok then
            removePath(staging_dir)
            local detail = extract_err and (" (" .. tostring(extract_err) .. ")") or ""
            if on_finish_callback then on_finish_callback(false) end
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke udpakke pakken") .. detail .. _(". Prøv evt. at genstarte KOReader og forsøg igen."),
            })
            return
        end

        -- Sikker backup af eksisterende version før overskrivning
        if ok_lfs and lfs and lfs.attributes and lfs.attributes(target_dir, "mode") ~= nil then
            removePath(backup_dir)
            local backup_ok = os.rename(target_dir, backup_dir)
            if not backup_ok then
                local mv_ret = os.execute("mv " .. shellEscapeArg(target_dir) .. " " .. shellEscapeArg(backup_dir))
                backup_ok = (mv_ret == 0 or mv_ret == true)
            end
            if not backup_ok then
                removePath(staging_dir)
                if on_finish_callback then on_finish_callback(false) end
                UIManager:show(InfoMessage:new{ text = _("Kunne ikke oprette sikkerhedskopi af den eksisterende pakke.") })
                return
            end
        end

        -- Flyt staging_dir til target_dir
        local final_ok, rename_err = os.rename(staging_dir, target_dir)
        if not final_ok then
            local mv_ret = os.execute("mv " .. shellEscapeArg(staging_dir) .. " " .. shellEscapeArg(target_dir))
            final_ok = (mv_ret == 0 or mv_ret == true)
        end

        if not final_ok then
            -- Gendan backup øjeblikkeligt ved flyttefejl!
            if ok_lfs and lfs and lfs.attributes and lfs.attributes(backup_dir, "mode") ~= nil then
                os.rename(backup_dir, target_dir)
            end
            removePath(staging_dir)
            if on_finish_callback then on_finish_callback(false) end
            UIManager:show(InfoMessage:new{
                text = _("Kunne ikke færdiggøre installationen: ") .. tostring(rename_err or "flytning fejlede"),
            })
            return
        end

        -- Fjern evt. gammel .disabled kopi efter vellykket installation
        removePath(target_dir .. ".disabled")

        -- Skriv .version fil til versionsinspektion
        writeFileSafe(target_dir .. "/.version", tostring(plugin.version or "1.0"))

        if on_finish_callback then
            on_finish_callback(true)
            return
        end

        self._pending_restart_count = (self._pending_restart_count or 0) + 1

        -- Enkeltstående installation: vis genstart-dialog med mulighed for at fortsætte i butik
        local restart_msg = (target_type == "plugin")
            and (_("KOReader skal genstartes for at aktivere pluginet."))
            or (_("Genstart KOReader for at opdatere skrifttyper og læseressourcer."))

        UIManager:show(ConfirmBox:new{
            text = _("[✓] ") .. tostring(plugin.name or plugin.id) .. _(" er installeret/opdateret!") .. "\\n\\n"
                .. restart_msg .. "\\n"
                .. _("Vil du genstarte KOReader nu?"),
            ok_text = _("Genstart nu"),
            cancel_text = _("Fortsæt i Butik"),
            ok_callback = function()
                self:triggerRestart()
            end,
            cancel_callback = function()
                if self._store_catalog then
                    UIManager:nextTick(function()
                        self:showPluginCatalog(self._store_catalog)
                    end)
                end
            end,
        })
    end)
end

function Ordpresse:confirmRollback(plugin)
    local paths = findPackageDest(plugin)
    if not ok_lfs or not lfs or not lfs.attributes or lfs.attributes(paths.backup_dir, "mode") == nil then
        UIManager:show(InfoMessage:new{ text = _("Ingen sikkerhedskopi fundet for denne pakke.") })
        return
    end

    UIManager:show(ConfirmBox:new{
        text = _("Vil du rulle tilbage til den forrige version af ") .. plugin.name .. _("?") .. "\\n\\n"
            .. _("Dette erstatter den nuværende installation med den tidligere sikkerhedskopi."),
        ok_text = _("Gendan forrige"),
        cancel_text = _("Annuller"),
        ok_callback = function()
            local tmp_broken = paths.base_dir .. "/." .. paths.safe_name .. ".broken"
            removePath(tmp_broken)
            os.rename(paths.dest_dir, tmp_broken)
            local rb_ok = os.rename(paths.backup_dir, paths.dest_dir)
            if not rb_ok then
                local mv_ret = os.execute("mv " .. shellEscapeArg(paths.backup_dir) .. " " .. shellEscapeArg(paths.dest_dir))
                rb_ok = (mv_ret == 0 or mv_ret == true)
            end
            removePath(tmp_broken)

            if rb_ok then
                UIManager:show(ConfirmBox:new{
                    text = _("[✓] Forrige version af ") .. plugin.name .. _(" er gendannet!") .. "\\n\\n"
                        .. _("KOReader skal genstartes for at aktivere ændringen.") .. "\\n"
                        .. _("Vil du genstarte KOReader nu?"),
                    ok_text = _("Genstart nu"),
                    cancel_text = _("Senere"),
                    ok_callback = function()
                        self:triggerRestart()
                    end,
                })
            else
                UIManager:show(InfoMessage:new{ text = _("Fejl under gendannelse af forrige version.") })
            end
        end,
    })
end

function Ordpresse:updateAllPlugins(outdated_list)
    if not outdated_list or #outdated_list == 0 then return end

    local total = #outdated_list
    local current_idx = 1
    local updated_names = {}
    local failed_names = {}

    local function installNext()
        if current_idx > total then
            local summary_lines = {}
            if #updated_names > 0 then
                table.insert(summary_lines, _("[✓] Følgende pakker blev opdateret:"))
                for _, name in ipairs(updated_names) do
                    table.insert(summary_lines, "  • " .. name)
                end
            end
            if #failed_names > 0 then
                table.insert(summary_lines, "")
                table.insert(summary_lines, _("[!] Følgende opdateringer fejlede:"))
                for _, name in ipairs(failed_names) do
                    table.insert(summary_lines, "  • " .. name)
                end
            end
            table.insert(summary_lines, "")
            table.insert(summary_lines, _("KOReader skal genstartes for at aktivere ændringerne."))
            table.insert(summary_lines, _("Vil du genstarte KOReader nu?"))

            UIManager:show(ConfirmBox:new{
                text = table.concat(summary_lines, "\\n"),
                ok_text = _("Genstart nu"),
                cancel_text = _("Senere"),
                ok_callback = function()
                    self:triggerRestart()
                end,
            })
            return
        end

        local p = outdated_list[current_idx]
        current_idx = current_idx + 1

        self:installPlugin(p, function(success)
            if success then
                table.insert(updated_names, p.name)
            else
                table.insert(failed_names, p.name)
            end
            UIManager:scheduleIn(0.1, installNext)
        end)
    end

    UIManager:show(ConfirmBox:new{
        text = _("Der er ") .. tostring(total) .. _(" opdateringer tilgængelige.") .. "\\n\\n"
            .. _("Vil du hente og installere alle opdateringer nu?"),
        ok_text = _("Opdater alle (" .. tostring(total) .. ")"),
        cancel_text = _("Annuller"),
        ok_callback = function()
            UIManager:nextTick(installNext)
        end,
    })
end

return Ordpresse
"""

MAIN_LUA = MAIN_LUA_TEMPLATE.replace("__EMBEDDED_BRIDGE_LUA__", BRIDGE_LUA)


def _escape_lua_string(val: str) -> str:
    """Escape backslashes, double quotes, and control characters for Lua string literals."""
    return (
        val.replace("\x00", "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )


def slugify_device_name(name: str) -> str:
    """Generate a clean URL/filename slug for the device name."""
    clean = re.sub(r"[^a-zA-Z0-9_\-]+", "-", name.strip().lower())
    clean = re.sub(r"-+", "-", clean).strip("-")
    return clean or "device"


def build_koplugin_zip(device_name: str, raw_api_key: str, endpoint_url: str) -> bytes:
    """Generate in-memory ordpresse.koplugin.zip for KOReader."""
    public_base = get_public_url() or "https://ordpresse.example.com"
    clean_endpoint = endpoint_url.strip() or f"{public_base}/api/v1/koreader/lookup"
    config_lua = f"""return {{
    endpoint_url = "{_escape_lua_string(clean_endpoint)}",
    api_key = "{_escape_lua_string(raw_api_key)}",
    device_name = "{_escape_lua_string(device_name)}",
    timeout_seconds = 10,
}}
"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ordpresse.koplugin/_meta.lua", META_LUA)
        zf.writestr("ordpresse.koplugin/config.lua", config_lua)
        zf.writestr("ordpresse.koplugin/bridge.lua", BRIDGE_LUA)
        zf.writestr("ordpresse.koplugin/main.lua", MAIN_LUA)
        try:
            from pathlib import Path
            import certifi

            ca_path = Path(certifi.where())
            if ca_path.is_file() and ca_path.stat().st_size > 10_000:
                ca_bytes = ca_path.read_bytes()
                if b"BEGIN CERTIFICATE" in ca_bytes:
                    zf.writestr("ordpresse.koplugin/ca-bundle.crt", ca_bytes)
        except Exception:
            pass

    return buf.getvalue()
