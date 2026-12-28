local UIManager = require("ui/uimanager")
local InfoMessage = require("ui/widget/infomessage")
local ConfirmBox = require("ui/widget/confirmbox")
local TextViewer = require("ui/widget/textviewer")
local T = require("annas.gettext")
local DownloadMgr = require("ui/downloadmgr")
local InputDialog = require("ui/widget/inputdialog")
local ButtonDialog = require("ui/widget/buttondialog")
local Menu = require("annas.menu")
local util = require("util")
local logger = require("logger")
local Config = require("annas.config")
local Api = require("annas.api")
local Ota = require("annas.ota")
local AsyncHelper = require("annas.async_helper")
local Scraper = require('src.scraper')
local Ui = {}

local _plugin_instance = nil

function Ui.setPluginInstance(plugin_instance)
    _plugin_instance = plugin_instance
end

local function _showAndTrackDialog(dialog)
    if _plugin_instance and _plugin_instance.dialog_manager then
        return _plugin_instance.dialog_manager:showAndTrackDialog(dialog)
    else
        UIManager:show(dialog)
        return dialog
    end
end

local function _closeAndUntrackDialog(dialog)
    if _plugin_instance and _plugin_instance.dialog_manager then
        _plugin_instance.dialog_manager:closeAndUntrackDialog(dialog)
    else
        if dialog then
            UIManager:close(dialog)
        end
    end
end

local function _colon_concat(a, b)
    return a .. ": " .. b
end

function Ui.colonConcat(a, b)
    return _colon_concat(a, b)
end

function Ui.showInfoMessage(text)
    if _plugin_instance and _plugin_instance.dialog_manager then
        _plugin_instance.dialog_manager:showInfoMessage(text)
    else
        UIManager:show(InfoMessage:new{ text = text })
    end
end

function Ui.showErrorMessage(text)
    if _plugin_instance and _plugin_instance.dialog_manager then
        _plugin_instance.dialog_manager:showErrorMessage(text)
    else
        UIManager:show(InfoMessage:new{ text = text, timeout = 5 })
    end
end

function Ui.showLoadingMessage(text)
    local message = InfoMessage:new{ 
        text = string.format("\u{23f3}  %s", text),
        dismissable = false,
        show_icon = false,
        force_one_line = true,
    }
    UIManager:show(message)
    return message
end

function Ui.showBookDownloadProgress(book, custom_title, on_cancel)
    local title = custom_title or T("Downloading…")
    
    local ok, ProgressbarDialog = pcall(require, "ui/widget/progressbardialog")
    if ok and ProgressbarDialog then
        -- Default estimate if size is unavailable (10MB)
        local max_bytes = 10 * 1024 * 1024
        
        -- Try to parse size string if present (e.g. "4.5MB")
        local size_str = "Unknown Size"
        if type(book.size) == "string" and book.size ~= "N/A" then
            size_str = book.size
            local num = tonumber(book.size:match("([%d.]+)"))
            if num and book.size:match("MB") then
                max_bytes = num * 1024 * 1024
            elseif num and book.size:match("KB") then
                max_bytes = num * 1024
            end
        end

        local progressbar_dialog = ProgressbarDialog:new{
            title = title,
            subtitle = string.format("%s (%s)", book.title, size_str),
            progress_max = max_bytes,
            refresh_time_seconds = 1,
            dismissable = true,
            dismiss_text = T("Cancel download?"),
            dismiss_callback = on_cancel,
        }
        
        -- fix progress bar fill color on Koreader 2025.08+
        if progressbar_dialog.progress_bar then  
            progressbar_dialog.progress_bar.fillcolor = require("ffi/blitbuffer").COLOR_BLACK
        end

        local report_callback = function(progress)
            -- if download exceeds our estimated max_bytes, bump max_bytes slightly so it doesn't crash
            if progress > progressbar_dialog.progress_max then
                progressbar_dialog.progress_max = progress * 1.5
            end
            progressbar_dialog:reportProgress(progress)
        end
        
        progressbar_dialog:show()
        return progressbar_dialog, report_callback
    else
        return Ui.showLoadingMessage(title), nil
    end
end

function Ui.closeMessage(message_widget)
    if message_widget then
        if type(message_widget.close) == "function" then
            message_widget:close()
            -- Ensure complete screen refresh after closing the progress dialog
            -- Use setDirty with "full" to completely redraw the screen area
            UIManager:setDirty("all", "full")
        else
            UIManager:close(message_widget)
        end
    end
end

function Ui.showFullTextDialog(title, full_text)
    local dialog = TextViewer:new{
        title = title,
        text = full_text,
    }
    _showAndTrackDialog(dialog)
end

function Ui.showCoverDialog(title, img_path)
    local ImageViewer = require("ui/widget/imageviewer")
    local dialog = ImageViewer:new{
        file = img_path,
        modal = true,
        with_title_bar = true,
        title_text = title or T("Cover"),
        buttons_visible = false,
        scale_factor = 0
    }
    _showAndTrackDialog(dialog)
end

function Ui.showSimpleMessageDialog(title, text)
    if _plugin_instance and _plugin_instance.dialog_manager then
        _plugin_instance.dialog_manager:showConfirmDialog({
            title = title,
            text = text,
            cancel_text = T("Close"),
            no_ok_button = true,
        })
    else
        local dialog = ConfirmBox:new{
            title = title,
            text = text,
            cancel_text = T("Close"),
            no_ok_button = true,
        }
        UIManager:show(dialog)
    end
end

function Ui.showCustomMirrorUrlDialog()
    local current_url = Config.getSetting(Config.SETTINGS_CUSTOM_MIRROR_KEY) or ""
    local dialog

    dialog = InputDialog:new{
        title = T("Custom Mirror URL"),
        description = T("Enter a custom LibGen, WeLib, or Anna's Archive mirror URL (e.g. https://welib.org). Leave empty to use auto-detected mirrors."),
        input = current_url,
        buttons = {{
            {
                text = T("Cancel"),
                id = "close",
                callback = function() _closeAndUntrackDialog(dialog) end,
            },
            {
                text = T("Clear"),
                callback = function()
                    Config.deleteSetting(Config.SETTINGS_CUSTOM_MIRROR_KEY)
                    _closeAndUntrackDialog(dialog)
                    Ui.showInfoMessage(T("Custom mirror URL cleared. Using auto-detected mirrors."))
                end,
            },
            {
                text = T("Save"),
                callback = function()
                    local raw_input = dialog:getInputText() or ""
                    local trimmed = util.trim(raw_input)
                    if trimmed == "" then
                        Config.deleteSetting(Config.SETTINGS_CUSTOM_MIRROR_KEY)
                        _closeAndUntrackDialog(dialog)
                        Ui.showInfoMessage(T("Custom mirror URL cleared. Using auto-detected mirrors."))
                    else
                        -- Normalize: ensure https:// prefix
                        if not trimmed:match("^https?://") then
                            trimmed = "https://" .. trimmed
                        end
                        -- Remove trailing slash
                        trimmed = trimmed:gsub("/+$", "")
                        Config.saveSetting(Config.SETTINGS_CUSTOM_MIRROR_KEY, trimmed)
                        _closeAndUntrackDialog(dialog)
                        Ui.showInfoMessage(string.format(T("Custom mirror URL set to: %s"), trimmed))
                    end
                end,
            },
        }},
    }
    _showAndTrackDialog(dialog)
    dialog:onShowKeyboard()
end

function Ui.showDownloadDirectoryDialog()
    local current_dir = Config.getSetting(Config.SETTINGS_DOWNLOAD_DIR_KEY)
    DownloadMgr:new{
        title = T("Select Download Directory"),
        onConfirm = function(path)
            if path then
                Config.saveSetting(Config.SETTINGS_DOWNLOAD_DIR_KEY, path)
                Ui.showInfoMessage(string.format(T("Download directory set to: %s"), path))
            else
                Ui.showErrorMessage(T("No directory selected."))
            end
        end,
    }:chooseDir(current_dir)
end

function Ui.showSettingsDialog()

    local full_source_path = debug.getinfo(1, "S").source
    if full_source_path:sub(1,1) == "@" then
        full_source_path = full_source_path:sub(2)
    end
    local foo, _ = util.splitFilePathName(full_source_path):gsub("/+", "/")
    local plugin_path, _ = foo:gsub("/annas/", "")

    local dialog
    dialog = ButtonDialog:new{
        title = T("Settings"),
        buttons = {
            {{
            text = T("Refresh Mirrors"),
            callback = function()
                _closeAndUntrackDialog(dialog)
                local loading_msg = Ui.showLoadingMessage(T("Refreshing active book mirrors..."))
                UIManager:nextTick(function()
                    local ok, msg = force_refresh_domains()
                    Ui.closeMessage(loading_msg)
                    if ok then
                        Ui.showInfoMessage(msg)
                    else
                        Ui.showErrorMessage(msg)
                    end
                end)
            end,
            }},{{
            text = T("Custom Mirror URL"),
            callback = function()
                _closeAndUntrackDialog(dialog)
                Ui.showCustomMirrorUrlDialog()
            end,
            }},{{
            text = T("Set Download Directory"),
            callback = function()
                _closeAndUntrackDialog(dialog)
                Ui.showDownloadDirectoryDialog()
            end,
            }},{{
            text = "[Q] " .. T("Server Download Queue"),
            callback = function()
                _closeAndUntrackDialog(dialog)
                if _plugin_instance and _plugin_instance.showServerQueueStatus then
                    _plugin_instance:showServerQueueStatus()
                end
            end,
            }},{{
            text = T("Check for Updates"),
            keep_menu_open = false,
            separator = true,
            callback = function()
                _closeAndUntrackDialog(dialog)
                if plugin_path then
                    Ota.startUpdateProcess(plugin_path)
                else
                    logger.err("Annas: Plugin path not available for OTA update.")
                    Ui.showErrorMessage(T("Error: Plugin path not found. Cannot check for updates."))
                end
            end,
            }},{{
            text = T("Back"),
            id = "close",
            callback = function()
                _closeAndUntrackDialog(dialog)
                if _plugin_instance then
                    Ui.showSearchDialog(_plugin_instance)
                end
            end,
            }}
        }
    }
    
    _showAndTrackDialog(dialog)
end

local function _showMultiSelectionDialog(parent_ui, title, setting_key, options_list, ok_callback, is_single)
    local selected_values_table = Config.getSetting(setting_key, {})
    local selected_values_set = {}
    for _, value in ipairs(selected_values_table) do
        selected_values_set[value] = true
    end

    local current_selection_state = {}
    for _, option_info in ipairs(options_list) do
        current_selection_state[option_info.value] = selected_values_set[option_info.value] or false
    end

    local menu_items = {}
    local selection_menu

    for i, option_info in ipairs(options_list) do
        local option_value = option_info.value
        menu_items[i] = {
            text = option_info.name,
            mandatory_func = function()
                return current_selection_state[option_value] and "[X]" or "[ ]"
            end,
            callback = function()
                current_selection_state[option_value] = not current_selection_state[option_value]
                selection_menu:updateItems(nil, true)
                -- single select
                if is_single then
                    selection_menu:onClose()
                end
            end,
            keep_menu_open = true,
        }
    end

    selection_menu = Menu:new{
        title = title,
        item_table = menu_items,
        parent = parent_ui,
        show_captions = true,
        onClose = function()
            local ok, err = pcall(function()
                local new_selected_values = {}
                for value, is_selected in pairs(current_selection_state) do
                    if is_selected then table.insert(new_selected_values, value) end
                end
                if is_single and #new_selected_values > 1 then
                    local original_option = selected_values_table[1]
                    for i = #new_selected_values, 1, -1 do
                        if new_selected_values[i] == original_option then
                            table.remove(new_selected_values, i)
                        end
                    end
                end

                table.sort(new_selected_values, function(a, b)
                    local name_a, name_b
                    for _, info in ipairs(options_list) do
                        if info.value == a then name_a = info.name end
                        if info.value == b then name_b = info.name end
                    end
                    return (name_a or "") < (name_b or "")
                end)

                if #new_selected_values > 0 then
                    Config.saveSetting(setting_key, new_selected_values)
                    return #new_selected_values
                else
                    Config.deleteSetting(setting_key)
                end
            end)

            UIManager:close(selection_menu)
            if ok then
                if type(ok_callback) == "function" then
                    ok_callback(err)
                else
                    Ui.showInfoMessage(string.format(T("%d items selected for %s."), err, title))
                end
            else
                logger.err("Annas:Ui._editConfigOptionsDialog - Error during onClose for %s: %s", title, tostring(err))
                Ui.showInfoMessage(string.format(T("Filter cleared for %s."), title))
            end
        end,
    }
    _showAndTrackDialog(selection_menu)
end

local function  _showRadioSelectionDialog(parent_ui, title, setting_key, options_list, ok_callback)
    _showMultiSelectionDialog(parent_ui, title, setting_key, options_list, ok_callback, true)
end

function Ui.showLanguageSelectionDialog(parent_ui)
    _showMultiSelectionDialog(parent_ui, T("Select search languages"), Config.SETTINGS_SEARCH_LANGUAGES_KEY, Config.SUPPORTED_LANGUAGES)
end

function Ui.showExtensionSelectionDialog(parent_ui)
    _showMultiSelectionDialog(parent_ui, T("Select search formats"), Config.SETTINGS_SEARCH_EXTENSIONS_KEY, Config.SUPPORTED_EXTENSIONS)
end

function Ui.showOrdersSelectionDialog(parent_ui, ok_callback)
    _showRadioSelectionDialog(parent_ui, T("Select search order"), Config.SETTINGS_SEARCH_ORDERS_KEY, Config.SUPPORTED_ORDERS, ok_callback)
end

function Ui.showCategoriesSelectionDialog(parent_ui, ok_callback)
    _showRadioSelectionDialog(parent_ui, T("Select content type"), Config.SETTINGS_SEARCH_CATEGORY_KEY, Config.SUPPORTED_CATEGORIES, ok_callback)
end

function Ui.showSourcesSelectionDialog(parent_ui, ok_callback)
    _showRadioSelectionDialog(parent_ui, T("Select book source"), Config.SETTINGS_SEARCH_SOURCE_KEY, Config.SUPPORTED_SOURCES, ok_callback)
end

function Ui.showGenericInputDialog(title, setting_key, current_value_or_default, is_password, validate_and_save_callback)
    local dialog

    dialog = InputDialog:new{
        title = title,
        input = current_value_or_default or "",
        text_type = is_password and "password" or nil,
        buttons = {{
            {
                text = T("Cancel"),
                id = "close",
                callback = function() _closeAndUntrackDialog(dialog) end,
            },
            {
                text = T("Set"),
                callback = function()
                    local raw_input = dialog:getInputText() or ""
                    local close_dialog_after_action = false

                    if validate_and_save_callback then
                        if validate_and_save_callback(raw_input, setting_key) then
                            Ui.showInfoMessage(T("Setting saved successfully!"))
                            close_dialog_after_action = true
                        end
                    else
                        local trimmed_input = util.trim(raw_input)
                        if trimmed_input ~= "" then
                            Config.saveSetting(setting_key, trimmed_input)
                            Ui.showInfoMessage(T("Setting saved successfully!"))
                        else
                            Config.deleteSetting(setting_key)
                            Ui.showInfoMessage(T("Setting cleared."))
                        end
                        close_dialog_after_action = true
                    end

                    if close_dialog_after_action then
                        _closeAndUntrackDialog(dialog)
                    end
                end,
            },
        }},
    }
    _showAndTrackDialog(dialog)
    dialog:onShowKeyboard()
end

function Ui.showSearchDialog(parent_annas, def_input, Ota)
    -- save last search input
    if Ui._last_search_input and not def_input then
        def_input = Ui._last_search_input
    end

    local dialog
    local search_order_name = Config.getSearchOrderName()
    local category_name = Config.getSearchCategoryName()
    local source_name = Config.getSearchSourceName and Config.getSearchSourceName() or T("All Sources")
    
    local selected_languages = Config.getSearchLanguages()
    local selected_extensions = Config.getSearchExtensions()
    
    local lang_text = T("Set languages")
    if #selected_languages > 0 then
        if #selected_languages == 1 then
            local lang_display = selected_languages[1]
            for _, info in ipairs(Config.SUPPORTED_LANGUAGES) do
                if info.value == selected_languages[1] then
                    lang_display = info.name
                    break
                end
            end
            lang_text = string.format(T("Language: %s"), lang_display)
        else
            lang_text = string.format(T("Languages (%d)"), #selected_languages)
        end
    end
    
    local format_text = T("Set formats")
    if #selected_extensions > 0 then
        if #selected_extensions == 1 then
            for _, ext_info in ipairs(Config.SUPPORTED_EXTENSIONS) do
                if ext_info.value == selected_extensions[1] then
                    format_text = string.format(T("Format: %s"), ext_info.name)
                    break
                end
            end
        else
            format_text = string.format(T("Formats (%d)"), #selected_extensions)
        end
    end

    dialog = InputDialog:new{
        title = T("Book Search (Ordpresse)"),
        input = def_input,
        buttons = {{{
        text = T("Search"),
        callback = function()
            local query = dialog:getInputText()
            _closeAndUntrackDialog(dialog)

            if not query or not query:match("%S") then
                Ui.showErrorMessage(T("Please enter a search term."))
                return
            end
            Ui._last_search_input = query

            local trimmed_query = util.trim(query)
            parent_annas:performSearch(trimmed_query)
        end,
        }},{{
            text = string.format("%s: %s \u{25BC}", T("Category"), category_name),
            callback = function()
                local typed_input = dialog:getInputText() or def_input
                _closeAndUntrackDialog(dialog)
                Ui.showCategoriesSelectionDialog(parent_annas, function(count)
                    Ui.showSearchDialog(parent_annas, typed_input)
                end)
            end
        },{
            text = string.format("%s: %s \u{25BC}", T("Source"), source_name),
            callback = function()
                local typed_input = dialog:getInputText() or def_input
                _closeAndUntrackDialog(dialog)
                Ui.showSourcesSelectionDialog(parent_annas, function(count)
                    Ui.showSearchDialog(parent_annas, typed_input)
                end)
            end
        }},{{
            text = lang_text,
            callback = function()
                local typed_input = dialog:getInputText() or def_input
                _closeAndUntrackDialog(dialog)
                _showMultiSelectionDialog(parent_annas, T("Select search languages"), Config.SETTINGS_SEARCH_LANGUAGES_KEY, Config.SUPPORTED_LANGUAGES, function(count)
                    Ui.showSearchDialog(parent_annas, typed_input)
                end)
            end
        },{
            text = format_text,
            callback = function()
                local typed_input = dialog:getInputText() or def_input
                _closeAndUntrackDialog(dialog)
                _showMultiSelectionDialog(parent_annas, T("Select search formats"), Config.SETTINGS_SEARCH_EXTENSIONS_KEY, Config.SUPPORTED_EXTENSIONS, function(count)
                    Ui.showSearchDialog(parent_annas, typed_input)
                end)
            end
        }},{{
            text = string.format("%s: %s \u{25BC}", T("Sort by"), search_order_name),
            callback = function()
                local typed_input = dialog:getInputText() or def_input
                _closeAndUntrackDialog(dialog)
                Ui.showOrdersSelectionDialog(parent_annas, function(count)
                    Ui.showSearchDialog(parent_annas, typed_input)
                end)
            end
        },{
            text = T("Settings"),
            keep_menu_open = true,
            callback = function()
                _closeAndUntrackDialog(dialog)
                logger.dbg("Ui: showing settings dialog")
                Ui.showSettingsDialog(Ota)
            end,
        },{
            text = T("Cancel"),
            id = "close",
            callback = function() _closeAndUntrackDialog(dialog) end,
        }}}
    }
    _showAndTrackDialog(dialog)
    dialog:onShowKeyboard()
end

local function _cleanPages(pages)
    if pages == nil or pages == "" or pages == 0 or pages == "0" or pages == "N/A" then
        return nil
    end
    local num = tonumber(tostring(pages):match("(%d+)"))
    if num and num > 0 then
        return tostring(num)
    end
    return nil
end

local function _isBlankMeta(val)
    return val == nil or val == "" or val == "N/A" or val == 0 or val == "0"
end

local function _mergeEnrichedMetadata(book, payload)
    if type(book) ~= "table" or type(payload) ~= "table" then
        return book
    end
    local m = payload.metadata
    if type(m) ~= "table" then
        return book
    end

    if not _cleanPages(book.pages) and _cleanPages(m.pages) then
        book.pages = tonumber(_cleanPages(m.pages))
        book.pages_estimated = m.pages_estimated and true or false
    end

    local fillable = {
        "description", "publisher", "year", "isbn", "series",
        "rating", "cover", "language", "lang", "ratings_count",
    }
    for _, key in ipairs(fillable) do
        if _isBlankMeta(book[key]) and not _isBlankMeta(m[key]) then
            book[key] = m[key]
        end
    end
    if (type(book.subjects) ~= "table" or #book.subjects == 0)
        and type(m.subjects) == "table" and #m.subjects > 0 then
        book.subjects = m.subjects
    end

    book._enriched = true
    if type(payload.sources) == "table" then
        book._metadata_sources = payload.sources
    elseif type(m.metadata_sources) == "table" then
        book._metadata_sources = m.metadata_sources
    end
    book._metadata_cached = payload.cached and true or false
    return book
end

local function _formatAuthorForDisplay(raw_author)
    if type(raw_author) ~= "string" then
        return ""
    end
    local cleaned = util.htmlEntitiesToUtf8(raw_author)
    cleaned = cleaned:gsub("%s*%([^)]*%)", function(paren)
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
    cleaned = cleaned:gsub("%s*;%s*,%s*", "; "):gsub("%s*,%s*;%s*", "; ")

    local authors = {}
    local seen = {}
    for tok in string.gmatch(cleaned, "[^;]+") do
        local a = tok:gsub("%s+", " "):match("^%s*[,;%s]*(.-)[,;%s]*$") or ""
        if a ~= "" and a:lower() ~= "unknown author" then
            local last, first = a:match("^([^,]+),%s*([^,]+)$")
            if last and first and not last:find("%d") then
                a = first .. " " .. last
            end
            local al = a:lower()
            if not seen[al] then
                seen[al] = true
                table.insert(authors, a)
            end
        end
    end

    if #authors == 0 then
        return T("Unknown Author")
    end
    local out
    if #authors > 2 then
        out = string.format("%s, %s (+%d)", authors[1], authors[2], #authors - 2)
    else
        out = table.concat(authors, ", ")
    end
    if #out > 48 then
        out = out:sub(1, 45) .. "..."
    end
    return out
end

local function _formatLanguageForDisplay(raw_lang)
    if type(raw_lang) ~= "string" or raw_lang == "" or raw_lang == "N/A" then
        return ""
    end
    local parts = {}
    local seen = {}
    for tok in string.gmatch(raw_lang, "[^;,]+") do
        local t = tok:gsub("%s+", " "):match("^%s*(.-)%s*$")
        local tl = t:lower()
        if t ~= "" and tl ~= "undetermined" and tl ~= "unknown" and tl ~= "n/a" and not seen[tl] then
            seen[tl] = true
            table.insert(parts, t)
        end
    end
    return table.concat(parts, ", ")
end

local function _formatBookMenuFields(book_data)
    local title_for_html = (type(book_data.title) == "string" and book_data.title) or T("Unknown Title")
    local title = util.htmlEntitiesToUtf8(title_for_html):gsub("<[^>]+>", ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
    if title == "" then
        title = T("Unknown Title")
    end

    local line2_parts = {}
    local author_disp = _formatAuthorForDisplay(book_data.author)
    if author_disp ~= "" then
        table.insert(line2_parts, author_disp)
    end
    if book_data.year and book_data.year ~= "N/A" and tostring(book_data.year) ~= "0" and tostring(book_data.year) ~= "" then
        table.insert(line2_parts, tostring(book_data.year))
    end
    local lang_disp = _formatLanguageForDisplay(book_data.language or book_data.lang)
    if lang_disp ~= "" then
        table.insert(line2_parts, lang_disp)
    end

    local line2 = table.concat(line2_parts, " \u{00B7} ")
    local combined_text = (line2 ~= "") and (title .. "\n" .. line2) or title

    local right_parts = {}
    local selected_extensions = Config.getSearchExtensions()
    if book_data.format and book_data.format ~= "N/A" and book_data.format ~= "" then
        if #selected_extensions ~= 1 then
            table.insert(right_parts, tostring(book_data.format):upper())
        end
    end
    if book_data.size and book_data.size ~= "N/A" and book_data.size ~= "" then
        table.insert(right_parts, tostring(book_data.size))
    end
    local pages_str = _cleanPages(book_data.pages)
    if pages_str then
        local prefix = book_data.pages_estimated and "~" or ""
        table.insert(right_parts, prefix .. pages_str .. " " .. T("p."))
    end
    if book_data.rating and book_data.rating ~= "N/A" and book_data.rating ~= "" then
        table.insert(right_parts, tostring(book_data.rating))
    end
    local short_source_labels = {
        welib = "WeLib",
        gutenberg = "Gutenberg",
        archive = "Archive",
        annas = "Anna",
    }
    if type(book_data.source) == "string" then
        local src_badge = short_source_labels[book_data.source:lower()]
        if src_badge then
            table.insert(right_parts, src_badge)
        end
    end

    return combined_text, table.concat(right_parts, " \u{00B7} ")
end

function Ui.createBookMenuItem(book_data, parent_annas_instance)
    local combined_text, mandatory_text = _formatBookMenuFields(book_data)

    local menu_item
    menu_item = {
        text = combined_text,
        mandatory = mandatory_text,
        mandatory_dim = true,
        callback = function()
            Ui.openBookDetails(parent_annas_instance, book_data, menu_item)
        end,
        keep_menu_open = true,
        original_book_data_ref = book_data,
    }
    return menu_item
end

function Ui.openBookDetails(parent_annas, book_data, menu_item_ref)
    if not book_data then
        return
    end
    local has_endpoint = Scraper and Scraper.getOrdpresseConfig and Scraper.getOrdpresseConfig() ~= nil
    if book_data._enriched or book_data.enriched or not has_endpoint or type(enrich_book) ~= "function" then
        Ui.showBookDetails(parent_annas, book_data)
        return
    end

    local loading_msg = Ui.showLoadingMessage(T("Fetching book metadata..."))
    local task = function()
        return enrich_book(book_data, false)
    end
    local on_success = function(payload)
        Ui.closeMessage(loading_msg)
        if type(payload) == "table" and payload.status == "ok" then
            _mergeEnrichedMetadata(book_data, payload)
            if menu_item_ref and parent_annas and parent_annas.active_results_menu then
                local updated_item = Ui.createBookMenuItem(book_data, parent_annas)
                menu_item_ref.text = updated_item.text
                menu_item_ref.mandatory = updated_item.mandatory
                if parent_annas.active_results_menu.updateItems then
                    parent_annas.active_results_menu:updateItems(nil, true)
                end
            end
        end
        Ui.showBookDetails(parent_annas, book_data)
    end
    local on_error = function()
        Ui.closeMessage(loading_msg)
        Ui.showBookDetails(parent_annas, book_data)
    end
    AsyncHelper.run(task, on_success, on_error, loading_msg)
end

function Ui.createSearchResultsMenu(parent_ui_ref, query_string, initial_menu_items, on_goto_page_handler)
    local search_order_name = Config.getSearchOrderName()
    local menu = Menu:new{
        title = _colon_concat(T("Search Results"), query_string),
        subtitle = string.format("%s: %s", T("Sort by"), search_order_name),
        item_table = initial_menu_items,
        parent = parent_ui_ref,
        items_per_page = 8,
        show_captions = true,
        onGotoPage = on_goto_page_handler,
        is_popout = false,
        is_borderless = true,
        title_bar_fm_style = true,
        multilines_forced = true,
        multilines_show_more_text = true
    }
    _showAndTrackDialog(menu)
    return menu
end

function Ui.appendSearchResultsToMenu(menu_instance, new_menu_items)
    if not menu_instance or not menu_instance.item_table then return end
    for _, item_data in ipairs(new_menu_items) do
        table.insert(menu_instance.item_table, item_data)
    end
    menu_instance:switchItemTable(menu_instance.title, menu_instance.item_table, -1, nil, menu_instance.subtitle)
end

function Ui.showBookDetails(parent_annas, book, clear_cache_callback)
    local details_menu_items = {}
    local details_menu

    local is_cache = (type(clear_cache_callback) == "function")
    local title_text_for_html = (type(book.title) == "string" and book.title) or ""
    local full_title = util.htmlEntitiesToUtf8(title_text_for_html)
    table.insert(details_menu_items, {
        text = _colon_concat(T("Title"), full_title),
        mandatory = "\u{25B7}",
        callback = function()
            if book.description and book.description ~= "" then
                local desc_for_html = (type(book.description) == "string" and book.description) or ""
                local full_description = util.htmlEntitiesToUtf8(util.trim(desc_for_html))
                full_description = string.gsub(full_description, "<[Bb][Rr]%s*/?>", "\n")
                full_description = string.gsub(full_description, "</[Pp]>", "\n\n")
                full_description = string.gsub(full_description, "<[^>]+>", "")
                full_description = string.gsub(full_description, "(\n\r?%s*){2,}", "\n\n")
                Ui.showFullTextDialog(T("Description"), full_description)
            else
                Ui.showSimpleMessageDialog(T("Full Title"), full_title)
            end
        end,
    })

    local author_text_for_html = (type(book.author) == "string" and book.author) or ""
    local full_author = util.htmlEntitiesToUtf8(author_text_for_html)
    table.insert(details_menu_items, {
        text = string.format("%s: %s", T("Author"), full_author),
        mandatory = "\u{25B7}",
        callback = function()
            Ui.showSearchDialog(parent_annas, full_author)
        end,
    })

    -- Ensure book.download is populated if we have an md5
    local can_download = (book.download and book.download ~= "") or (book.md5 and book.md5 ~= "")
    if can_download and (not book.download or book.download == "") then
        book.download = "lgli"
    end

    -- Explicit, prominent download button at the top of details menu
    if can_download then
        local fmt_str = (book.format and book.format ~= "N/A" and book.format ~= "") and book.format:upper() or "EPUB"
        local size_str = (book.size and book.size ~= "N/A" and book.size ~= "") and (" - " .. book.size) or ""
        table.insert(details_menu_items, {
            text = string.format("[+] %s (%s%s)", T("Download Book"), fmt_str, size_str),
            mandatory = "\u{25B7}",
            callback = function()
                parent_annas:downloadBook(book)
            end,
        })
        if Scraper.getOrdpresseEndpoint and Scraper.getOrdpresseEndpoint() then
            table.insert(details_menu_items, {
                text = "[Q] " .. T("Queue on Server (OPDS)"),
                mandatory = "\u{25B7}",
                callback = function()
                    parent_annas:queueBookOnServer(book)
                end,
            })
        end
    end

    if ((book.cover and book.cover ~= "") or (book.isbn and book.isbn ~= "")) and (book.hash or book.md5 or book.isbn) then
        table.insert(details_menu_items, {
            text = string.format("%s %s", T("Cover"), T("(tap to view)")),
            mandatory = "\u{25B7}",
            callback = function()
                parent_annas:downloadAndShowCover(book)
            end})
    end

    if type(book.description) == "string" and util.trim(book.description) ~= "" then
        local clean_desc = util.htmlEntitiesToUtf8(util.trim(book.description))
        clean_desc = string.gsub(clean_desc, "<[Bb][Rr]%s*/?>", "\n")
        clean_desc = string.gsub(clean_desc, "</[Pp]>", "\n\n")
        clean_desc = string.gsub(clean_desc, "<[^>]+>", "")
        clean_desc = string.gsub(clean_desc, "(\n\r?%s*){2,}", "\n\n")
        local flat_preview = clean_desc:gsub("%s+", " ")
        if #flat_preview > 72 then
            flat_preview = flat_preview:sub(1, 69) .. "..."
        end
        table.insert(details_menu_items, {
            text = _colon_concat(T("Description"), flat_preview),
            mandatory = "\u{25B7}",
            callback = function()
                Ui.showFullTextDialog(T("Description"), clean_desc)
            end,
        })
    end

    if book.year and book.year ~= "N/A" and tostring(book.year) ~= "0" and book.year ~= "" then
        table.insert(details_menu_items, { text = _colon_concat(T("Year"), book.year), enabled = false })
    end
    local lang_val = book.language or book.lang
    if lang_val and lang_val ~= "N/A" and lang_val ~= "" then
        table.insert(details_menu_items, { text = _colon_concat(T("Language"), lang_val), enabled = false })
    end

    if book.format and book.format ~= "N/A" then
        if can_download then
            table.insert(details_menu_items, {
                text = string.format(T("Format: %s (tap to download)"), book.format),
                mandatory = "\u{25B7}",
                callback = function()
                    parent_annas:downloadBook(book)
                end,
            })
        else
            table.insert(details_menu_items, { text = string.format(T("Format: %s (Download source unavailable)"), book.format), enabled = false })
        end
    elseif can_download then
        table.insert(details_menu_items, {
            text = T("Download Book (Unknown Format)"),
            mandatory = "\u{25B7}",
            callback = function()
                parent_annas:downloadBook(book)
            end,
        })
    end

    if book.size and book.size ~= "N/A" then table.insert(details_menu_items, { text = _colon_concat(T("Size"), book.size), enabled = false }) end
    if book.rating and book.rating ~= "N/A" and book.rating ~= "" then table.insert(details_menu_items, { text = _colon_concat(T("Rating"), book.rating), enabled = false }) end
    if book.publisher and book.publisher ~= "" then
        local publisher_for_html = (type(book.publisher) == "string" and book.publisher) or ""
        table.insert(details_menu_items, { text = _colon_concat(T("Publisher"), util.htmlEntitiesToUtf8(publisher_for_html)), enabled = false })
    end
    if book.series and book.series ~= "" then
        local series_for_html = (type(book.series) == "string" and book.series) or ""
        table.insert(details_menu_items, { text = _colon_concat(T("Series"), util.htmlEntitiesToUtf8(series_for_html)), enabled = false })
    end
    local pages_val = _cleanPages(book.pages)
    if pages_val then
        local pages_display = book.pages_estimated
            and string.format("~%s (%s)", pages_val, T("catalog"))
            or pages_val
        table.insert(details_menu_items, { text = _colon_concat(T("Pages"), pages_display), enabled = false })
    end
    if book.isbn and book.isbn ~= "" then
        table.insert(details_menu_items, { text = _colon_concat(T("ISBN"), tostring(book.isbn)), enabled = false })
    end
    if type(book.subjects) == "table" and #book.subjects > 0 then
        table.insert(details_menu_items, { text = _colon_concat(T("Subjects"), table.concat(book.subjects, ", ")), enabled = false })
    end
    local source_labels = {
        libgen = "LibGen",
        welib = "WeLib",
        gutenberg = "Project Gutenberg",
        archive = "Internet Archive",
        annas = "Anna's Archive",
    }
    if type(book.source) == "string" and book.source ~= "" then
        local src_label = source_labels[book.source:lower()] or book.source
        table.insert(details_menu_items, { text = _colon_concat(T("Source"), src_label), enabled = false })
    end
    local meta_sources = book._metadata_sources or book.metadata_sources
    if type(meta_sources) == "table" and #meta_sources > 0 then
        table.insert(details_menu_items, { text = _colon_concat(T("Metadata"), table.concat(meta_sources, ", ")), enabled = false })
    end

    table.insert(details_menu_items, { text = "---" })

    local has_endpoint = Scraper and Scraper.getOrdpresseConfig and Scraper.getOrdpresseConfig() ~= nil
    if has_endpoint and type(enrich_book) == "function" then
        table.insert(details_menu_items, {
            text = T("Refresh Metadata"),
            mandatory = "\u{25B7}",
            callback = function()
                if details_menu then UIManager:close(details_menu) end
                local loading_msg = Ui.showLoadingMessage(T("Refreshing book metadata..."))
                AsyncHelper.run(
                    function() return enrich_book(book, true) end,
                    function(payload)
                        Ui.closeMessage(loading_msg)
                        if type(payload) == "table" and payload.status == "ok" then
                            _mergeEnrichedMetadata(book, payload)
                        end
                        Ui.showBookDetails(parent_annas, book, clear_cache_callback)
                    end,
                    function()
                        Ui.closeMessage(loading_msg)
                        Ui.showBookDetails(parent_annas, book, clear_cache_callback)
                    end,
                    loading_msg
                )
            end,
        })
    end

    table.insert(details_menu_items, {
        text = T("Back"),
        mandatory = "\u{21A9}",
        callback = function()
            if details_menu then UIManager:close(details_menu) end
        end,
    })

    details_menu = Menu:new{
        title = T("Book Details"),
        subtitle = is_cache and "\u{F1C0}",
        title_bar_left_icon = is_cache and "cre.render.reload",
        item_table = details_menu_items,
        parent = parent_annas.ui,
        show_captions = true,
        multilines_show_more_text = true
    }
    function details_menu:onLeftButtonTap()
        if is_cache then
            UIManager:close(self)
            clear_cache_callback()
        end
    end

    _showAndTrackDialog(details_menu)
end

function Ui.confirmDownload(filename, ok_callback)
    if _plugin_instance and _plugin_instance.dialog_manager then
        _plugin_instance.dialog_manager:showConfirmDialog({
            text = string.format(T("Download \"%s\"?"), filename),
            ok_text = T("Download"),
            ok_callback = ok_callback,
            cancel_text = T("Cancel")
        })
    else
        local dialog = ConfirmBox:new{
            text = string.format(T("Download \"%s\"?"), filename),
            ok_text = T("Download"),
            ok_callback = ok_callback,
            cancel_text = T("Cancel")
        }
        UIManager:show(dialog)
    end
end

function Ui.confirmOpenBook(filename, has_wifi_toggle, default_turn_off_wifi, ok_open_callback, cancel_callback)
    local turn_off_wifi = default_turn_off_wifi

    local function showDialog()
        local full_text = string.format(T("\"%s\" downloaded successfully. Open it now?"), filename)

        local dialog
        local other_buttons = nil

        if has_wifi_toggle then
            other_buttons = {{
                {
                    text = turn_off_wifi and ("☑ " .. T("Turn off Wi-Fi after closing this dialog")) or ("☐ " .. T("Turn off Wi-Fi after closing this dialog")),
                    callback = function()
                        turn_off_wifi = not turn_off_wifi
                        Config.setTurnOffWifiAfterDownload(turn_off_wifi)
                        UIManager:close(dialog)
                        showDialog()
                    end,
                },
            }}
        end

        dialog = ConfirmBox:new{
            text = full_text,
            ok_text = T("Open book"),
            ok_callback = function()
                ok_open_callback(turn_off_wifi)
            end,
            cancel_text = T("Close"),
            cancel_callback = function()
                cancel_callback(turn_off_wifi)
            end,
            other_buttons = other_buttons,
            other_buttons_first = true,
        }

        _showAndTrackDialog(dialog)
    end

    showDialog()
end



function Ui.createSingleBookMenu(ui_self, title, menu_items)
    local menu = Menu:new{
        title = title or T("Book Details"),
        show_parent_menu = true,
        parent_menu_text = T("Back"),
        item_table = menu_items,
        parent = ui_self.view,
        items_per_page = 10,
        show_captions = true,
    }
    _showAndTrackDialog(menu)
    return menu
end

function Ui.showSearchErrorDialog(err_msg, query, user_session, selected_languages, selected_extensions, selected_order, current_page, loading_msg_to_close, original_on_success, original_on_error)
    local retry_callback = function()
        local new_loading_msg = Ui.showLoadingMessage(T("Retrying search for \"") .. query .. "\"...")
        local retry_task = function()
            return Api.search(query, user_session.user_id, user_session.user_key, selected_languages, selected_extensions, selected_order, current_page)
        end
        AsyncHelper.run(retry_task, original_on_success, function(new_err_msg)
            Ui.showSearchErrorDialog(new_err_msg, query, user_session, selected_languages, selected_extensions, selected_order, current_page, new_loading_msg, original_on_success, original_on_error)
        end, new_loading_msg)
    end
    
    local cancel_callback = function(err)
        original_on_error(err)
    end
    
    Ui.showRetryErrorDialog(err_msg, T("Search"), retry_callback, cancel_callback, loading_msg_to_close)
end

function Ui.showRetryErrorDialog(err_msg, operation_name, retry_callback, cancel_callback, loading_msg_to_close)
    local error_string = tostring(err_msg)
    

    local is_http_400 = string.match(error_string, "HTTP Error: 400")
    local is_timeout = string.find(error_string, T("Request timed out")) or 
                      string.find(error_string, "timeout") or 
                      string.find(error_string, "timed out") or
                      string.find(error_string, "sink timeout")
    local is_network_error = string.find(error_string, T("Network connection error")) or
                            string.find(error_string, T("Network request failed"))
    
    if is_http_400 or is_timeout or is_network_error then
        local retry_message
        if is_timeout then
            -- Get timeout info to show to user
            local timeout_info = ""
            local operation_lower = string.lower(tostring(operation_name))
            if string.find(operation_lower, "search") then
                local search_timeout = Config.getSearchTimeout()
                timeout_info = string.format(" (%ds)", search_timeout[1])
            elseif string.find(operation_lower, "login") then
                local login_timeout = Config.getLoginTimeout()
                timeout_info = string.format(" (%ds)", login_timeout[1])
            elseif string.find(operation_lower, "recommend") then
                local rec_timeout = Config.getRecommendedTimeout()
                timeout_info = string.format(" (%ds)", rec_timeout[1])
            elseif string.find(operation_lower, "popular") then
                local pop_timeout = Config.getPopularTimeout()
                timeout_info = string.format(" (%ds)", pop_timeout[1])
            elseif string.find(operation_lower, "cover") then
                local cover_timeout = Config.getCoverTimeout()
                timeout_info = string.format(" (%ds)", cover_timeout[1])
            elseif string.find(operation_lower, "download") then
                local download_timeout = Config.getDownloadTimeout()
                timeout_info = string.format(" (%ds)", download_timeout[1])
            elseif string.find(operation_lower, "book") or string.find(operation_lower, "details") then
                local book_timeout = Config.getBookDetailsTimeout()
                timeout_info = string.format(" (%ds)", book_timeout[1])
            end
            retry_message = string.format(T("%s failed due to a timeout%s. Would you like to retry?"), operation_name, timeout_info)
        elseif is_network_error then
            retry_message = string.format(T("%s failed due to a network error. Would you like to retry?"), operation_name)
        else
            retry_message = string.format(T("%s failed due to a temporary issue. Would you like to retry?"), operation_name)
        end
        
        if _plugin_instance and _plugin_instance.dialog_manager then
            _plugin_instance.dialog_manager:showConfirmDialog({
                text = retry_message,
                ok_text = T("Retry"),
                cancel_text = T("Cancel"),
                ok_callback = function()
                    if loading_msg_to_close then
                        Ui.closeMessage(loading_msg_to_close)
                    end
                    retry_callback()
                end,
                cancel_callback = function()
                    if loading_msg_to_close then
                        Ui.closeMessage(loading_msg_to_close)
                    end
                    cancel_callback(err_msg)
                end
            })
        else
            if loading_msg_to_close then
                Ui.closeMessage(loading_msg_to_close)
            end
            Ui.showErrorMessage(error_string)
            cancel_callback(err_msg)
        end
    else
        if loading_msg_to_close then
            Ui.closeMessage(loading_msg_to_close)
        end
        Ui.showErrorMessage(error_string)
        cancel_callback(err_msg)
    end
end

function Ui.showTimeoutConfigDialog(parent_ui, timeout_name, timeout_key, getter_func, setter_func, refresh_parent_callback)
    local current_timeout = getter_func()
    local block_timeout = current_timeout[1]
    local total_timeout = current_timeout[2]
    
    local dialog_items = {}
    local dialog_menu
    
    local function refreshDialog()
        local updated_timeout = getter_func()
        block_timeout = updated_timeout[1]
        total_timeout = updated_timeout[2]
        
        dialog_items[1].text = string.format(T("Block timeout: %s seconds"), tostring(block_timeout))
        dialog_items[2].text = string.format(T("Total timeout: %s"), total_timeout == -1 and T("infinite") or (tostring(total_timeout) .. " " .. T("seconds")))
        
        if dialog_menu then
            dialog_menu.subtitle = Config.formatTimeoutForDisplay(updated_timeout)
            dialog_menu:switchItemTable(dialog_menu.title, dialog_items, -1, nil, dialog_menu.subtitle)
        end
    end
    
    table.insert(dialog_items, {
        text = string.format(T("Block timeout: %s seconds"), tostring(block_timeout)),
        mandatory = "\u{25B7}",
        callback = function()
            Ui.showGenericInputDialog(
                string.format(T("Set %s block timeout (seconds)"), timeout_name),
                nil,
                tostring(block_timeout),
                false,
                function(input_text)
                    local new_block_timeout = tonumber(input_text)
                    if new_block_timeout and new_block_timeout >= 1 then
                        setter_func(new_block_timeout, total_timeout)
                        refreshDialog()
                        return true
                    else
                        Ui.showErrorMessage(T("Please enter a valid number (minimum 1 second)"))
                        return false
                    end
                end
            )
        end
    })
    
    table.insert(dialog_items, {
        text = string.format(T("Total timeout: %s"), total_timeout == -1 and T("infinite") or (tostring(total_timeout) .. " " .. T("seconds"))),
        mandatory = "\u{25B7}",
        callback = function()
            Ui.showGenericInputDialog(
                string.format(T("Set %s total timeout (seconds, -1 for infinite)"), timeout_name),
                nil,
                tostring(total_timeout),
                false,
                function(input_text)
                    local new_total_timeout = tonumber(input_text)
                    if new_total_timeout and (new_total_timeout >= 1 or new_total_timeout == -1) then
                        setter_func(block_timeout, new_total_timeout)
                        refreshDialog()
                        return true
                    else
                        Ui.showErrorMessage(T("Please enter a valid number (minimum 1 second or -1 for infinite)"))
                        return false
                    end
                end
            )
        end
    })
    
    table.insert(dialog_items, {
        text = "---"
    })
    
    table.insert(dialog_items, {
        text = T("Reset to defaults"),
        mandatory = "\u{1F5D8}",
        callback = function()
            if _plugin_instance and _plugin_instance.dialog_manager then
                _plugin_instance.dialog_manager:showConfirmDialog({
                    text = string.format(T("Reset %s timeouts to default values?"), timeout_name),
                    ok_text = T("Reset"),
                    cancel_text = T("Cancel"),
                    ok_callback = function()
                        Config.deleteSetting(timeout_key)
                        refreshDialog()
                        Ui.showInfoMessage(T("Timeout settings reset to defaults"))
                    end
                })
            end
        end
    })
    

    
    dialog_menu = Menu:new{
        title = string.format(T("%s Timeout Settings"), timeout_name),
        subtitle = Config.formatTimeoutForDisplay(current_timeout),
        item_table = dialog_items,
        parent = parent_ui,
        show_captions = true,
    }
    
    local original_onClose = dialog_menu.onClose
    dialog_menu.onClose = function(self)
        if original_onClose then
            original_onClose(self)
        end
        _closeAndUntrackDialog(self)
        if refresh_parent_callback then
            refresh_parent_callback()
        end
    end
    
    _showAndTrackDialog(dialog_menu)
end

function Ui.showAllTimeoutConfigDialog(parent_ui)
    local timeout_items = {}
    local main_menu
    
    local function refreshMainDialog()
        if main_menu then
            main_menu:updateItems(nil, true)
        end
    end
    
    timeout_items = {
        {
            text = T("Login timeouts"),
            mandatory_func = function()
                return Config.formatTimeoutForDisplay(Config.getLoginTimeout())
            end,
            callback = function()
                Ui.showTimeoutConfigDialog(parent_ui, T("Login"), Config.SETTINGS_TIMEOUT_LOGIN_KEY, 
                    Config.getLoginTimeout, Config.setLoginTimeout, refreshMainDialog)
            end
        },
        {
            text = T("Search timeouts"),
            mandatory_func = function()
                return Config.formatTimeoutForDisplay(Config.getSearchTimeout())
            end,
            callback = function()
                Ui.showTimeoutConfigDialog(parent_ui, T("Search"), Config.SETTINGS_TIMEOUT_SEARCH_KEY,
                    Config.getSearchTimeout, Config.setSearchTimeout, refreshMainDialog)
            end
        },
        {
            text = T("Book details timeouts"),
            mandatory_func = function()
                return Config.formatTimeoutForDisplay(Config.getBookDetailsTimeout())
            end,
            callback = function()
                Ui.showTimeoutConfigDialog(parent_ui, T("Book details"), Config.SETTINGS_TIMEOUT_BOOK_DETAILS_KEY,
                    Config.getBookDetailsTimeout, Config.setBookDetailsTimeout, refreshMainDialog)
            end
        },

        {
            text = T("Download timeouts"),
            mandatory_func = function()
                return Config.formatTimeoutForDisplay(Config.getDownloadTimeout())
            end,
            callback = function()
                Ui.showTimeoutConfigDialog(parent_ui, T("Download"), Config.SETTINGS_TIMEOUT_DOWNLOAD_KEY,
                    Config.getDownloadTimeout, Config.setDownloadTimeout, refreshMainDialog)
            end
        },
        {
            text = T("Cover download timeouts"),
            mandatory_func = function()
                return Config.formatTimeoutForDisplay(Config.getCoverTimeout())
            end,
            callback = function()
                Ui.showTimeoutConfigDialog(parent_ui, T("Cover download"), Config.SETTINGS_TIMEOUT_COVER_KEY,
                    Config.getCoverTimeout, Config.setCoverTimeout, refreshMainDialog)
            end
        },
        {
            text = "---"
        },
        {
            text = T("Reset all timeouts to defaults"),
            callback = function()
                if _plugin_instance and _plugin_instance.dialog_manager then
                    _plugin_instance.dialog_manager:showConfirmDialog({
                        text = T("Reset all timeout settings to default values?"),
                        ok_text = T("Reset All"),
                        cancel_text = T("Cancel"),
                        ok_callback = function()
                            Config.deleteSetting(Config.SETTINGS_TIMEOUT_LOGIN_KEY)
                            Config.deleteSetting(Config.SETTINGS_TIMEOUT_SEARCH_KEY)
                            Config.deleteSetting(Config.SETTINGS_TIMEOUT_BOOK_DETAILS_KEY)
                            Config.deleteSetting(Config.SETTINGS_TIMEOUT_RECOMMENDED_KEY)
                            Config.deleteSetting(Config.SETTINGS_TIMEOUT_POPULAR_KEY)
                            Config.deleteSetting(Config.SETTINGS_TIMEOUT_DOWNLOAD_KEY)
                            Config.deleteSetting(Config.SETTINGS_TIMEOUT_COVER_KEY)
                            Ui.showInfoMessage(T("All timeout settings reset to defaults"))
                            refreshMainDialog()
                        end
                    })
                end
            end
        }
    }
    
    main_menu = Menu:new{
        title = T("Timeout Settings"),
        item_table = timeout_items,
        parent = parent_ui,
        show_captions = true,
    }
    _showAndTrackDialog(main_menu)
end

return Ui
