"""Tests for restructured Web UI tabs, cache-busting, and JS tab navigation."""

from pathlib import Path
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
    # Simulate authenticated LAN admin session
    from ordpresse.web.auth import create_session_token
    token = create_session_token()
    client.cookies.set("ordpresse_session", token)
    return client


def test_index_page_contains_all_five_tabs(auth_client):
    """Verify that index.html renders all 5 tab panels and buttons."""
    resp = auth_client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Tab navigation buttons
    assert 'data-target="tab-dictionary"' in html
    assert 'data-target="tab-build"' in html
    assert 'data-target="tab-devices"' in html
    assert 'data-target="tab-store"' in html
    assert 'data-target="tab-discovery"' in html
    assert 'data-target="tab-search"' in html
    assert 'data-target="tab-archive"' in html
    assert 'data-target="tab-admin"' in html

    # Tab panels
    assert 'id="tab-dictionary"' in html
    assert 'id="tab-build"' in html
    assert 'id="tab-devices"' in html
    assert 'id="tab-store"' in html
    assert 'id="tab-discovery"' in html
    assert 'id="tab-search"' in html
    assert 'id="tab-archive"' in html
    assert 'id="tab-admin"' in html

    # Ensure sections live in their dedicated tabs (and no duplicate search inputs)
    store_pos = html.index('id="tab-store"')
    discovery_pos = html.index('id="tab-discovery"')
    search_pos = html.index('id="tab-search"')
    archive_pos = html.index('id="tab-archive"')
    admin_pos = html.index('id="tab-admin"')
    assert store_pos < html.index('id="plugin-store-section"') < discovery_pos
    assert discovery_pos < html.index('id="discovery-section"') < search_pos
    assert search_pos < html.index('id="annas-search-section"') < archive_pos
    assert html.count('id="book-search-input"') == 1
    assert archive_pos < html.index('id="books-archive-section"') < admin_pos
    assert archive_pos < html.index('id="goodreads-sync-section"') < admin_pos
    assert admin_pos < html.index('id="goodreads-crosspoint-settings-section"')
    assert admin_pos < html.index('id="discovery-taste-admin-section"')

    # Script tags for modular JS must include cache-busting version hash
    for js_file in ("utils.js", "tabs.js", "preview.js", "build.js", "devices.js", "store.js", "discovery.js", "admin.js"):
        assert f"/static/js/{js_file}?v={STATIC_ASSET_VERSION}" in html
    assert f"/static/css/custom.css?v={STATIC_ASSET_VERSION}" in html

    # Static JS responses must instruct browsers to revalidate
    js_resp = auth_client.get("/static/js/tabs.js")
    assert js_resp.status_code == 200
    assert js_resp.headers.get("cache-control") == "no-cache"

    # Parity check: every tab button target in HTML must exist in tabs.js VALID_TABS
    targets = re.findall(r'data-target="([^"]+)"', html)
    assert set(targets) == {
        "tab-dictionary",
        "tab-build",
        "tab-devices",
        "tab-store",
        "tab-discovery",
        "tab-search",
        "tab-archive",
        "tab-admin",
    }
    for t in targets:
        assert f"'{t}'" in js_resp.text


def test_tabs_js_switches_to_archive_in_node(auth_client):
    """Execute tabs.js in Node with DOM shim to verify clicking Bogarkiv activates tab-archive."""
    if not shutil.which("node"):
        pytest.skip("node not available")

    resp = auth_client.get("/")
    assert resp.status_code == 200
    targets = re.findall(r'data-target="([^"]+)"', resp.text)

    node_script = r"""
const fs = require('fs');
const targets = JSON.parse(process.argv[1]);
const panels = targets.map(id => {
    const cls = new Set(['tab-panel', 'hidden']);
    return {
        id,
        classList: {
            add: (...c) => c.forEach(x => cls.add(x)),
            remove: (...c) => c.forEach(x => cls.delete(x)),
            contains: (c) => cls.has(c),
        },
    };
});
const buttons = targets.map(t => {
    const cls = new Set(['tab-btn']);
    const attrs = { 'data-target': t };
    return {
        getAttribute: (k) => attrs[k] || null,
        setAttribute: (k, v) => { attrs[k] = String(v); },
        addEventListener: () => {},
        classList: {
            add: (...c) => c.forEach(x => cls.add(x)),
            remove: (...c) => c.forEach(x => cls.delete(x)),
            contains: (c) => cls.has(c),
        },
    };
});
global.window = { location: { hash: '' }, addEventListener: () => {} };
global.history = { replaceState: () => {} };
global.document = {
    getElementById: (id) => panels.find(p => p.id === id) || null,
    querySelectorAll: (sel) => sel === '.tab-panel' ? panels : (sel === '.tab-btn' ? buttons : []),
    addEventListener: () => {},
};
eval(fs.readFileSync('src/ordpresse/web/static/js/tabs.js', 'utf8'));
window.switchTab('tab-search');
const searchPanel = panels.find(p => p.id === 'tab-search');
if (searchPanel.classList.contains('hidden')) {
    throw new Error('tab-search remained hidden after switchTab!');
}
window.switchTab('tab-archive');
const archivePanel = panels.find(p => p.id === 'tab-archive');
const dictPanel = panels.find(p => p.id === 'tab-dictionary');
if (archivePanel.classList.contains('hidden')) {
    throw new Error('tab-archive remained hidden after switchTab!');
}
if (!searchPanel.classList.contains('hidden')) {
    throw new Error('tab-search remained visible after switching to tab-archive!');
}
if (!dictPanel.classList.contains('hidden')) {
    throw new Error('tab-dictionary remained visible (fell back to front page)!');
}
console.log('TAB_SWITCH_OK');
"""
    import json as py_json
    proc = subprocess.run(
        ["node", "-e", node_script, py_json.dumps(targets)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "TAB_SWITCH_OK" in proc.stdout


def test_api_stats_endpoint(auth_client):
    """Verify /api/stats returns expected keys."""
    resp = auth_client.get("/api/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert "datasets_sqlite_exists" in data
    assert "cache_sqlite_exists" in data

