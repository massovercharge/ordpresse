"""Tests for the 5-domain Bogtryk & Bogbind Web UI, mobile bottom nav, legacy aliases, and PWA assets."""

import json as py_json
import re
import shutil
import subprocess

import pytest
from starlette.testclient import TestClient

from ordpresse.web.app import app
from ordpresse.web.state import STATIC_ASSET_VERSION


@pytest.fixture
def auth_client():
    client = TestClient(app)
    from ordpresse.web.auth import create_session_token
    token = create_session_token()
    client.cookies.set("ordpresse_session", token)
    return client


def test_index_page_contains_five_domains_and_subtabs(auth_client):
    """Verify index.html renders 5 primary domains, mobile bottom nav, PWA meta, and proper section placement."""
    resp = auth_client.get("/")
    assert resp.status_code == 200
    html = resp.text

    expected_tabs = {
        "tab-discovery",
        "tab-search",
        "tab-archive",
        "tab-dictionary",
        "tab-admin",
    }

    # Desktop + mobile bottom nav buttons must expose exactly the 5 primary domains
    targets = set(re.findall(r'data-target="([^"]+)"', html))
    assert targets == expected_tabs
    assert html.count('class="bottom-tab-btn') == 5

    # Default start page is Opdag (discovery domain)
    assert 'data-domain="discovery"' in html
    disc_pos = html.index('id="tab-discovery"')
    search_pos = html.index('id="tab-search"')
    archive_pos = html.index('id="tab-archive"')
    dict_pos = html.index('id="tab-dictionary"')
    admin_pos = html.index('id="tab-admin"')
    assert disc_pos < search_pos < archive_pos < dict_pos < admin_pos

    # Section ownership across the 5 domains (no duplicate book search input)
    assert disc_pos < html.index('id="discovery-section"') < search_pos
    assert disc_pos < html.index('id="discovery-taste-admin-section"') < search_pos
    assert search_pos < html.index('id="annas-search-section"') < archive_pos
    assert html.count('id="book-search-input"') == 1
    assert archive_pos < html.index('id="books-archive-section"') < dict_pos
    assert archive_pos < html.index('id="goodreads-sync-section"') < dict_pos
    assert archive_pos < html.index('id="articles-and-udklip-section"') < dict_pos
    assert dict_pos < html.index('id="preview-form"') < admin_pos
    assert dict_pos < html.index('id="build-form"') < admin_pos
    assert admin_pos < html.index('id="goodreads-crosspoint-settings-section"')
    assert admin_pos < html.index('id="disc-config-form"')
    assert admin_pos < html.index('id="koreader-plugin-section"')
    assert admin_pos < html.index('id="plugin-store-section"')

    # Mobile-native & PWA meta tags (must NEVER disable zoom)
    assert 'viewport-fit=cover' in html
    assert 'interactive-widget=resizes-content' in html
    assert 'user-scalable=no' not in html
    assert 'maximum-scale=1' not in html
    assert 'manifest.webmanifest' in html
    assert 'apple-touch-icon.png' in html

    # Tailwind Play CDN script must load BEFORE tailwind.config so config takes effect
    assert html.index('cdn.tailwindcss.com') < html.index('tailwind.config =')

    # Round 2 regression assertions: modal/tooltip hidden safety, archive drawer sync, OPDS api_key, mobile back-nav
    css_resp = auth_client.get("/static/css/custom.css")
    assert css_resp.status_code == 200
    assert ".modal-overlay.hidden" in css_resp.text
    assert ".ord-tooltip-popover.hidden" in css_resp.text
    # iOS layout/overflow regression assertions
    assert "overflow-x: clip;" in css_resp.text
    tray_match = re.search(r'<div[^>]*id="book-jobs-tray"[^>]*>', html)
    assert tray_match and "overflow-hidden" in tray_match.group(0)
    assert 'id="discovery-hunt-pills" class="contents"' in html
    store_resp = auth_client.get("/static/js/store.js")
    assert store_resp.status_code == 200
    assert "break-words ${stageColor}" in store_resp.text
    assert "const isWarn = isDone &&" in store_resp.text
    assert "rate_limited" in store_resp.text
    disc_resp = auth_client.get("/static/js/discovery.js")
    assert disc_resp.status_code == 200
    assert 'maxlength="240"' in disc_resp.text
    assert "_extractApiError" in disc_resp.text
    assert "Gemmer..." in disc_resp.text
    assert "A/B-svar gemt!" in disc_resp.text
    assert 'id="disc-autofetch-enabled"' in html
    assert 'id="disc-autofetch-min-score"' in html
    assert 'id="discovery-autofetch-badge"' in html
    assert 'id="disc-autofetch-run-now-btn"' in html
    assert 'id="disc-autofetch-history-list"' in html
    assert 'id="disc-autofetch-clear-btn"' in html
    assert "toggleArchiveDrawer('upload')" in html
    assert "toggleArchiveDrawer('opds')" in html
    upload_btn_match = re.search(r'<button[^>]*id="btn-toggle-archive-upload"[^>]*>', html)
    assert upload_btn_match and "domain-pill-active" not in upload_btn_match.group(0)
    assert "/opds?api_key=" in html
    assert "Tilbage til anbefalinger" in html

    # Script tags for modular JS must include cache-busting version hash
    for js_file in ("utils.js", "tabs.js", "preview.js", "build.js", "devices.js", "store.js", "discovery.js", "admin.js"):
        assert f"/static/js/{js_file}?v={STATIC_ASSET_VERSION}" in html
    assert f"/static/css/custom.css?v={STATIC_ASSET_VERSION}" in html

    # Static JS responses must instruct browsers to revalidate
    js_resp = auth_client.get("/static/js/tabs.js")
    assert js_resp.status_code == 200
    assert js_resp.headers.get("cache-control") == "no-cache"

    for t in expected_tabs:
        assert f"'{t}'" in js_resp.text


def test_tabs_js_switches_domains_subtabs_and_legacy_aliases_in_node(auth_client):
    """Execute tabs.js in Node with DOM shim to verify domain themes, default tab, sub-tabs, and legacy aliases."""
    if not shutil.which("node"):
        pytest.skip("node not available")

    resp = auth_client.get("/")
    assert resp.status_code == 200
    targets = sorted(set(re.findall(r'data-target="([^"]+)"', resp.text)))

    node_script = r"""
const fs = require('fs');
const targets = JSON.parse(process.argv[1]);
function makeEl(id, attrs = {}, baseCls = []) {
    const cls = new Set(baseCls);
    return {
        id,
        dataset: {},
        getAttribute: (k) => attrs[k] || null,
        setAttribute: (k, v) => { attrs[k] = String(v); },
        addEventListener: () => {},
        classList: {
            add: (...c) => c.forEach(x => cls.add(x)),
            remove: (...c) => c.forEach(x => cls.delete(x)),
            toggle: (c, force) => {
                if (force === true) cls.add(c);
                else if (force === false) cls.delete(c);
                else if (cls.has(c)) cls.delete(c);
                else cls.add(c);
            },
            contains: (c) => cls.has(c),
        },
    };
}
const panels = targets.map(id => makeEl(id, {}, ['tab-panel', 'hidden']));
const buttons = targets.map(t => makeEl('', { 'data-target': t }, ['tab-btn']));
const subPanels = [
    makeEl('', { 'data-subtab-group': 'dictionary', 'data-subtab-panel': 'lookup' }, ['subtab-panel']),
    makeEl('', { 'data-subtab-group': 'dictionary', 'data-subtab-panel': 'build' }, ['subtab-panel', 'hidden']),
    makeEl('', { 'data-subtab-group': 'settings', 'data-subtab-panel': 'integrations' }, ['subtab-panel']),
    makeEl('', { 'data-subtab-group': 'settings', 'data-subtab-panel': 'devices' }, ['subtab-panel', 'hidden']),
    makeEl('', { 'data-subtab-group': 'settings', 'data-subtab-panel': 'plugins' }, ['subtab-panel', 'hidden']),
];
const body = { dataset: {} };
let domReadyCb = null;
global.window = { location: { hash: '' }, addEventListener: () => {}, scrollTo: () => {} };
global.history = { replaceState: () => {} };
global.document = {
    body,
    getElementById: (id) => panels.find(p => p.id === id) || null,
    querySelector: () => null,
    querySelectorAll: (sel) => {
        if (sel === '.tab-panel') return panels;
        if (sel === '.tab-btn, .bottom-tab-btn') return buttons;
        const m = sel.match(/\.subtab-panel\[data-subtab-group="([^"]+)"\]/);
        if (m) return subPanels.filter(p => p.getAttribute('data-subtab-group') === m[1]);
        return [];
    },
    addEventListener: (ev, cb) => { if (ev === 'DOMContentLoaded') domReadyCb = cb; },
};
eval(fs.readFileSync('src/ordpresse/web/static/js/tabs.js', 'utf8'));
if (domReadyCb) domReadyCb();

// Default landing tab must be Opdag (discovery domain)
if (panels.find(p => p.id === 'tab-discovery').classList.contains('hidden')) {
    throw new Error('Default tab should be tab-discovery!');
}
if (body.dataset.domain !== 'discovery') {
    throw new Error('Default data-domain should be discovery, got ' + body.dataset.domain);
}

// Switching to Bibliotek updates data-domain to library
window.switchTab('tab-archive');
if (body.dataset.domain !== 'library') throw new Error('Expected domain=library');
if (panels.find(p => p.id === 'tab-archive').classList.contains('hidden')) throw new Error('tab-archive hidden!');

// Legacy alias tab-build opens Ordbog -> build sub-tab
window.switchTab('tab-build');
if (body.dataset.domain !== 'dictionary') throw new Error('Expected domain=dictionary for tab-build');
if (subPanels.find(p => p.getAttribute('data-subtab-panel') === 'build').classList.contains('hidden')) {
    throw new Error('build sub-tab remained hidden for tab-build alias!');
}

// Legacy alias tab-store opens Opsætning -> plugins sub-tab
window.switchTab('tab-store');
if (body.dataset.domain !== 'settings') throw new Error('Expected domain=settings for tab-store');
if (subPanels.find(p => p.getAttribute('data-subtab-panel') === 'plugins').classList.contains('hidden')) {
    throw new Error('plugins sub-tab remained hidden for tab-store alias!');
}
console.log('TAB_SWITCH_OK');
"""
    proc = subprocess.run(
        ["node", "-e", node_script, py_json.dumps(targets)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "TAB_SWITCH_OK" in proc.stdout


def test_pwa_assets_and_two_zone_security(auth_client):
    """PWA manifest, icons, and /sw.js work on LAN and remain strictly 404 on external Cloudflare requests."""
    for path, expected_ct in (
        ("/static/pwa/manifest.webmanifest", ""),
        ("/static/pwa/icon-192.png", "image/png"),
        ("/static/pwa/icon-512.png", "image/png"),
        ("/static/pwa/apple-touch-icon.png", "image/png"),
        ("/sw.js", "javascript"),
    ):
        r_lan = auth_client.get(path)
        assert r_lan.status_code == 200, f"{path} failed on LAN: {r_lan.status_code}"
        if expected_ct:
            assert expected_ct in r_lan.headers.get("content-type", "")

    manifest = auth_client.get("/static/pwa/manifest.webmanifest").json()
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/#tab-discovery"

    # Layer 1 External Zone MUST return 404 for /sw.js and manifest
    assert auth_client.get("/sw.js", headers={"CF-Connecting-IP": "1.2.3.4"}).status_code == 404
    assert auth_client.get("/static/pwa/manifest.webmanifest", headers={"CF-Connecting-IP": "1.2.3.4"}).status_code == 404


def test_api_stats_endpoint(auth_client):
    """Verify /api/stats returns expected keys."""
    resp = auth_client.get("/api/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert "datasets_sqlite_exists" in data
    assert "cache_sqlite_exists" in data
