--[[
    Ordpresse Bogdoktor (v2.0)
    EPUB-restaurering & Bogvaskeri til KOReader
    Fuld E-Ink sanering, OCR-heling, typografi-opgradering og offline lexcache.
--]]

local DataStorage = require("datastorage")
local DocSettings = require("docsettings")
local InfoMessage = require("ui/widget/infomessage")
local MultiConfirmBox = require("ui/widget/multiconfirmbox")
local NetworkMgr = require("ui/network/manager")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local ffiUtil = require("ffi/util")
local http = require("socket.http")
local lfs = require("libs/libkoreader-lfs")
local ltn12 = require("ltn12")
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

local Bogdoktor = WidgetContainer:extend{
    name = "bogdoktor",
    is_doc_only = true,
}

function Bogdoktor:init()
    self.ui.menu:registerToMainMenu(self)
    self:onDispatcherRegisterActions()
end

function Bogdoktor:onDispatcherRegisterActions()
    if self._dispatcher_registered then return end
    local ok_disp, Dispatcher = pcall(require, "dispatcher")
    if not ok_disp or not Dispatcher or not Dispatcher.registerAction then return end
    self._dispatcher_registered = true
    pcall(Dispatcher.registerAction, Dispatcher, "bogdoktor_quick_clean", {
        category = "none",
        event = "BogdoktorQuickClean",
        title = _("Bogdoktor: Hurtig Vask"),
        reader = true,
    })
end

function Bogdoktor:onBogdoktorQuickClean()
    self:confirmAndRun(false)
    return true
end

function Bogdoktor:getQuoteStyle()
    if G_reader_settings and G_reader_settings.readSetting then
        local st = G_reader_settings:readSetting("ordpresse_laundry_quote_style")
        if st == "baseline" or st == "guillemets" then
            return st
        end
    end
    return "guillemets"
end

function Bogdoktor:toggleQuoteStyle()
    local next_style = (self:getQuoteStyle() == "baseline") and "guillemets" or "baseline"
    if G_reader_settings and G_reader_settings.saveSetting then
        G_reader_settings:saveSetting("ordpresse_laundry_quote_style", next_style)
    end
    return next_style
end

function Bogdoktor:loadOrdpresseConfig()
    -- 1. Tjek om ordpresse_bridge er indlæst
    local ok_bridge, bridge = pcall(require, "ordpresse_bridge")
    if ok_bridge and type(bridge) == "table" and bridge.getConfig then
        local bcfg = bridge:getConfig()
        if bcfg and bcfg.api_key and (bcfg.endpoint_url or bcfg.server_url) then
            local s_url = bcfg.server_url or bcfg.endpoint_url:gsub("/api/v1/koreader/.*$", "")
            return { server_url = s_url, api_key = bcfg.api_key }
        end
    end

    -- 2. Tjek ordpresse.koplugin config.lua
    local cfg_paths = {
        DataStorage:getDataDir() .. "/plugins/ordpresse.koplugin/config.lua",
        "plugins/ordpresse.koplugin/config.lua",
    }
    for _, cfg_path in ipairs(cfg_paths) do
        local ok, cfg = pcall(dofile, cfg_path)
        if ok and type(cfg) == "table" and cfg.api_key and (cfg.server_url or cfg.endpoint_url) then
            local s_url = cfg.server_url or cfg.endpoint_url:gsub("/api/v1/koreader/.*$", "")
            return { server_url = s_url, api_key = cfg.api_key }
        end
    end
    return nil
end

function Bogdoktor:getBackupPath(doc_path)
    local sdr_dir = DocSettings:getSidecarDir(doc_path)
    util.makePath(sdr_dir)
    return sdr_dir .. "/original_pre_bogdoktor.epub"
end

function Bogdoktor:hasBackup(doc_path)
    local bkp = self:getBackupPath(doc_path)
    return lfs.attributes(bkp, "mode") == "file"
end

function Bogdoktor:addToMainMenu(menu_items)
    menu_items.ordpresse_bogdoktor = {
        text = _("[Vask] Ordpresse Bogdoktor"),
        sorting_hint = "tools",
        sub_item_table = {
            {
                text = _("[*] Dybdevask (Fuld OCR, TOC & EPUB 3)"),
                callback = function()
                    self:confirmAndRun(true)
                end,
            },
            {
                text = _("[>] Hurtig Vask (Kun Sprog, Typografi & CSS)"),
                callback = function()
                    self:confirmAndRun(false)
                end,
            },
            {
                text = _("[<<] Gendan original før Bogdoktor"),
                enabled_func = function()
                    return self.ui.document and self:hasBackup(self.ui.document.file)
                end,
                callback = function()
                    self:restoreOriginalBackup()
                end,
            },
            {
                text_func = function()
                    local lbl = (self:getQuoteStyle() == "baseline") and _("„Baseline“") or _("»Guillemets«")
                    return _("Anførselstegn: ") .. lbl
                end,
                callback = function()
                    self:toggleQuoteStyle()
                end,
            },
        },
    }
end

function Bogdoktor:confirmAndRun(full_deep_clean)
    local cfg = self:loadOrdpresseConfig()
    if not cfg then
        UIManager:show(InfoMessage:new{
            text = _("Kunne ikke finde Ordpresse-konfiguration. Tjek at ordpresse.koplugin er installeret."),
        })
        return
    end

    local doc_path = self.ui.document.file
    if not doc_path:lower():match("%.epub$") then
        UIManager:show(InfoMessage:new{
            text = _("Bogdoktor understøtter kun EPUB-filer."),
        })
        return
    end

    NetworkMgr:runWhenConnected(function()
        self:runRemoteLaundry(cfg, doc_path, full_deep_clean)
    end)
end

function Bogdoktor:verifyValidZipFile(filepath)
    local f = io.open(filepath, "rb")
    if not f then return false end
    local magic = f:read(4)
    local size = f:seek("end")
    f:close()
    return magic == "PK\003\004" and size and size > 512
end

function Bogdoktor:executeRequest(url, headers, source_fn, tmp_out_path)
    local is_https = type(url) == "string" and url:sub(1, 8) == "https://"
    local req_fn = http.request
    if is_https then
        if not ok_https or not https then
            return nil, nil
        end
        https.TIMEOUT = 60
        req_fn = https.request
    else
        http.TIMEOUT = 60
    end

    local out_file = io.open(tmp_out_path, "wb")
    if not out_file then return nil, nil end

    local ok_req, _res, code, resp_headers = pcall(function()
        local req_tbl = {
            url = url,
            method = "POST",
            headers = headers,
            source = source_fn,
            sink = ltn12.sink.file(out_file), -- ltn12.sink.file lukker automatisk filen ved EOF
        }
        if is_https then
            applyTlsOptions(req_tbl)
        end
        return req_fn(req_tbl)
    end)
    -- Sikr at fil-handle er lukket, hvis forbindelsen blev afbrudt midtvejs
    pcall(function() out_file:close() end)
    if not ok_req or not _res then
        return nil, nil
    end
    return code, resp_headers
end

function Bogdoktor:runRemoteLaundry(cfg, doc_path, full_deep_clean)
    local wait_msg = InfoMessage:new{
        text = _("[↻] Bogdoktor restaurerer bogen på serveren...\nVent venligst (5-15 sek.)"),
    }
    UIManager:show(wait_msg)

    UIManager:scheduleIn(0.05, function()
        local url = cfg.server_url:gsub("/+$", "") .. "/api/v1/koreader/laundry"
        local tmp_out_path = doc_path .. ".laundry.tmp"
        local filename = ffiUtil.basename(doc_path)
        local partial_md5 = util.partialMD5(doc_path)

        -- Trin A: Forsøg 0-byte Fast-Path hvis bogen allerede ligger på serveren
        local base_headers = {
            ["X-API-Key"] = cfg.api_key,
            ["X-Book-Filename"] = filename,
            ["X-Book-MD5"] = partial_md5 or "",
            ["X-Laundry-Heal-OCR"] = full_deep_clean and "true" or "false",
            ["X-Laundry-Quote-Style"] = self:getQuoteStyle(),
            ["Content-Length"] = "0",
        }

        local code, resp_headers = self:executeRequest(url, base_headers, nil, tmp_out_path)

        -- Trin B: Hvis bogen ikke lå på serveren (HTTP 404), streames den i 4 KB chunks (0 MB RAM!)
        if code == 404 then
            local file_size = lfs.attributes(doc_path, "size")
            local src_file = io.open(doc_path, "rb")
            if src_file and file_size then
                base_headers["Content-Type"] = "application/epub+zip"
                base_headers["Content-Length"] = tostring(file_size)
                code, resp_headers = self:executeRequest(
                    url,
                    base_headers,
                    ltn12.source.file(src_file),
                    tmp_out_path
                )
            end
        end

        UIManager:close(wait_msg)

        if code == 200 and resp_headers and self:verifyValidZipFile(tmp_out_path) then
            -- 1. Gem nuværende læseprocent før vi udskifter filen
            local current_percent = self.ui.rolling and self.ui.rolling:getLastPercent() or nil

            -- 2. Tag sikkerhedskopi i bogens egen .sdr-mappe (samme partition!) hvis der ikke allerede findes én
            local backup_path = self:getBackupPath(doc_path)
            local backup_existed = self:hasBackup(doc_path)
            local moved_orig = false
            if not backup_existed then
                local ok_bkp, err_bkp = os.rename(doc_path, backup_path)
                if not ok_bkp then
                    os.remove(tmp_out_path)
                    UIManager:show(InfoMessage:new{
                        text = _("Kunne ikke oprette sikkerhedskopi før udskiftning: ") .. tostring(err_bkp or "fejl"),
                    })
                    return
                end
                moved_orig = true
            else
                local ok_rm, err_rm = os.remove(doc_path)
                if not ok_rm then
                    os.remove(tmp_out_path)
                    UIManager:show(InfoMessage:new{
                        text = _("Kunne ikke udskifte eksisterende fil: ") .. tostring(err_rm or "fejl"),
                    })
                    return
                end
            end

            -- 3. Atomisk skift af den nyvaskede EPUB på plads
            local ok_swap, err_swap = os.rename(tmp_out_path, doc_path)
            if not ok_swap then
                if moved_orig or self:hasBackup(doc_path) then
                    pcall(os.rename, backup_path, doc_path)
                end
                pcall(os.remove, tmp_out_path)
                UIManager:show(InfoMessage:new{
                    text = _("Kunne ikke gemme vasket bog (original gendannet): ") .. tostring(err_swap or "fejl"),
                })
                return
            end

            -- 4. Opdater KOReaders partial_md5_checksum så DocSettings ikke afviser bogen
            local new_partial_md5 = util.partialMD5(doc_path)
            if self.ui.doc_settings and new_partial_md5 then
                self.ui.doc_settings:saveSetting("partial_md5_checksum", new_partial_md5)
                self.ui.doc_settings:flush()
            end

            -- 5. Genindlæs dokumentet og hop til den gemte læseprocent
            self.ui:reloadDocument()
            if current_percent and self.ui.rolling then
                self.ui.rolling:onGotoPercent(current_percent * 100)
            end

            local lang = resp_headers["x-ordpresse-lang"] or "da"
            local before_kb = resp_headers["x-ordpresse-size-before-kb"] or "?"
            local after_kb = resp_headers["x-ordpresse-size-after-kb"] or "?"
            local healed = resp_headers["x-ordpresse-paragraphs-healed"] or "0"
            local prewarmed = resp_headers["x-ordpresse-prewarmed-words"] or "0"
            local ms = resp_headers["x-ordpresse-time-ms"] or "0"

            UIManager:show(InfoMessage:new{
                text = string.format(
                    _("[✓] Bogdoktor Færdig (%s ms)\n\n"
                    .. "• Sprog & orddeling: %s\n"
                    .. "• Størrelse: %s KB -> %s KB\n"
                    .. "• Knækkede OCR-afsnit helet: %s\n"
                    .. "• Offline gloser indlejret: %s ord\n\n"
                    .. "(Du kan altid fortryde under [Vask] Ordpresse Bogdoktor -> Gendan original)"),
                    ms, lang:upper(), before_kb, after_kb, healed, prewarmed
                ),
            })
        else
            os.remove(tmp_out_path)
            UIManager:show(InfoMessage:new{
                text = _("Fejl under bogvask (HTTP " .. tostring(code) .. "). Originalfilen er urørt."),
            })
        end
    end)
end

function Bogdoktor:restoreOriginalBackup()
    local doc_path = self.ui.document.file
    local backup_path = self:getBackupPath(doc_path)
    if not self:hasBackup(doc_path) then return end

    local current_percent = self.ui.rolling and self.ui.rolling:getLastPercent() or nil
    local rollback_tmp = doc_path .. ".rollback.tmp"
    pcall(os.remove, rollback_tmp)
    local staged_current = os.rename(doc_path, rollback_tmp)
    if not staged_current then
        UIManager:show(InfoMessage:new{ text = _("Kunne ikke flytte aktuel bogfil før gendannelse.") })
        return
    end
    local restored = os.rename(backup_path, doc_path)
    if not restored then
        pcall(os.rename, rollback_tmp, doc_path)
        UIManager:show(InfoMessage:new{ text = _("Kunne ikke gendanne sikkerhedskopi.") })
        return
    end
    pcall(os.remove, rollback_tmp)

    local orig_md5 = util.partialMD5(doc_path)
    if self.ui.doc_settings and orig_md5 then
        self.ui.doc_settings:saveSetting("partial_md5_checksum", orig_md5)
        self.ui.doc_settings:flush()
    end

    self.ui:reloadDocument()
    if current_percent and self.ui.rolling then
        self.ui.rolling:onGotoPercent(current_percent * 100)
    end

    UIManager:show(InfoMessage:new{
        text = _("[<<] Original EPUB-fil er gendannet."),
    })
end

return Bogdoktor

