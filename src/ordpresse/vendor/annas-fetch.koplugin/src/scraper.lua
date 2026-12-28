local json = require("json")
local logger = require("logger")
local util = require("util")

local Scraper = {}

local ok_ds, DataStorage = pcall(require, "datastorage")
local CACHE_DIR = (ok_ds and DataStorage and DataStorage.getDataDir) and (DataStorage:getDataDir() .. "/cache") or nil
local COOKIE_JAR = CACHE_DIR and (CACHE_DIR .. "/annas_cookies.txt") or "plugins/annas-fetch.koplugin/annas_cookies.txt"
local CACHE_FILE = "plugins/annas-fetch.koplugin/mirrors_cache.json"
local CACHE_TTL = 3600

local function is_safe_http_url(u)
    return type(u) == "string" and u:match("^https?://[^%c%s]+$") ~= nil
end

local function redact_api_key(s)
    return tostring(s or ""):gsub("([?&]api_key=)[^&]+", "%1***")
end

local USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

local DEFAULT_MIRRORS = {
    libgen = {
        "https://libgen.li",
        "https://libgen.la",
        "https://libgen.bz",
        "https://libgen.vg",
        "https://libgen.gl",
        "https://libgen.gs",
        "https://libgen.is",
        "https://libgen.rs",
    },
    welib = {
        "https://welib.org",
        "https://welib.st",
        "https://welib.gl",
    },
    annas = {
        "https://annas-archive.pk",
        "https://annas-archive.gl",
        "https://annas-archive.gd",
    },
}

local function shell_quote(str)
    return "'" .. tostring(str or ""):gsub("'", "'\\''") .. "'"
end

local function is_readable_ca_file(path)
    if type(path) ~= "string" or path == "" then return false end
    local f = io.open(path, "rb")
    if not f then return false end
    local chunk = f:read(64)
    f:close()
    return chunk ~= nil and #chunk > 0
end

local function curl_ca_flag()
    local bridge = package.loaded["ordpresse.bridge"] or package.loaded["ordpresse_bridge"]
    if type(bridge) == "table" and bridge.findCaFile then
        local cafile = bridge:findCaFile(bridge.getConfig and bridge:getConfig() or nil)
        if type(cafile) == "string" and cafile ~= "" then
            return string.format("--cacert %s", shell_quote(cafile))
        end
    end
    local candidates = {}
    if ok_ds and DataStorage and DataStorage.getDataDir then
        local ok_dd, data_dir = pcall(DataStorage.getDataDir, DataStorage)
        if ok_dd and type(data_dir) == "string" and data_dir ~= "" then
            data_dir = data_dir:gsub("/+$", "")
            table.insert(candidates, data_dir .. "/plugins/ordpresse.koplugin/ca-bundle.crt")
            table.insert(candidates, data_dir .. "/data/ca-bundle.crt")
        end
    end
    table.insert(candidates, "plugins/ordpresse.koplugin/ca-bundle.crt")
    table.insert(candidates, "data/ca-bundle.crt")
    if os and os.getenv then
        local env_file = os.getenv("SSL_CERT_FILE")
        if env_file and env_file ~= "" then table.insert(candidates, env_file) end
        local env_curl = os.getenv("CURL_CA_BUNDLE")
        if env_curl and env_curl ~= "" then table.insert(candidates, env_curl) end
    end
    for _, p in ipairs(candidates) do
        if is_readable_ca_file(p) then
            return string.format("--cacert %s", shell_quote(p))
        end
    end
    return ""
end

local function url_encode(str)
    if not str then return "" end
    str = string.gsub(str, "\n", "\r\n")
    str = string.gsub(str, "([^%w %-%_%.%~])", function(c)
        return string.format("%%%02X", string.byte(c))
    end)
    return string.gsub(str, " ", "+")
end

function Scraper.sanitize_name(name)
    local sanitized = tostring(name or "unknown"):gsub("[^%w._-]", "_"):gsub("%s+", "_"):gsub("_+", "_")
    return sanitized:gsub("^_+", ""):gsub("_+$", "")
end

function Scraper.getBridge()
    local bridge = package.loaded["ordpresse.bridge"]
    if not bridge then
        local ok, b = pcall(dofile, "plugins/ordpresse.koplugin/bridge.lua")
        if ok and type(b) == "table" then
            bridge = b
        end
    end
    return bridge
end

function Scraper.getOrdpresseConfig()
    local bridge = Scraper.getBridge()
    if bridge and bridge.getConfig then
        local bcfg = bridge:getConfig()
        if bcfg and bcfg.endpoint_url and bcfg.endpoint_url ~= "" then
            return bcfg
        end
    end
    local ok, cfg = pcall(dofile, "plugins/ordpresse.koplugin/config.lua")
    if ok and type(cfg) == "table" and cfg.endpoint_url and cfg.endpoint_url ~= "" then
        return cfg
    end
    return nil
end

function Scraper.getOrdpresseEndpoint()
    local cfg = Scraper.getOrdpresseConfig()
    return cfg and cfg.endpoint_url or nil
end

function Scraper.execCurl(url, max_time)
    if not is_safe_http_url(url) then
        return nil
    end
    local timeout = tonumber(max_time) or 20
    local cmd = string.format(
        "curl -L -sS --max-time %d %s -A %s -c %s -b %s -- %s 2>&1",
        timeout,
        curl_ca_flag(),
        shell_quote(USER_AGENT),
        shell_quote(COOKIE_JAR),
        shell_quote(COOKIE_JAR),
        shell_quote(url)
    )
    local handle = io.popen(cmd, "r")
    if not handle then
        return nil
    end
    local output = handle:read("*a")
    handle:close()
    if not output or #output == 0 then
        return nil
    end
    return output
end

local function readLocalMirrorCache()
    local f = io.open(CACHE_FILE, "r")
    if not f then return nil end
    local content = f:read("*a")
    f:close()
    local ok, data = pcall(json.decode, content)
    if ok and type(data) == "table" and data.flat_mirrors then
        return data
    end
    return nil
end

local function writeLocalMirrorCache(data)
    local f = io.open(CACHE_FILE, "w")
    if not f then return end
    local ok, encoded = pcall(json.encode, data)
    if ok then
        f:write(encoded)
    end
    f:close()
end

function Scraper.getActiveMirrors()
    local cached = readLocalMirrorCache()
    local now = os.time()
    if cached and cached.local_saved_at and (now - cached.local_saved_at) < CACHE_TTL then
        return cached.flat_mirrors
    end

    local cfg = Scraper.getOrdpresseConfig()
    if cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url) then
        local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
        local api_url = cfg.endpoint_url .. sep .. "action=annas_mirrors"
        local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""
        local cmd = string.format(
            "curl -L -sS --max-time 3 %s %s -A %s -c %s -b %s -- %s 2>&1",
            curl_ca_flag(),
            extra_header,
            shell_quote(USER_AGENT),
            shell_quote(COOKIE_JAR),
            shell_quote(COOKIE_JAR),
            shell_quote(api_url)
        )
        local handle = io.popen(cmd, "r")
        local raw = nil
        if handle then
            raw = handle:read("*a")
            handle:close()
        end
        if raw then
            local ok, payload = pcall(json.decode, raw)
            if ok and type(payload) == "table" and payload.flat_mirrors then
                payload.local_saved_at = now
                writeLocalMirrorCache(payload)
                logger.info("AnnasFetch: Updated active mirrors from Ordpresse server")
                return payload.flat_mirrors
            end
        end
    end

    if cached and cached.flat_mirrors then
        logger.info("AnnasFetch: Ordpresse unreachable, using offline mirror cache")
        return cached.flat_mirrors
    end

    logger.warn("AnnasFetch: Using hardcoded fallback mirrors")
    return DEFAULT_MIRRORS
end

function Scraper.parseLibgenHtml(html, base_url)
    local results = {}
    if not html or string.find(html:lower(), "this domain may be for sale", 1, true) then
        return results
    end

    for row in string.gmatch(html, "<tr[^>]*>(.-)</tr>") do
        local md5 = string.match(row, "md5=([0-9a-fA-F]+)")
        if md5 and #md5 == 32 then
            local cells = {}
            for cell in string.gmatch(row, "<td[^>]*>(.-)</td>") do
                table.insert(cells, cell)
            end

            local title = "Unknown Title"
            if cells[1] then
                local clean_c1 = cells[1]:gsub('%s+title=%b""', ""):gsub("%s+title=%b''", "")
                title = string.match(clean_c1, '<a[^>]-href=["\'][^"\']*edition%.php[^"\']*["\'][^>]*>(.-)</a>')
                    or string.match(clean_c1, 'href=["\'][^"\']*edition%.php[^"\']*["\'][^>]*>(.-)</a>')
                    or string.match(cells[1], 'href=["\'][^"\']*edition%.php[^"\']*["\'][^>]*>(.-)</a>')
                    or clean_c1
                title = title:gsub("<[^>]+>", ""):gsub('^[^<>]*href=["\'][^"\']*["\']>', ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
                if not title or title == "" then
                    title = "Unknown Title"
                end
            end

            local series = nil
            local isbn = nil
            if cells[1] then
                local raw_series = string.match(cells[1], "<a[^>]-href=[\"'][^\"']*series%.php[^\"']*[\"'][^>]*>(.-)</a>")
                if raw_series then
                    local s_clean = raw_series:gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
                    if s_clean ~= "" then
                        series = s_clean
                    end
                end
                local plain_c1 = cells[1]:gsub("<[^>]+>", " ")
                for cand in string.gmatch(plain_c1, "[0-9][0-9%- ]+[0-9Xx]") do
                    local digits = cand:gsub("[^0-9]", "")
                    if #digits == 13 and (digits:sub(1, 3) == "978" or digits:sub(1, 3) == "979") then
                        isbn = digits
                        break
                    end
                end
            end

            local author = "Unknown Author"
            if cells[2] and cells[2] ~= "" then
                local a = cells[2]:gsub("<[^>]+>", "")
                a = a:gsub("%s*%([^)]*%)", function(paren)
                    local pl = paren:lower()
                    if pl:find("author", 1, true) or pl:find("auth.", 1, true)
                        or pl:match("^%s*%(%s*aut%s*%)") or pl:match("^%s*%(%s*ill%s*%)")
                        or pl:match("^%s*%(%s*ccp%s*%)") or pl:match("^%s*%(%s*edt%s*%)")
                        or pl:match("^%s*%(%s*trl%s*%)") or pl:match("^%s*%(%s*ed%.?%s*%)")
                        or pl:find("editor", 1, true) or pl:find("translator", 1, true) then
                        return ""
                    end
                    return paren
                end)
                a = a:gsub("%s*;%s*,%s*", "; "):gsub("%s*,%s*;%s*", "; "):gsub("%s*;%s*", "; ")
                a = a:gsub("%s+", " "):match("^%s*[;,%s]*(.-)[;,%s]*$") or ""
                if a ~= "" then author = a end
            end

            local publisher = nil
            if cells[3] and cells[3] ~= "" then
                local p_clean = cells[3]:gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
                if p_clean ~= "" then publisher = p_clean end
            end

            local year = nil
            if cells[4] and cells[4] ~= "" then
                local y_clean = cells[4]:gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
                if y_clean ~= "" then year = y_clean end
            end

            local lang = nil
            if cells[5] and cells[5] ~= "" then
                local l_clean = cells[5]:gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
                if l_clean ~= "" then
                    local parts = {}
                    local seen_l = {}
                    for tok in string.gmatch(l_clean, "[^;,]+") do
                        local t = tok:gsub("%s+", " "):match("^%s*(.-)%s*$")
                        local tl = t:lower()
                        if t ~= "" and tl ~= "undetermined" and tl ~= "unknown" and tl ~= "n/a" and not seen_l[tl] then
                            seen_l[tl] = true
                            table.insert(parts, t)
                        end
                    end
                    if #parts > 0 then
                        lang = table.concat(parts, ", ")
                    end
                end
            end

            local pages = nil
            if cells[6] and cells[6] ~= "" then
                local pg_clean = cells[6]:gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
                local pg_num = tonumber(pg_clean:match("(%d+)"))
                if pg_num and pg_num > 0 then
                    pages = pg_num
                end
            end

            local size = nil
            if cells[7] and cells[7] ~= "" then
                local s_clean = cells[7]:gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
                if s_clean ~= "" then size = s_clean end
            end

            local ext = "epub"
            if cells[8] and cells[8] ~= "" then
                local e_clean = cells[8]:gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$"):lower()
                if e_clean ~= "" then ext = e_clean end
            end

            local dl_path = string.match(row, 'href="([^"]*get%.php%?md5=[0-9a-fA-F]+[^"]*)"')
                or string.match(row, 'href="([^"]*ads%.php%?md5=[0-9a-fA-F]+[^"]*)"')

            local dl_url = dl_path and (base_url .. "/" .. dl_path:gsub("^/", ""))
                or (base_url .. "/ads.php?md5=" .. md5)

            if #title > 0 then
                table.insert(results, {
                    title = title,
                    author = author,
                    publisher = publisher,
                    year = year,
                    language = lang,
                    lang = lang,
                    pages = pages,
                    series = series,
                    isbn = isbn,
                    size = size,
                    format = ext,
                    extension = ext,
                    md5 = md5:lower(),
                    source = "libgen",
                    mirror = base_url,
                    download = "lgli",
                    download_page = dl_url,
                })
            end
        end
    end
    return results
end

function Scraper.parseAnnasHtml(html, base_url, source_name)
    local results = {}
    local seen = {}
    local src_name = source_name or "annas"
    if not html then return results end
    local lower = html:lower()
    if string.find(lower, "this domain may be for sale", 1, true)
        or string.find(lower, "ddos-guard/js-challenge", 1, true)
        or string.find(lower, "domain has been seized", 1, true)
        or string.find(lower, "just a moment", 1, true) then
        return results
    end

    -- Unwrap HTML comments that contain lazy-rendered /md5/ result cards
    local unwrapped = html:gsub("<!%-%-(.-)%-%->", function(inner)
        if string.find(inner, "/md5/", 1, true) then
            return inner
        end
        return ""
    end)

    local function extract_card(block, md5)
        md5 = md5:lower()
        if seen[md5] then return end
        local title = string.match(block, "<h3[^>]*>(.-)</h3>")
            or string.match(block, "<h2[^>]*>(.-)</h2>")
            or string.match(block, "<strong[^>]*>(.-)</strong>")
            or string.match(block, "<b[^>]*>(.-)</b>")
        if title then
            title = title:gsub("<[^>]+>", " "):gsub("%s+", " "):match("^%s*(.-)%s*$")
        end
        if not title or title == "" then return end

        local author = string.match(block, '<div[^>]*class="[^"]*italic[^"]*"[^>]*>(.-)</div>')
            or string.match(block, '<span[^>]*class="[^"]*italic[^"]*"[^>]*>(.-)</span>')
            or string.match(block, "<i[^>]*>(.-)</i>")
            or string.match(block, "<em[^>]*>(.-)</em>")
            or "Unknown Author"
        author = author:gsub("<[^>]+>", " "):gsub("%s+", " "):match("^%s*(.-)%s*$")
        if not author or author == "" then author = "Unknown Author" end

        local plain = block:gsub("<[^>]+>", " "):gsub("%s+", " ")
        local plain_lower = plain:lower()
        local meta_lower = plain_lower
        local title_lower = title:lower()
        local t_start, t_end = string.find(plain_lower, title_lower, 1, true)
        if t_start then
            meta_lower = plain_lower:sub(1, t_start - 1) .. " " .. plain_lower:sub(t_end + 1)
        end

        local function find_ext(txt)
            return string.match(txt, "%.(epub)")
                or string.match(txt, "%.(azw3)")
                or string.match(txt, "%.(mobi)")
                or string.match(txt, "%.(pdf)")
                or string.match(txt, "%.(cbz)")
                or string.match(txt, "%.(cbr)")
                or string.match(txt, "%.(fb2)")
                or string.match(txt, "%.(djvu)")
                or string.match(txt, "[%s,%[](epub)%f[%W]")
                or string.match(txt, "[%s,%[](azw3)%f[%W]")
                or string.match(txt, "[%s,%[](mobi)%f[%W]")
                or string.match(txt, "[%s,%[](pdf)%f[%W]")
                or string.match(txt, "[%s,%[](cbz)%f[%W]")
                or string.match(txt, "[%s,%[](cbr)%f[%W]")
                or string.match(txt, "[%s,%[](fb2)%f[%W]")
                or string.match(txt, "[%s,%[](djvu)%f[%W]")
        end

        local ext = find_ext(meta_lower) or find_ext(plain_lower) or "epub"
        local size = plain:match("(%d+%.?%d*%s*[KMG]B)")
            or plain:match("(%d+%.?%d*%s*[kmg]b)")
        if size then size = size:upper() end
        local year = nil
        for y in plain:gmatch("(%d%d%d%d)") do
            local yn = tonumber(y)
            if yn and yn >= 1450 and yn <= 2100 then
                year = y
                break
            end
        end
        local lang = plain:match("%[([a-zA-Z][a-zA-Z])%]")
        seen[md5] = true
        table.insert(results, {
            title = title,
            author = author,
            year = year,
            language = lang,
            lang = lang,
            size = size,
            format = ext:lower(),
            extension = ext:lower(),
            md5 = md5,
            source = src_name,
            mirror = base_url,
            download = src_name,
            download_page = base_url:gsub("/+$", "") .. "/md5/" .. md5,
        })
    end

    -- Format 1: classic Anna's Archive Tailwind separator blocks
    local split_pattern = "pt%-3 pb%-3 border%-b last:border%-b%-0 border%-gray%-100"
    for block in string.gmatch(unwrapped, split_pattern .. "(.-)<div class=\"pt%-3") do
        local md5 = string.match(block, "/md5/([0-9a-fA-F]+)")
        if md5 and #md5 == 32 then
            extract_card(block, md5)
        end
    end

    -- Format 2: generic <a href="/md5/..."> card scan (WeLib & newer layouts)
    if #results == 0 then
        local pos = 1
        while true do
            local s_idx, e_idx, md5 = string.find(unwrapped, 'href=["\'][^"\']*/md5/([0-9a-fA-F]+)["\']', pos)
            if not s_idx then break end
            if #md5 == 32 then
                local next_idx = string.find(unwrapped, 'href=["\'][^"\']*/md5/[0-9a-fA-F]+["\']', e_idx + 1)
                local chunk_end = next_idx and math.min(next_idx - 1, e_idx + 2500) or math.min(#unwrapped, e_idx + 2500)
                local chunk_start = math.max(1, s_idx - 400)
                local block = unwrapped:sub(chunk_start, chunk_end)
                extract_card(block, md5)
            end
            pos = e_idx + 1
        end
    end

    return results
end

local function _parse_year_num(y)
    if y == nil then return nil end
    local num = tonumber(tostring(y):match("(%d%d%d%d)"))
    if num and num > 0 then return num end
    return nil
end

local function _parse_size_bytes(sz)
    if type(sz) == "number" then return sz end
    if type(sz) ~= "string" or sz == "" or sz == "N/A" then return nil end
    local num = tonumber(sz:match("([%d%.]+)"))
    if not num then return nil end
    local low = sz:lower()
    if low:find("gb", 1, true) then
        return num * 1024 * 1024 * 1024
    elseif low:find("mb", 1, true) then
        return num * 1024 * 1024
    elseif low:find("kb", 1, true) then
        return num * 1024
    end
    return num
end

function Scraper.sortResults(results, order_val)
    if type(results) ~= "table" or #results <= 1 or not order_val or order_val == "" then
        return results
    end
    if order_val == "random" then
        for i = #results, 2, -1 do
            local j = math.random(i)
            results[i], results[j] = results[j], results[i]
        end
        return results
    end

    local indexed = {}
    for idx, item in ipairs(results) do
        indexed[idx] = { idx = idx, item = item }
    end

    if order_val == "newest" then
        table.sort(indexed, function(a, b)
            local ya = _parse_year_num(a.item.year) or -1
            local yb = _parse_year_num(b.item.year) or -1
            if ya ~= yb then return ya > yb end
            return a.idx < b.idx
        end)
    elseif order_val == "oldest" then
        table.sort(indexed, function(a, b)
            local ya = _parse_year_num(a.item.year) or 999999
            local yb = _parse_year_num(b.item.year) or 999999
            if ya ~= yb then return ya < yb end
            return a.idx < b.idx
        end)
    elseif order_val == "largest" then
        table.sort(indexed, function(a, b)
            local sa = _parse_size_bytes(a.item.size) or -1
            local sb = _parse_size_bytes(b.item.size) or -1
            if sa ~= sb then return sa > sb end
            return a.idx < b.idx
        end)
    elseif order_val == "smallest" then
        table.sort(indexed, function(a, b)
            local sa = _parse_size_bytes(a.item.size) or 999999999999
            local sb = _parse_size_bytes(b.item.size) or 999999999999
            if sa ~= sb then return sa < sb end
            return a.idx < b.idx
        end)
    else
        return results
    end

    for idx, entry in ipairs(indexed) do
        results[idx] = entry.item
    end
    return results
end

function Scraper.search(query, options)
    local page_num = tonumber((type(options) == "table" and options.page) or 1) or 1
    if page_num > 1 then
        -- Neither server search nor fallback HTML scrapers currently paginate beyond page 1
        return {}
    end
    local category = (type(options) == "table" and options.category)
        or (type(options) == "string" and options)
    if not category or category == "" then
        local ok, Config = pcall(require, "annas.config")
        if ok and Config and Config.getSearchCategory then
            category = Config.getSearchCategory()
        else
            category = "all_books"
        end
    end

    local languages = (type(options) == "table" and options.languages)
    if not languages or #languages == 0 then
        local ok, Config = pcall(require, "annas.config")
        if ok and Config and Config.getSearchLanguages then
            languages = Config.getSearchLanguages()
        end
    end

    local raw_extensions = (type(options) == "table" and options.extensions)
    if not raw_extensions or #raw_extensions == 0 then
        local ok, Config = pcall(require, "annas.config")
        if ok and Config and Config.getSearchExtensions then
            raw_extensions = Config.getSearchExtensions()
        end
    end
    local extensions = {}
    local seen_exts = {}
    if type(raw_extensions) == "table" then
        for _, ext in ipairs(raw_extensions) do
            local e = tostring(ext or ""):lower():gsub("^%.", ""):match("^%s*(.-)%s*$")
            if e ~= "" and e ~= "all" and not seen_exts[e] then
                seen_exts[e] = true
                table.insert(extensions, e)
            end
        end
    end

    local order_val = (type(options) == "table" and options.order)
    if not order_val or order_val == "" then
        local ok, Config = pcall(require, "annas.config")
        if ok and Config and Config.getSearchOrder then
            local ord_tbl = Config.getSearchOrder()
            if type(ord_tbl) == "table" and ord_tbl[1] then
                order_val = ord_tbl[1]
            end
        end
    end

    local function match_ext(book_fmt, target_exts)
        if not target_exts or #target_exts == 0 then return true end
        local bf = tostring(book_fmt or ""):lower():gsub("^%.", ""):match("^%s*(.-)%s*$")
        if bf == "" then return false end
        for _, te in ipairs(target_exts) do
            if bf == te then return true end
        end
        return false
    end

    local function match_lang(book_lang, target_langs)
        if not target_langs or #target_langs == 0 then return true end
        if not book_lang or book_lang == "" then return true end
        local bl = book_lang:lower()
        for _, tl in ipairs(target_langs) do
            local t = tl:lower()
            if t == "danish" or t == "da" then
                if bl:find("dan", 1, true) or bl == "da" then return true end
            elseif t == "swedish" or t == "sv" then
                if bl:find("swe", 1, true) or bl == "sv" then return true end
            elseif t == "norwegian" or t == "no" then
                if bl:find("nor", 1, true) or bl == "no" then return true end
            elseif t == "english" or t == "en" then
                if bl:find("eng", 1, true) or bl == "en" then return true end
            elseif t == "german" or t == "de" then
                if bl:find("ger", 1, true) or bl:find("deu", 1, true) or bl == "de" then return true end
            elseif t == "french" or t == "fr" then
                if bl:find("fre", 1, true) or bl:find("fra", 1, true) or bl == "fr" then return true end
            elseif t == "spanish" or t == "sp" or t == "es" then
                if bl:find("spa", 1, true) or bl == "es" or bl == "sp" then return true end
            elseif bl:find(t, 1, true) then
                return true
            end
        end
        return false
    end

    local source = (type(options) == "table" and options.source) or ""
    if not source or source == "" then
        local ok, Config = pcall(require, "annas.config")
        if ok and Config and Config.getSearchSource then
            source = Config.getSearchSource()
        else
            source = "all"
        end
    end
    source = tostring(source or "all"):lower():match("^%s*(.-)%s*$")
    if source == "" then source = "all" end

    -- Step 1: Zero-config server-assisted search via Ordpresse if reachable
    local cfg = Scraper.getOrdpresseConfig()
    if cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url) then
        local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
        local api_url = cfg.endpoint_url .. sep .. "action=annas_search&q=" .. url_encode(query)
        if category and category ~= "" then
            api_url = api_url .. "&category=" .. url_encode(category)
        end
        if source ~= "all" then
            api_url = api_url .. "&source=" .. url_encode(source)
        end
        if languages and #languages > 0 then
            for _, lang in ipairs(languages) do
                api_url = api_url .. "&lang=" .. url_encode(lang)
            end
        end
        if #extensions > 0 then
            for _, ext in ipairs(extensions) do
                api_url = api_url .. "&ext=" .. url_encode(ext)
            end
        end
        local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""
        local cmd = string.format(
            "curl -L -sS --max-time 20 %s %s -A %s -- %s 2>&1",
            curl_ca_flag(),
            extra_header,
            shell_quote(USER_AGENT),
            shell_quote(api_url)
        )
        local handle = io.popen(cmd, "r")
        local raw = nil
        if handle then
            raw = handle:read("*a")
            handle:close()
        end
        if raw and #raw > 0 then
            local ok, payload = pcall(json.decode, raw)
            if ok and type(payload) == "table" and payload.status == "ok" and type(payload.results) == "table" then
                logger.info(string.format("AnnasFetch: Server search found %d hits for '%s' (category=%s, source=%s)", #payload.results, query, category, source))
                return Scraper.sortResults(payload.results, order_val)
            end
        end
    end

    -- Helper to prepend user's custom mirror URL (SETTINGS_CUSTOM_MIRROR_KEY)
    local function copy_list(src_list)
        local out = {}
        for _, v in ipairs(src_list or {}) do table.insert(out, v) end
        return out
    end
    local mirrors = Scraper.getActiveMirrors()
    local libgen_list = copy_list(mirrors.libgen or DEFAULT_MIRRORS.libgen)
    local welib_list = copy_list(mirrors.welib or DEFAULT_MIRRORS.welib)
    local annas_list = copy_list(mirrors.annas or DEFAULT_MIRRORS.annas)
    do
        local ok_c, Config = pcall(require, "annas.config")
        if ok_c and Config and Config.getSetting and Config.SETTINGS_CUSTOM_MIRROR_KEY then
            local custom_url = Config.getSetting(Config.SETTINGS_CUSTOM_MIRROR_KEY)
            if type(custom_url) == "string" and is_safe_http_url(custom_url) then
                local clean_custom = custom_url:gsub("/+$", "")
                local custom_low = clean_custom:lower()
                if custom_low:find("libgen", 1, true) then
                    table.insert(libgen_list, 1, clean_custom)
                elseif custom_low:find("welib", 1, true) then
                    table.insert(welib_list, 1, clean_custom)
                else
                    table.insert(welib_list, 1, clean_custom)
                    table.insert(annas_list, 1, clean_custom)
                end
            end
        end
    end

    -- Step 2: Client-side Libgen scraping fallback with category mapping
    local encoded_q = url_encode(query)

    local topic_params = {}
    if category == "fiction" then
        topic_params = { "topics%5B%5D=f" }
    elseif category == "nonfiction" then
        topic_params = { "topics%5B%5D=l" }
    elseif category == "comic" then
        topic_params = { "topics%5B%5D=c" }
    elseif category == "magazine" then
        topic_params = { "topics%5B%5D=m" }
    elseif category == "article" then
        topic_params = { "topics%5B%5D=a" }
    else -- all_books (novels and non-fiction books)
        topic_params = { "topics%5B%5D=f", "topics%5B%5D=l" }
    end

    local lang_to_libgen = {
        danish = "dan", da = "dan", dan = "dan",
        english = "eng", ["en"] = "eng", eng = "eng",
        norwegian = "nor", no = "nor", nb = "nor", nn = "nor", nor = "nor",
        swedish = "swe", sv = "swe", swe = "swe",
        german = "ger", de = "ger", deu = "ger", ger = "ger",
        french = "fre", fr = "fre", fra = "fre", fre = "fre",
        spanish = "spa", sp = "spa", es = "spa", spa = "spa",
        italian = "ita", it = "ita", ita = "ita",
        dutch = "dut", nl = "dut", nld = "dut", dut = "dut",
        polish = "pol", pl = "pol", pol = "pol",
        russian = "rus", ru = "rus", rus = "rus",
        portuguese = "por", pt = "por", por = "por",
    }

    local function filter_and_dedup_hits(hits, seen, out)
        for _, h in ipairs(hits) do
            if h.md5 and not seen[h.md5] then
                local lang_ok = (not languages or #languages == 0 or match_lang(h.language or h.lang, languages))
                local ext_ok = (#extensions == 0 or match_ext(h.format or h.extension, extensions))
                if lang_ok and ext_ok then
                    seen[h.md5] = true
                    table.insert(out, h)
                end
            end
        end
    end

    local topics_qs = table.concat(topic_params, "&")

    if source == "all" or source == "libgen" then
        for _, base_url in ipairs(libgen_list) do
            local combined = {}
            local seen = {}

            if (languages and #languages > 0) or #extensions > 0 then
                local gmode_codes = {}
                local seen_codes = {}
                if languages and #languages > 0 then
                    for _, l in ipairs(languages) do
                        local c = lang_to_libgen[tostring(l):lower()]
                        if c and not seen_codes[c] then
                            seen_codes[c] = true
                            table.insert(gmode_codes, c)
                        end
                    end
                end
                local gmode_exprs = {}
                if #gmode_codes > 0 and #extensions > 0 then
                    for _, code in ipairs(gmode_codes) do
                        for _, ext in ipairs(extensions) do
                            if #gmode_exprs < 6 then
                                table.insert(gmode_exprs, query .. " lang:" .. code .. " ext:" .. ext)
                            end
                        end
                    end
                elseif #gmode_codes > 0 then
                    for _, code in ipairs(gmode_codes) do
                        table.insert(gmode_exprs, query .. " lang:" .. code)
                    end
                elseif #extensions > 0 then
                    for _, ext in ipairs(extensions) do
                        if #gmode_exprs < 6 then
                            table.insert(gmode_exprs, query .. " ext:" .. ext)
                        end
                    end
                end
                for _, expr in ipairs(gmode_exprs) do
                    local g_url = string.format(
                        "%s/index.php?req=%s&gmode=on&%s&res=100",
                        base_url,
                        url_encode(expr),
                        topics_qs
                    )
                    local html = Scraper.execCurl(g_url, 20)
                    filter_and_dedup_hits(Scraper.parseLibgenHtml(html, base_url), seen, combined)
                end
                if #combined > 0 then
                    logger.info("AnnasFetch: Found " .. #combined .. " filtered hits via Libgen gmode mirror " .. base_url)
                    return Scraper.sortResults(combined, order_val)
                end
            end

            local search_urls = {
                string.format("%s/index.php?req=%s&columns%%5B%%5D=t&columns%%5B%%5D=a&%s&res=50", base_url, encoded_q, topics_qs),
                string.format("%s/index.php?req=%s&%s&res=50", base_url, encoded_q, topics_qs),
            }
            for _, s_url in ipairs(search_urls) do
                local html = Scraper.execCurl(s_url, 20)
                filter_and_dedup_hits(Scraper.parseLibgenHtml(html, base_url), seen, combined)
                if #combined > 0 and (not languages or #languages == 0) and #extensions == 0 then
                    logger.info("AnnasFetch: Found " .. #combined .. " hits via Libgen mirror " .. base_url)
                    return Scraper.sortResults(combined, order_val)
                end
            end
            if #combined > 0 then
                logger.info("AnnasFetch: Found " .. #combined .. " filtered hits via Libgen mirror " .. base_url)
                return Scraper.sortResults(combined, order_val)
            end
        end
    end

    -- Step 3: Client-side WeLib scraping fallback
    local content_param = ""
    if category == "fiction" then
        content_param = "&content=book_fiction"
    elseif category == "nonfiction" then
        content_param = "&content=book_nonfiction"
    elseif category == "comic" then
        content_param = "&content=book_comic"
    elseif category == "magazine" then
        content_param = "&content=magazine"
    elseif category == "article" then
        content_param = "&content=journal_article"
    end

    local annas_lang_param = ""
    if languages and #languages > 0 then
        local lang_to_iso2 = {
            danish = "da", da = "da", dan = "da",
            english = "en", ["en"] = "en", eng = "en",
            norwegian = "no", no = "no", nb = "no", nn = "no", nor = "no",
            swedish = "sv", sv = "sv", swe = "sv",
            german = "de", de = "de", deu = "de", ger = "de",
            french = "fr", fr = "fr", fra = "fr", fre = "fr",
            spanish = "es", sp = "es", es = "es", spa = "es",
            italian = "it", it = "it", ita = "it",
            dutch = "nl", nl = "nl", nld = "nl", dut = "nl",
            polish = "pl", pl = "pl", pol = "pl",
            russian = "ru", ru = "ru", rus = "ru",
            portuguese = "pt", pt = "pt", por = "pt",
            arabic = "ar", ar = "ar", ara = "ar",
            armenian = "hy", hy = "hy", hye = "hy", arm = "hy",
            azerbaijani = "az", az = "az", aze = "az",
            bengali = "bn", bn = "bn", ben = "bn",
            chinese = "zh", ["traditional chinese"] = "zh", zh = "zh", zho = "zh", chi = "zh",
            georgian = "ka", ka = "ka", kat = "ka", geo = "ka",
            greek = "el", el = "el", ell = "el", gre = "el",
            hindi = "hi", hi = "hi", hin = "hi",
            indonesian = "id", id = "id", ind = "id",
            japanese = "ja", ja = "ja", jpn = "ja",
            korean = "ko", ko = "ko", kor = "ko",
            malaysian = "ms", malay = "ms", ms = "ms", msa = "ms", may = "ms",
            pashto = "ps", ps = "ps", pus = "ps",
            serbian = "sr", sr = "sr", srp = "sr",
            telugu = "te", te = "te", tel = "te",
            thai = "th", th = "th", tha = "th",
            turkish = "tr", tr = "tr", tur = "tr",
            ukrainian = "uk", uk = "uk", ukr = "uk",
            urdu = "ur", ur = "ur", urd = "ur",
            vietnamese = "vi", vi = "vi", vie = "vi",
        }
        for _, l in ipairs(languages) do
            local code = lang_to_iso2[tostring(l):lower()] or tostring(l):lower()
            annas_lang_param = annas_lang_param .. "&lang=" .. url_encode(code)
        end
    end

    local annas_ext_param = ""
    if #extensions > 0 then
        for _, ext in ipairs(extensions) do
            annas_ext_param = annas_ext_param .. "&ext=" .. url_encode(ext)
        end
    end

    if source == "all" or source == "welib" then
        for _, base_url in ipairs(welib_list) do
            local search_url = string.format("%s/search?q=%s%s%s%s", base_url, encoded_q, content_param, annas_lang_param, annas_ext_param)
            local html = Scraper.execCurl(search_url, 20)
            local combined = {}
            local seen = {}
            filter_and_dedup_hits(Scraper.parseAnnasHtml(html, base_url, "welib"), seen, combined)
            if #combined > 0 then
                logger.info("AnnasFetch: Found " .. #combined .. " hits via WeLib mirror " .. base_url)
                return Scraper.sortResults(combined, order_val)
            end
        end
    end

    -- Step 4: Client-side Anna's Archive scraping fallback
    if source == "all" or source == "annas" then
        for _, base_url in ipairs(annas_list) do
            local search_url = string.format("%s/search?q=%s%s%s%s", base_url, encoded_q, content_param, annas_lang_param, annas_ext_param)
            local html = Scraper.execCurl(search_url, 20)
            local combined = {}
            local seen = {}
            filter_and_dedup_hits(Scraper.parseAnnasHtml(html, base_url, "annas"), seen, combined)
            if #combined > 0 then
                logger.info("AnnasFetch: Found " .. #combined .. " hits via Anna mirror " .. base_url)
                return Scraper.sortResults(combined, order_val)
            end
        end
    end

    return {}
end

function Scraper.enrichBook(book, force_refresh)
    if type(book) ~= "table" then
        return nil
    end
    local cfg = Scraper.getOrdpresseConfig()
    if not (cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url)) then
        return nil
    end

    local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
    local parts = {
        cfg.endpoint_url .. sep .. "action=annas_enrich",
    }
    local function add_param(k, v)
        if v ~= nil and tostring(v) ~= "" and tostring(v) ~= "N/A" then
            table.insert(parts, k .. "=" .. url_encode(tostring(v)))
        end
    end

    add_param("md5", book.md5)
    add_param("title", book.title)
    add_param("author", book.author)
    add_param("isbn", book.isbn)
    add_param("year", book.year)
    add_param("lang", book.language or book.lang)
    add_param("publisher", book.publisher)
    add_param("pages", book.pages)
    add_param("series", book.series)
    if force_refresh then
        table.insert(parts, "refresh=1")
    end

    local api_url = table.concat(parts, "&")
    if not is_safe_http_url(api_url) then
        return nil
    end

    local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""
    local cmd = string.format(
        "curl -L -sS --max-time 6 %s %s -A %s -- %s 2>&1",
        curl_ca_flag(),
        extra_header,
        shell_quote(USER_AGENT),
        shell_quote(api_url)
    )
    local handle = io.popen(cmd, "r")
    local raw = nil
    if handle then
        raw = handle:read("*a")
        handle:close()
    end
    if raw and #raw > 0 then
        local ok, payload = pcall(json.decode, raw)
        if ok and type(payload) == "table" and payload.status == "ok" then
            return payload
        end
    end
    return nil
end

function Scraper.downloadCover(book, target_path)
    if type(book) ~= "table" or type(target_path) ~= "string" or target_path == "" then
        return false, "Invalid cover parameters"
    end
    local cfg = Scraper.getOrdpresseConfig()
    if not (cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url)) then
        return false, "Ordpresse endpoint unavailable"
    end

    local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
    local parts = {
        cfg.endpoint_url .. sep .. "action=annas_cover",
    }
    local function add_param(k, v)
        if v ~= nil and tostring(v) ~= "" and tostring(v) ~= "N/A" then
            table.insert(parts, k .. "=" .. url_encode(tostring(v)))
        end
    end
    add_param("md5", book.md5)
    add_param("isbn", book.isbn)
    add_param("url", book.cover)

    local api_url = table.concat(parts, "&")
    if not is_safe_http_url(api_url) then
        return false, "Invalid cover URL"
    end

    local temp_path = target_path .. ".part"
    pcall(os.remove, temp_path)

    local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""
    local cmd = string.format(
        "curl -L -sS --max-time 12 %s %s -A %s -o %s -- %s 2>&1",
        curl_ca_flag(),
        extra_header,
        shell_quote(USER_AGENT),
        shell_quote(temp_path),
        shell_quote(api_url)
    )
    os.execute(cmd)

    local f = io.open(temp_path, "rb")
    if not f then
        return false, "No cover available"
    end
    local head = f:read(16) or ""
    local sz = f:seek("end") or 0
    f:close()

    local is_image = head:sub(1, 3) == "\255\216\255"
        or head:sub(1, 4) == "\137PNG"
        or head:sub(1, 4) == "GIF8"
        or head:sub(1, 4) == "RIFF"
    if sz > 200 and is_image then
        pcall(os.remove, target_path)
        local ok_ren = os.rename(temp_path, target_path)
        if ok_ren then
            return true, nil
        end
    end

    pcall(os.remove, temp_path)
    return false, "No cover available"
end

function Scraper.isValidDownloadedBook(filepath, ext, exec_ok)
    if exec_ok ~= 0 and exec_ok ~= true then
        return false, "download command exited with status: " .. tostring(exec_ok)
    end
    if type(filepath) ~= "string" or filepath == "" then
        return false, "missing filepath"
    end
    local f = io.open(filepath, "rb")
    if not f then
        return false, "file could not be opened"
    end
    local head = f:read(512) or ""
    local sz = f:seek("end") or 0
    if sz <= 1000 then
        f:close()
        return false, "file too small (" .. tostring(sz) .. " bytes)"
    end
    local head_lower = head:lower()
    if head_lower:find("^%s*<!doctype html") or head_lower:find("^%s*<html") then
        f:close()
        return false, "response is an HTML page"
    end
    local norm_ext = tostring(ext or ""):lower()
    if norm_ext == "epub" or norm_ext == "cbz" then
        if head:sub(1, 4) ~= "PK\003\004" then
            f:close()
            return false, "missing ZIP header"
        end
        local tail_start = math.max(0, sz - 65557)
        f:seek("set", tail_start)
        local tail = f:read("*a") or ""
        if not tail:find("PK\005\006", 1, true) then
            f:close()
            return false, "truncated ZIP archive (missing EOCD)"
        end
    elseif norm_ext == "pdf" then
        if head:sub(1, 5) ~= "%PDF-" then
            f:close()
            return false, "missing PDF header"
        end
    end
    f:close()
    return true, nil
end

function Scraper.queue_book_on_server(book)
    if type(book) ~= "table" then
        return false, "Invalid book metadata.", nil
    end
    local cfg = Scraper.getOrdpresseConfig()
    if not (cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url)) then
        return false, "Ordpresse server endpoint is not configured.", nil
    end
    local md5 = tostring(book.md5 or book.hash or "")
    if #md5 ~= 32 then
        return false, "Book is missing a valid 32-char MD5 hash.", nil
    end
    local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
    local api_url = cfg.endpoint_url
        .. sep .. "action=annas_queue_download"
        .. "&md5=" .. url_encode(md5)
        .. "&title=" .. url_encode(tostring(book.title or ""))
        .. "&author=" .. url_encode(tostring(book.author or ""))
        .. "&format=" .. url_encode(tostring(book.format or "epub"))
    local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""
    local cmd = string.format(
        "curl -L -sS --max-time 20 %s %s -A %s -- %s 2>&1",
        curl_ca_flag(),
        extra_header,
        shell_quote(USER_AGENT),
        shell_quote(api_url)
    )
    local handle = io.popen(cmd, "r")
    local raw = nil
    if handle then
        raw = handle:read("*a")
        handle:close()
    end
    if not raw or #raw == 0 then
        return false, "No response from Ordpresse server.", nil
    end
    local ok, payload = pcall(json.decode, raw)
    if not ok or type(payload) ~= "table" then
        return false, "Invalid JSON response from Ordpresse server.", nil
    end
    if payload.status == "queued" or payload.status == "already_exists" then
        return true, tostring(payload.message or "Queued on server."), payload
    end
    return false, tostring(payload.detail or payload.message or "Server queue failed."), payload
end

function Scraper.get_server_queue_status()
    local cfg = Scraper.getOrdpresseConfig()
    if not (cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url)) then
        return false, nil, "Ordpresse server endpoint is not configured."
    end
    local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
    local api_url = cfg.endpoint_url .. sep .. "action=annas_queue_status"
    local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""
    local cmd = string.format(
        "curl -L -sS --max-time 20 %s %s -A %s -- %s 2>&1",
        curl_ca_flag(),
        extra_header,
        shell_quote(USER_AGENT),
        shell_quote(api_url)
    )
    local handle = io.popen(cmd, "r")
    local raw = nil
    if handle then
        raw = handle:read("*a")
        handle:close()
    end
    if not raw or #raw == 0 then
        return false, nil, "No response from Ordpresse server."
    end
    local ok, payload = pcall(json.decode, raw)
    if not ok or type(payload) ~= "table" then
        return false, nil, "Invalid JSON response from Ordpresse server."
    end
    return true, payload, nil
end

function Scraper.download_book(book, path, progress_callback, is_cancelled_func)
    if not book or type(book.md5) ~= "string" or not book.md5:match("^[0-9a-fA-F]+$") or #book.md5 ~= 32 then
        return "Failed, invalid book metadata"
    end

    if is_cancelled_func and is_cancelled_func() then
        return "Download cancelled"
    end

    local clean_title = Scraper.sanitize_name(book.title or "Book"):sub(1, 60)
    local clean_author = Scraper.sanitize_name(book.author or "Author"):sub(1, 40)
    local raw_ext = tostring(book.format or book.extension or "epub"):lower():gsub("[^a-z0-9]", "")
    local ext = (#raw_ext >= 1 and #raw_ext <= 8) and raw_ext or "epub"
    local filename = string.format("%s/%s_%s.%s", path:gsub("/+$", ""), clean_title, clean_author, ext)
    local temp_file = filename .. ".part"

    -- 1. Try server-assisted streaming download through Ordpresse
    local cfg = Scraper.getOrdpresseConfig()
    if cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url) then
        local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
        local title_param = url_encode(clean_title)
        local author_param = url_encode(clean_author)
        local fn_param = url_encode(clean_title .. "_" .. clean_author .. "." .. ext)
        local stream_url = cfg.endpoint_url .. sep .. "action=annas_download&md5=" .. url_encode(book.md5) .. "&title=" .. title_param .. "&author=" .. author_param .. "&filename=" .. fn_param
        local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""

        pcall(os.remove, temp_file)
        logger.info("AnnasFetch: Streaming book download from Ordpresse server: " .. redact_api_key(stream_url))
        local dl_cmd = string.format(
            "curl -L -sS --fail --connect-timeout 20 --speed-limit 1024 --speed-time 45 %s %s -A %s -o %s -- %s 2>&1",
            curl_ca_flag(),
            extra_header,
            shell_quote(USER_AGENT),
            shell_quote(temp_file),
            shell_quote(stream_url)
        )
        local dl_ok = os.execute(dl_cmd)
        local valid, reason = Scraper.isValidDownloadedBook(temp_file, ext, dl_ok)
        if valid then
            local f_sz = io.open(temp_file, "rb")
            local sz = f_sz and (f_sz:seek("end") or 0) or 0
            if f_sz then f_sz:close() end
            os.rename(temp_file, filename)
            logger.info("AnnasFetch: Download complete via server stream: " .. filename .. " (" .. sz .. " bytes)")
            return filename
        else
            logger.warn("AnnasFetch: Server stream download failed validation (" .. tostring(reason) .. "). Falling back to ticket/mirrors.")
            pcall(os.remove, temp_file)
        end
    end

    if is_cancelled_func and is_cancelled_func() then
        return "Download cancelled"
    end

    -- 2. Try server-assisted download ticket resolution if Ordpresse available
    local direct_ticket_url = nil
    if cfg and cfg.endpoint_url and is_safe_http_url(cfg.endpoint_url) then
        local sep = string.find(cfg.endpoint_url, "?", 1, true) and "&" or "?"
        local api_url = cfg.endpoint_url .. sep .. "action=annas_download_ticket&md5=" .. url_encode(book.md5)
        local extra_header = (cfg.api_key and cfg.api_key ~= "") and string.format("-H %s", shell_quote("X-API-Key: " .. cfg.api_key)) or ""
        local cmd = string.format(
            "curl -L -sS --max-time 10 %s %s -A %s -- %s 2>&1",
            curl_ca_flag(),
            extra_header,
            shell_quote(USER_AGENT),
            shell_quote(api_url)
        )
        local handle = io.popen(cmd, "r")
        local raw = nil
        if handle then
            raw = handle:read("*a")
            handle:close()
        end
        if raw and #raw > 0 then
            local ok, payload = pcall(json.decode, raw)
            if ok and type(payload) == "table" and is_safe_http_url(payload.download_url) then
                direct_ticket_url = payload.download_url
            end
        end
    end

    if is_cancelled_func and is_cancelled_func() then
        return "Download cancelled"
    end

    if direct_ticket_url then
        pcall(os.remove, temp_file)
        logger.info("AnnasFetch: Downloading from server-resolved ticket: " .. redact_api_key(direct_ticket_url))
        local dl_cmd = string.format(
            "curl -L -sS --fail --connect-timeout 20 --speed-limit 1024 --speed-time 45 %s -A %s -c %s -b %s -o %s -- %s 2>&1",
            curl_ca_flag(),
            shell_quote(USER_AGENT),
            shell_quote(COOKIE_JAR),
            shell_quote(COOKIE_JAR),
            shell_quote(temp_file),
            shell_quote(direct_ticket_url)
        )
        local dl_ok = os.execute(dl_cmd)
        local valid, reason = Scraper.isValidDownloadedBook(temp_file, ext, dl_ok)
        if valid then
            local f_sz = io.open(temp_file, "rb")
            local sz = f_sz and (f_sz:seek("end") or 0) or 0
            if f_sz then f_sz:close() end
            os.rename(temp_file, filename)
            logger.info("AnnasFetch: Download complete: " .. filename .. " (" .. sz .. " bytes)")
            return filename
        else
            logger.warn("AnnasFetch: Server ticket download failed validation (" .. tostring(reason) .. "). Falling back to direct mirrors.")
            pcall(os.remove, temp_file)
        end
    end

    -- 2. Direct mirror fallback
    local mirrors = Scraper.getActiveMirrors()
    local libgen_mirrors = mirrors.libgen or DEFAULT_MIRRORS.libgen

    for _, base_url in ipairs(libgen_mirrors) do
        if is_cancelled_func and is_cancelled_func() then
            pcall(os.remove, temp_file)
            return "Download cancelled"
        end

        local ads_url = string.format("%s/ads.php?md5=%s", base_url, book.md5)
        logger.info("AnnasFetch: Fetching download ticket from " .. ads_url)
        local page_html = Scraper.execCurl(ads_url, 15)

        if page_html and #page_html > 100 then
            local get_link = page_html:match('href="([^"]*get%.php[^"]*)"')
                or page_html:match("href='([^']*get%.php[^']*)'")

            local direct_download_url
            if get_link then
                direct_download_url = base_url .. "/" .. get_link:gsub("^/", "")
            else
                direct_download_url = string.format("%s/get.php?md5=%s", base_url, book.md5)
            end

            if is_safe_http_url(direct_download_url) then
                logger.info("AnnasFetch: Downloading from " .. redact_api_key(direct_download_url))
                pcall(os.remove, temp_file)

                local dl_cmd = string.format(
                    "curl -L -sS --fail --connect-timeout 20 --speed-limit 1024 --speed-time 45 %s -A %s -c %s -b %s -o %s -- %s 2>&1",
                    curl_ca_flag(),
                    shell_quote(USER_AGENT),
                    shell_quote(COOKIE_JAR),
                    shell_quote(COOKIE_JAR),
                    shell_quote(temp_file),
                    shell_quote(direct_download_url)
                )

                local dl_ok = os.execute(dl_cmd)
                local valid, reason = Scraper.isValidDownloadedBook(temp_file, ext, dl_ok)
                if valid then
                    local f_sz = io.open(temp_file, "rb")
                    local sz = f_sz and (f_sz:seek("end") or 0) or 0
                    if f_sz then f_sz:close() end
                    os.rename(temp_file, filename)
                    logger.info("AnnasFetch: Download complete: " .. filename .. " (" .. sz .. " bytes)")
                    return filename
                else
                    logger.warn("AnnasFetch: Download from " .. base_url .. " failed validation (" .. tostring(reason) .. ").")
                    pcall(os.remove, temp_file)
                end
            end
        end
    end

    pcall(os.remove, temp_file)
    return "Failed, could not download book from any active mirrors. Please check Wi-Fi connection."
end

-- Backward compatibility for callers in main.lua & ui.lua
function scraper(query, page, options)
    local opts = options
    if not opts and type(page) == "table" then
        opts = page
    elseif type(page) == "number" then
        opts = type(options) == "table" and options or {}
        opts.page = page
    end
    return Scraper.search(query, opts)
end

function download_book(...)
    return Scraper.download_book(...)
end

function enrich_book(book, force_refresh)
    return Scraper.enrichBook(book, force_refresh)
end

function download_cover(book, target_path)
    return Scraper.downloadCover(book, target_path)
end

function sanitize_name(name)
    return Scraper.sanitize_name(name)
end

function check_url(url, timeout)
    local out = Scraper.execCurl(url, timeout)
    if out and #out > 0 then
        return "success", out
    end
    return "network_error", nil
end

function force_refresh_domains()
    pcall(os.remove, CACHE_FILE)
    local mirrors = Scraper.getActiveMirrors()
    if type(mirrors) == "table" and (
        (mirrors.libgen and #mirrors.libgen > 0)
        or (mirrors.welib and #mirrors.welib > 0)
        or (mirrors.annas and #mirrors.annas > 0)
        or (mirrors.gutenberg and #mirrors.gutenberg > 0)
        or (mirrors.archive and #mirrors.archive > 0)
    ) then
        return true, "Mirrors refreshed successfully."
    end
    return false, "Could not refresh mirrors."
end

return Scraper
