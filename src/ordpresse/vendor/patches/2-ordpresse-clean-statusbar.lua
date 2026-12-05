-- @name Ordpresse Typografisk Bundlinje
-- @version 1.6.0
-- @description Roligere typografisk separator ( · ) og renere layout i KOReaders statuslinje.

local ok, ReaderFooter = pcall(require, "apps/reader/modules/readerfooter")
if ok and ReaderFooter then
    local orig_init = ReaderFooter.init
    ReaderFooter.init = function(self, ...)
        orig_init(self, ...)
        if self.settings then
            -- Lav en overfladisk kopi så brugerens persistente G_reader_settings-tabel ikke muteres in-place
            local patched = {}
            for k, v in pairs(self.settings) do
                patched[k] = v
            end
            patched.items_separator = "   ·   "
            patched.progress_style_thin = true
            self.settings = patched
        end
    end
end
