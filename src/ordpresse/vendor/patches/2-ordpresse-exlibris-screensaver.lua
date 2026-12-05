-- @name Ordpresse Ex Libris Pausedisplay
-- @version 1.6.0
-- @description Viser et typografisk Ex Libris-kort med bogtitel og læseprocent på pauseskærmen.

local UIManager = require("ui/uimanager")
local Blitbuffer = require("ffi/blitbuffer")
local CenterContainer = require("ui/widget/container/centercontainer")
local Font = require("ui/font")
local FrameContainer = require("ui/widget/container/framecontainer")
local OverlapGroup = require("ui/widget/overlapgroup")
local Screensaver = require("ui/screensaver")
local Screen = require("device").screen
local TextWidget = require("ui/widget/textwidget")
local VerticalGroup = require("ui/widget/verticalgroup")
local VerticalSpan = require("ui/widget/verticalspan")

local ok_bot, BottomContainer = pcall(require, "ui/widget/container/bottomcontainer")
local ok_tbw, TextBoxWidget = pcall(require, "ui/widget/textboxwidget")

local orig_show = Screensaver.show
Screensaver.show = function(self, ...)
    orig_show(self, ...)
    if not self.ui or not self.ui.document or not self.screensaver_widget then
        return
    end
    if self.screensaver_widget._ordpresse_exlibris then
        return
    end

    local props = self.ui.doc_props or {}
    local title = props.display_title or props.title or "Ukendt bog"
    local author = props.authors or ""
    local pct = self.ui.rolling and math.floor((self.ui.rolling:getLastPercent() or 0) * 100) or nil
    local pct_str = pct and string.format("Læst: %d %%", pct) or "I gang"
    local max_w = math.floor(Screen:getWidth() * 0.78)

    local title_widget
    if ok_tbw and TextBoxWidget then
        title_widget = TextBoxWidget:new{
            text = title,
            face = Font:getFace("cfont", 20),
            width = max_w,
            alignment = "center",
        }
    else
        title_widget = TextWidget:new{
            text = title,
            face = Font:getFace("cfont", 20),
            max_width = max_w,
        }
    end

    local card = FrameContainer:new{
        background = Blitbuffer.COLOR_WHITE,
        bordersize = Screen:scaleBySize(2),
        color = Blitbuffer.COLOR_BLACK,
        padding = Screen:scaleBySize(14),
        margin = Screen:scaleBySize(20),
        VerticalGroup:new{
            align = "center",
            TextWidget:new{
                text = "— EX LIBRIS · ORDPRESSE —",
                face = Font:getFace("scfont", 14),
            },
            VerticalSpan:new{ width = Screen:scaleBySize(6) },
            title_widget,
            TextWidget:new{
                text = author ~= "" and (author .. "  ·  " .. pct_str) or pct_str,
                face = Font:getFace("cfont", 16),
            },
        },
    }

    local orig_widget = self.screensaver_widget
    pcall(function() UIManager:close(orig_widget) end)

    local CardContainer = (ok_bot and BottomContainer) or CenterContainer
    self.screensaver_widget = OverlapGroup:new{
        dimen = Screen:getSize(),
        orig_widget,
        CardContainer:new{
            dimen = Screen:getSize(),
            card,
        },
    }
    self.screensaver_widget._ordpresse_exlibris = true
    pcall(function() UIManager:show(self.screensaver_widget) end)
end
