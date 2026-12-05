local function download_update(sha)
    return {
        err = 1,
        msg = "Updates for Ordpresse edition are managed through Ordpresse Butik.",
    }
end

local function check_version(plugin_path)
    return {
        err = 2,
        msg = "Ordpresse edition: use Ordpresse Butik to check for updates.",
    }
end

if ... == nil then
    local result = check_version('.')
    print(result)
end

return {
    download_update = download_update,
    check_version = check_version,
}