"""Regression tests for Fase 1 security, isolation, SSRF, XSS, and ReDoS fixes."""

import asyncio
import hashlib
import hmac
import io
from pathlib import Path
import shutil
import socket
import subprocess
import time
import xml.etree.ElementTree as ET
import zipfile

import pytest
from starlette.testclient import TestClient

import ordpresse.config as cfg
from ordpresse.db import Database
from ordpresse.models import CanonicalEntry, SenseItem
from ordpresse.formatter import normalize_pos, render_canonical_html
from ordpresse.net_security import SSRFError, validate_outbound_url
from ordpresse.orthography import _expand_parentheses
from ordpresse.services.opds_service import canonical_filename, generate_opds_feed, get_books_dir
from ordpresse.sources.ddo_scraper import DDOScraper
from ordpresse.sources.ods_scraper import parse_ods_html
from ordpresse.web.app import app
from ordpresse.web.auth import (
    ORDPRESSE_ADMIN_PASSWORD,
    create_session_token,
    verify_session_token,
)
from ordpresse.web.routers.preview import sanitize_dictionary_html


# ---------------------------------------------------------------------------
# H10: Test isolation from live data/cache.sqlite3
# ---------------------------------------------------------------------------

def test_test_suite_is_isolated_from_live_cache_db():
    repo_live_cache = (Path(__file__).resolve().parent.parent / "data" / "cache.sqlite3").resolve()
    assert cfg.CACHE_DB_PATH.resolve() != repo_live_cache
    assert Database().cache_path.resolve() != repo_live_cache


# ---------------------------------------------------------------------------
# K1: Session secret & epoch invalidation + safe POST /logout
# ---------------------------------------------------------------------------

def test_forged_default_password_token_is_rejected():
    ts = int(time.time())
    legacy_secret = hashlib.sha256(f"ordpresse_salt_{ORDPRESSE_ADMIN_PASSWORD}".encode()).hexdigest()
    legacy_sig = hmac.new(legacy_secret.encode(), str(ts).encode(), hashlib.sha256).hexdigest()
    forged_2part = f"{ts}.{legacy_sig}"
    forged_3part = f"{ts}.1.{hmac.new(legacy_secret.encode(), f'{ts}.1'.encode(), hashlib.sha256).hexdigest()}"

    assert verify_session_token(forged_2part) is False
    assert verify_session_token(forged_3part) is False


def test_random_secret_persisted_and_password_change_invalidates_old_sessions():
    db = Database()
    secret, epoch1 = db.get_or_create_session_security()
    assert len(secret) == 64
    assert epoch1 >= 1

    old_token = create_session_token(db)
    assert verify_session_token(old_token, db) is True

    client = TestClient(app)
    client.cookies.set("ordpresse_session", old_token)

    res = client.post(
        "/api/v1/auth/change-password",
        json={
            "current_password": ORDPRESSE_ADMIN_PASSWORD,
            "new_password": "NytSikkertKodeord2026!",
            "confirm_password": "NytSikkertKodeord2026!",
        },
    )
    assert res.status_code == 200
    assert "ordpresse_session" in res.cookies

    # Old token issued before password change must now be invalid
    assert verify_session_token(old_token, db) is False

    old_client = TestClient(app)
    old_client.cookies.set("ordpresse_session", old_token)
    assert old_client.get("/api/v1/keys").status_code == 401

    # Refreshed cookie on active client stays valid
    assert client.get("/api/v1/keys").status_code == 200

    # Restore default password in isolated temp DB
    db.set_admin_password(ORDPRESSE_ADMIN_PASSWORD)


def test_logout_requires_post_and_clears_cookie():
    client = TestClient(app)
    res_get = client.get("/logout", follow_redirects=False)
    assert res_get.status_code == 405

    res_post = client.post("/logout", follow_redirects=False)
    assert res_post.status_code == 303
    assert res_post.headers["location"] == "/login"


# ---------------------------------------------------------------------------
# H1: Proxy zone classification, rate limits, API key hygiene & security headers
# ---------------------------------------------------------------------------

def test_reverse_proxy_headers_enforce_external_zone_and_security_headers():
    client = TestClient(app)

    for hdrs in (
        {"X-Forwarded-For": "203.0.113.5"},
        {"X-Real-IP": "198.51.100.2"},
        {"X-Forwarded-For": "not-an-ip"},
    ):
        assert client.get("/", headers=hdrs).status_code == 404
        assert client.get("/login", headers=hdrs).status_code == 404
        assert client.get("/api/v1/keys", headers=hdrs).status_code == 404

    # Private X-Forwarded-For remains in LAN zone
    lan_res = client.get("/login", headers={"X-Forwarded-For": "192.168.1.50"})
    assert lan_res.status_code == 200
    assert lan_res.headers.get("x-content-type-options") == "nosniff"
    assert lan_res.headers.get("x-frame-options") == "DENY"
    assert lan_res.headers.get("referrer-policy") == "strict-origin-when-cross-origin"


def test_login_and_api_key_rate_limiting():
    client = TestClient(app)

    # 10 failed logins from same IP trigger 429 on 11th attempt
    for _ in range(10):
        res = client.post(
            "/login",
            data={"password": "wrong-password"},
            headers={"X-Forwarded-For": "192.168.1.77"},
        )
        assert res.status_code == 401

    blocked = client.post(
        "/login",
        data={"password": ORDPRESSE_ADMIN_PASSWORD},
        headers={"X-Forwarded-For": "192.168.1.77"},
    )
    assert blocked.status_code == 429

    # 30 invalid API key attempts trigger 429 on 31st attempt
    for _ in range(30):
        r = client.get(
            "/api/v1/koreader/lookup?q=bog",
            headers={"CF-Connecting-IP": "203.0.113.99", "X-API-Key": "ord_wrongkey12345"},
        )
        assert r.status_code == 401

    r_blocked = client.get(
        "/api/v1/koreader/lookup?q=bog",
        headers={"CF-Connecting-IP": "203.0.113.99", "X-API-Key": "ord_wrongkey12345"},
    )
    assert r_blocked.status_code == 429


def test_custom_api_key_entropy_and_collision_rejected(auth_client):
    for bad_key in ("ab", "!!!", "ord_x4"):
        res = auth_client.post(
            "/api/v1/keys/provision",
            json={"device_name": "Weak Device", "custom_key": bad_key},
        )
        assert res.status_code == 422

    first = auth_client.post(
        "/api/v1/keys/provision",
        json={"device_name": "Device One", "custom_key": "valid_key_123"},
    )
    assert first.status_code == 200

    dup = auth_client.post(
        "/api/v1/keys/provision",
        json={"device_name": "Device Two", "custom_key": "valid_key_123"},
    )
    assert dup.status_code == 409


def test_short_admin_password_rejected_and_disable_auth_lan_only(auth_client, monkeypatch):
    res = auth_client.post(
        "/api/v1/auth/change-password",
        json={
            "current_password": ORDPRESSE_ADMIN_PASSWORD,
            "new_password": "short",
            "confirm_password": "short",
        },
    )
    assert res.status_code == 422

    import ordpresse.web.auth as auth_mod
    monkeypatch.setattr(auth_mod, "ORDPRESSE_DISABLE_AUTH", True)
    anon = TestClient(app)
    assert anon.get("/api/books").status_code == 200
    assert anon.get("/opds").status_code == 200
    # External zone must still enforce API key even if ORDPRESSE_DISABLE_AUTH is True
    assert anon.get("/opds", headers={"CF-Connecting-IP": "203.0.113.1"}).status_code == 401


# ---------------------------------------------------------------------------
# K2: Path traversal & filename sanitization
# ---------------------------------------------------------------------------

def test_canonical_filename_sanitizes_newlines_empty_and_ext():
    assert "\r" not in canonical_filename("Titel\r\nInject", "Forfatter\nX")
    assert "\n" not in canonical_filename("Titel\r\nInject", "Forfatter\nX")
    assert canonical_filename("...", "") == "Book.epub"
    fn = canonical_filename("Bog", "Forfatter", ext="epub/../../evil")
    assert "/" not in fn and ".." not in fn
    assert fn.endswith(".epubevil")


def test_build_upload_traversal_stays_inside_temp_dir(auth_client, monkeypatch):
    import ordpresse.web.routers.build as build_router

    captured_paths: list[Path] = []

    def fake_bg(job, saved_paths, *args, **kwargs):
        captured_paths.extend(saved_paths)
        job.status = "done"

    monkeypatch.setattr(build_router, "_run_background_build", fake_bg)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
    res = auth_client.post(
        "/api/build",
        files=[("epub_files", ("../../evil.epub", buf.getvalue(), "application/epub+zip"))],
    )
    assert res.status_code == 200
    assert len(captured_paths) == 1
    assert "ordpresse_upload_" in str(captured_paths[0].parent.name)
    assert captured_paths[0].name.endswith("_evil.epub")
    assert ".." not in captured_paths[0].parts


def test_koreader_laundry_sanitizes_x_book_filename():
    db = Database()
    raw_key, _ = db.create_api_key("Laundry Path Tester")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test</dc:title><dc:language>da</dc:language></metadata>'
            '<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "OEBPS/c1.xhtml",
            '<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>Hej verden.</p></body></html>',
        )

    client = TestClient(app)
    res = client.post(
        "/api/v1/koreader/laundry",
        content=buf.getvalue(),
        headers={
            "X-API-Key": raw_key,
            "X-Book-Filename": "../../pwned.txt",
        },
    )
    assert res.status_code == 200
    books_dir = get_books_dir()
    assert not (books_dir.parent / "pwned.txt").exists()
    assert (books_dir / "pwned.epub").is_file()


# ---------------------------------------------------------------------------
# K3: Reflected & Stored XSS + JS escapeHtml
# ---------------------------------------------------------------------------

def test_xss_escaping_across_preview_formatter_and_db(auth_client):
    res = auth_client.get("/api/preview", params={"q": '<script>alert("xss")</script>', "format": "html"})
    assert res.status_code == 200
    assert "<script>" not in res.text
    assert "&lt;script&gt;" in res.text

    xss_entry = CanonicalEntry(
        headword='<img src=x onerror=alert(1)>',
        pos="sb.",
        inflections={'<svg onload=alert(1)>'},
        summary_hook='<script>bad()</script>',
        historical_senses=[
            SenseItem(
                definition="betydning <script>x</script> & a < b",
                label="gammeldags <b onclick=alert(1)>",
                quote='»citat <img src=x onerror=alert(2)>«',
                quote_author="Forfatter <script>",
            )
        ],
        realia_note="<iframe src=evil></iframe>",
        sources_used=["ODS <script>"],
    )
    rendered = render_canonical_html(xss_entry)
    assert "<script>" not in rendered
    assert "<img " not in rendered
    assert "<svg " not in rendered
    assert "<iframe " not in rendered
    assert "&lt;script&gt;" in rendered
    assert "&amp; a &lt; b" in rendered

    dirty = '<div><b>raw</b></div><script>alert(1)</script><p onclick="alert(2)">tekst</p><a href="javascript:alert(3)">x</a>'
    cleaned = sanitize_dictionary_html(dirty)
    assert "<script" not in cleaned
    assert "onclick" not in cleaned
    assert "javascript:" not in cleaned
    assert "<div><b>raw</b></div>" in cleaned

    # Check normalize_pos fix for adj. itk.
    assert normalize_pos("adj. itk.") == "adj."

    # Check db.clean_corrupted_cached_definitions handles backslash & HTML in headword safely
    db = Database()
    db.set_cached(
        "ord\\1<script>",
        "ODS",
        "ord\\1<script>",
        "<div><b>raw</b></div><ol><li>En gyldig dansk forklaring om et gammelt ord.</li></ol>",
        [],
    )
    db.clean_corrupted_cached_definitions()
    row = db.get_cached("ord\\1<script>")
    assert row is not None
    assert "<script>" not in row["html_content"]


def test_utils_js_escape_html_and_safe_http_url_in_node():
    if not shutil.which("node"):
        pytest.skip("node not available")
    script = """
const fs = require('fs');
eval(fs.readFileSync('src/ordpresse/web/static/js/utils.js', 'utf8'));
const out = escapeHtml(`<img src="x" onerror='alert(1)'> & more`);
if (out.includes('"') || out.includes("'") || out.includes('<') || out.includes('>')) {
    throw new Error('Unescaped char in: ' + out);
}
if (safeHttpUrl('javascript:alert(1)') !== '') throw new Error('javascript URL allowed');
if (safeHttpUrl('data:text/html,hi') !== '') throw new Error('data URL allowed');
if (safeHttpUrl('https://example.com/a') !== 'https://example.com/a') throw new Error('https URL blocked');
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# K4: SSRF protection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8088/",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:8088/health",
        "http://[::1]:8088/",
        "http://[::ffff:127.0.0.1]/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1/",
        "http://2130706433/",
        "file:///etc/passwd",
        "http://user:pass@example.com/",
    ],
)
def test_validate_outbound_url_rejects_internal_and_unsafe_urls(bad_url):
    with pytest.raises(SSRFError):
        validate_outbound_url(bad_url, resolve_dns=False)


def test_validate_outbound_url_rejects_dns_rebinding_to_loopback(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(SSRFError):
        validate_outbound_url("https://rebind.example.com/article", resolve_dns=True)


def test_ssrf_blocked_in_articles_webhook_crosspoint_and_ods_parser(auth_client):
    # 1. /api/v1/articles blocks internal URL
    art_res = auth_client.post("/api/v1/articles", json={"url": "http://127.0.0.1:8088/health"})
    assert art_res.status_code == 400

    # 2. Webhook test blocks internal URL
    wh_res = auth_client.post(
        "/api/v1/goodreads/webhook/test",
        json={"notify_webhook_url": "http://169.254.169.254/latest/meta-data/"},
    )
    assert wh_res.status_code == 400

    # 3. CrossPoint config rejects http:// and private IPs
    cp_http = auth_client.post(
        "/api/v1/goodreads/crosspoint/config",
        json={"crosspoint_url": "http://sync.crosspointreader.com", "verify": False},
    )
    assert cp_http.status_code == 400

    cp_priv = auth_client.post(
        "/api/v1/goodreads/crosspoint/config",
        json={"crosspoint_url": "https://127.0.0.1:8088", "verify": False},
    )
    assert cp_priv.status_code == 400

    # 4. parse_ods_html makes zero outbound requests on searchResultBox redirect HTML
    malicious_ods = '<div class="searchResultBox"><a href="http://127.0.0.1:9999/secret">ord</a></div>'
    assert parse_ods_html("ord", malicious_ods) is None


# ---------------------------------------------------------------------------
# H2: OPDS XML escaping & Host header injection
# ---------------------------------------------------------------------------

def test_opds_rejects_malicious_forwarded_host_and_control_chars():
    db = Database()
    raw_key, _ = db.create_api_key("OPDS Sec Tester")
    db.save_downloaded_book(
        md5="0123456789abcdef0123456789abcdef",
        title="Titel\x00med\x0bkontroltegn & \"quotes\"",
        author="Forfatter <tag>",
        filename="Titel_Forfatter.epub",
        size_bytes=4096,
    )

    client = TestClient(app)
    res = client.get(
        f"/opds?api_key={raw_key}",
        headers={"X-Forwarded-Host": 'evil.com"><injected/><x y="'},
    )
    assert res.status_code == 200
    assert "evil.com" not in res.text
    assert "<injected/>" not in res.text
    # Must parse cleanly as strict XML
    root = ET.fromstring(res.text)
    assert root.tag.endswith("feed")

    direct_feed = generate_opds_feed(
        [{"md5": "0123456789abcdef0123456789abcdef", "title": "A\x00B", "author": "C", "size_bytes": 100}],
        base_url='https://ok.example/path"bad',
        api_key="ord_abc+123",
    )
    ET.fromstring(direct_feed)
    assert "ord_abc%2B123" in direct_feed


# ---------------------------------------------------------------------------
# H8: ReDoS & exponential parenthesis expansion bounds
# ---------------------------------------------------------------------------

def test_ddo_redos_and_orthography_parenthesis_bounds():
    scraper = DDOScraper()
    dots = " · " * 35
    html = f"""
    <html><body>
      <span class="match">testord</span>
      <div id="content-betydninger">
        <div class="definitionBox">
          <span class="definition">En rigtig forklaring<span class="dividerDot"></span>{dots}</span>
        </div>
      </div>
    </body></html>
    """
    t0 = time.monotonic()
    res = scraper.parse_ddo_html("testord", html)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert res is not None

    t1 = time.monotonic()
    expanded = _expand_parentheses("(a)" * 30)
    assert (time.monotonic() - t1) < 0.2
    assert expanded == {"a" * 30}
