"""Regression tests for Review #2 security & Two-Zone boundary hardening."""

import asyncio
import io
import zipfile

import httpx
import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from ordpresse.db import Database
from ordpresse.net_security import (
    SSRFError,
    safe_httpx_get,
    safe_httpx_open_stream,
    safe_resolve_under,
)
from ordpresse.services.metadata_enrichment import BookMetadataEnricher
from ordpresse.web.app import app
from ordpresse.web.auth import (
    create_session_token,
    get_client_ip,
    is_external_request,
)
from ordpresse.web.plugin_store import StorePlugin, fetch_and_flatten_external_plugin


def _make_request(client_host: str, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": raw_headers,
        "client": (client_host, 12345),
    }
    return Request(scope)


def test_safe_resolve_under_blocks_traversal(tmp_path):
    base = tmp_path / "books"
    base.mkdir()
    ok = safe_resolve_under(base, "bog.epub")
    assert ok == (base / "bog.epub").resolve()
    stripped = safe_resolve_under(base, "../../etc/passwd")
    assert stripped == (base / "passwd").resolve()
    assert stripped.is_relative_to(base.resolve())
    assert safe_resolve_under(base, "..") is None
    assert safe_resolve_under(base, ".") is None
    assert safe_resolve_under(base, "") is None
    assert safe_resolve_under(base, "bad\x00name.epub") is None


def test_safe_httpx_get_and_stream_block_ssrf_redirects():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "mirror.example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:18088/health"})
        return httpx.Response(200, text="internal secret")

    transport = httpx.MockTransport(handler)

    async def _run_get():
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            await safe_httpx_get(client, "https://mirror.example.com/file.epub", resolve_dns=False)

    async def _run_stream():
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            cm, resp = await safe_httpx_open_stream(client, "https://mirror.example.com/file.epub", resolve_dns=False)
            await cm.__aexit__(None, None, None)

    with pytest.raises(SSRFError):
        asyncio.run(_run_get())
    with pytest.raises(SSRFError):
        asyncio.run(_run_stream())


def test_safe_httpx_get_enforces_allowed_host_suffixes_and_strips_auth_on_cross_host():
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.host == "api.github.com":
            return httpx.Response(
                302,
                headers={"Location": "https://objects.githubusercontent.com/pkg.zip"},
            )
        return httpx.Response(200, content=b"zipdata")

    transport = httpx.MockTransport(handler)

    async def _run():
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            return await safe_httpx_get(
                client,
                "https://api.github.com/repos/a/b/releases/latest",
                headers={"Authorization": "Bearer secret", "User-Agent": "test"},
                require_https=True,
                allowed_hosts={"github.com", "api.github.com"},
                allowed_host_suffixes=(".githubusercontent.com",),
                resolve_dns=False,
            )

    resp = asyncio.run(_run())
    assert resp.status_code == 200
    assert "authorization" in seen_headers[0]
    assert "authorization" not in seen_headers[1]


def test_fetch_and_flatten_external_plugin_blocks_non_github_redirect(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/payload.zip"})

    real_client = httpx.AsyncClient

    class RedirectClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RedirectClient)
    plugin = StorePlugin(
        id="evil-redir-test",
        name="Test",
        description="Test",
        version="1.0.0",
        author="Test",
        github_repo="example/repo",
        koplugin_name="test.koplugin",
        zipball_url="https://github.com/example/repo/archive/refs/heads/main.zip",
    )
    with pytest.raises(SSRFError):
        asyncio.run(fetch_and_flatten_external_plugin(plugin))


def test_fetch_cover_jpeg_blocks_ssrf_redirect(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDPRESSE_DATA_DIR", str(tmp_path))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "covers.openlibrary.org":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, content=b"secret")

    real_client = httpx.AsyncClient

    class RedirectClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RedirectClient)
    enricher = BookMetadataEnricher()
    result = asyncio.run(
        enricher.fetch_cover_jpeg(
            cover_url="https://covers.openlibrary.org/b/isbn/9780140449136-L.jpg",
        )
    )
    assert result is None


def test_opds_and_koreader_download_block_ssrf_redirect(monkeypatch):
    with Database() as db:
        raw_key, _ = db.create_api_key("Redirect Sec Tester")

    from ordpresse.services.mirror_prober import MirrorProberService

    async def fake_ticket(self, md5: str):
        return {"status": "ok", "download_url": "https://mirror.example.com/dl"}

    monkeypatch.setattr(MirrorProberService, "resolve_download_ticket", fake_ticket)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:18088/api/stats"})

    real_client = httpx.AsyncClient

    class RedirectClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RedirectClient)

    md5 = "abcdef0123456789abcdef0123456789"
    client = TestClient(app)
    r_opds = client.get(f"/opds/download/{md5}", headers={"X-API-Key": raw_key})
    assert r_opds.status_code == 502

    r_ko = client.get(
        f"/api/v1/koreader/lookup?action=annas_download&md5={md5}",
        headers={"X-API-Key": raw_key},
    )
    assert r_ko.status_code == 502


def test_is_external_request_checks_all_xff_hops():
    req_spoofed = _make_request(
        "172.17.0.1",
        headers={"X-Forwarded-For": "192.168.1.10, 203.0.113.50"},
    )
    assert is_external_request(req_spoofed) is True

    req_empty_hop = _make_request(
        "172.17.0.1",
        headers={"X-Forwarded-For": "192.168.1.10, "},
    )
    assert is_external_request(req_empty_hop) is True

    req_lan_only = _make_request(
        "172.17.0.1",
        headers={"X-Forwarded-For": "192.168.1.10, 10.0.0.2"},
    )
    assert is_external_request(req_lan_only) is False

    client = TestClient(app)
    res = client.get(
        "/api/v1/keys",
        headers={"X-Forwarded-For": "192.168.1.10, 203.0.113.50"},
    )
    assert res.status_code == 404


def test_get_client_ip_ignores_spoofed_headers_from_untrusted_lan_peer():
    req_lan = _make_request(
        "192.168.50.99",
        headers={
            "X-Forwarded-For": "192.168.1.123",
            "CF-Connecting-IP": "1.2.3.4",
            "X-Real-IP": "10.10.10.10",
        },
    )
    assert get_client_ip(req_lan) == "192.168.50.99"

    req_proxy = _make_request(
        "127.0.0.1",
        headers={"X-Forwarded-For": "192.168.1.5, 203.0.113.44"},
    )
    assert get_client_ip(req_proxy) == "203.0.113.44"


def test_cors_allows_ordnet_and_blocks_evil_origin_plus_csp():
    client = TestClient(app)
    ok_res = client.options(
        "/api/cache/submit",
        headers={
            "Origin": "https://ordnet.dk",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-ordpresse-token",
        },
    )
    assert ok_res.status_code == 200
    assert ok_res.headers.get("access-control-allow-origin") == "https://ordnet.dk"

    bad_res = client.options(
        "/api/cache/submit",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert bad_res.headers.get("access-control-allow-origin") is None

    health = client.get("/health")
    assert "frame-ancestors 'none'" in health.headers.get("content-security-policy", "")
    assert "object-src 'none'" in health.headers.get("content-security-policy", "")


def test_opds_external_zone_rejects_session_cookie():
    with Database() as db:
        token = create_session_token(db)
    client = TestClient(app)
    client.cookies.set("ordpresse_session", token)

    # LAN accepts session cookie
    assert client.get("/opds").status_code == 200
    # External Zone MUST reject session cookie without API key
    assert client.get("/opds", headers={"CF-Connecting-IP": "203.0.113.10"}).status_code == 401


def test_books_mutating_endpoints_reject_api_key_but_allow_read():
    with Database() as db:
        raw_key, _ = db.create_api_key("ReadOnly Books Key")
    client = TestClient(app)
    headers = {"X-API-Key": raw_key}

    # Read-only allowed
    assert client.get("/api/books", headers=headers).status_code == 200
    assert client.get("/api/books/jobs", headers=headers).status_code == 200

    # Non-/api/books/ prefix must NOT bypass auth
    assert client.get("/api/bookshelf").status_code == 401

    # Mutating endpoints must reject API key (require session)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")

    assert client.post("/api/books/normalize", headers=headers).status_code == 401
    assert client.post(
        "/api/books/jobs/download",
        json={"md5": "0123456789abcdef0123456789abcdef"},
        headers=headers,
    ).status_code == 401
    assert client.post(
        "/api/books/0123456789abcdef0123456789abcdef/convert",
        json={"output_format": "pdf"},
        headers=headers,
    ).status_code == 401
    assert client.delete("/api/books/jobs/nonexistent", headers=headers).status_code == 401
    assert client.post(
        "/api/books/upload",
        files={"file": ("test.epub", buf.getvalue(), "application/epub+zip")},
        headers=headers,
    ).status_code == 401


def test_download_build_id_validation(auth_client):
    assert auth_client.get("/api/download/bad_id").status_code == 400
    assert auth_client.get("/api/download/..%2F..%2Fetc").status_code in (400, 404)
    assert auth_client.get("/api/download/12345678").status_code == 404


def test_goodreads_config_blocks_internal_webhook_and_safe_extension_zip(auth_client):
    res = auth_client.post(
        "/api/v1/goodreads/config",
        json={"notify_webhook_url": "http://127.0.0.1:8088/hook", "verify": False},
    )
    assert res.status_code == 400

    ext = auth_client.get(
        "/api/v1/goodreads/extension.zip",
        headers={"X-Forwarded-Host": 'evil.com"><script/>'},
    )
    assert ext.status_code == 200
    with zipfile.ZipFile(io.BytesIO(ext.content)) as zf:
        popup_js = zf.read("ordpresse-goodreads-extension/popup.js").decode("utf-8")
    assert "evil.com" not in popup_js


def test_keys_provision_validates_endpoint_url_and_uses_safe_host(auth_client):
    bad = auth_client.post(
        "/api/v1/keys/provision",
        json={"device_name": "Bad Endpoint", "endpoint_url": "javascript:alert(1)"},
    )
    assert bad.status_code == 400

    ok = auth_client.post(
        "/api/v1/keys/provision",
        json={"device_name": "Safe Host Device"},
        headers={"X-Forwarded-Host": 'evil.com"\n--injected'},
    )
    assert ok.status_code == 200
    with zipfile.ZipFile(io.BytesIO(ok.content)) as zf:
        cfg_lua = zf.read("ordpresse.koplugin/config.lua").decode("utf-8")
    assert "evil.com" not in cfg_lua
