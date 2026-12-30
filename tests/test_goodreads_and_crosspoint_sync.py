"""Comprehensive tests for Goodreads Sync, CrossPoint Reader Sync, Two-Zone Security, and KOReader LuaJIT VM."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
from pathlib import Path
import time
from urllib.parse import parse_qs, unquote
import zipfile

import httpx
from lupa.luajit21 import LuaRuntime
import pytest

from ordpresse.db import Database
from ordpresse.services.crosspoint_sync import (
    CrossPointSyncService,
    extract_title_author_from_item,
    hash_kosync_password,
    normalize_crosspoint_percentage,
)
from ordpresse.services.goodreads_sync import (
    GoodreadsSyncService,
    extract_isbn_from_epub,
    extract_review_and_session_from_shelf_html,
    extract_review_id_for_book_from_shelf_html,
    normalize_isbn,
    parse_book_page_html,
    parse_search_results_html,
    score_edition_candidate,
)
from ordpresse.web.auth import create_session_token
from ordpresse.web.state import crosspoint_service, goodreads_service


def _isolated_db(tmp_path: Path) -> Database:
    return Database(
        datasets_path=tmp_path / "datasets.sqlite3",
        cache_path=tmp_path / "cache.sqlite3",
    )


def _make_sample_epub(isbn: str = "9788702325416", title: str = "Kongens Fald", author: str = "Johannes V. Jensen") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        zf.writestr(
            "OEBPS/content.opf",
            f"""<?xml version="1.0" encoding="utf-8"?>
            <package xmlns="http://www.idpf.org/2007/opf" version="2.0">
              <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
                <dc:title>{title}</dc:title>
                <dc:creator>{author}</dc:creator>
                <dc:identifier opf:scheme="ISBN">{isbn}</dc:identifier>
              </metadata>
            </package>""",
        )
    return buf.getvalue()


class MockGoodreadsRouter:
    """Deterministic HTTP mock for Goodreads HTML & AJAX endpoints."""

    def __init__(self, *, expired: bool = False, initial_shelf: str = "", initial_finished: str = ""):
        self.expired = expired
        self.initial_shelf = initial_shelf
        self.initial_finished = initial_finished
        self.posts: list[dict] = []
        self.webhooks: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path

        if "webhook.example" in url:
            self.webhooks.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})

        if self.expired:
            return httpx.Response(
                200,
                text='<html><head><title>Sign in</title></head><body><form name="ap_signin_form" action="/user/sign_in">Sign in to Goodreads</form></body></html>',
                request=httpx.Request("GET", "https://www.goodreads.com/user/sign_in"),
            )

        if path == "/user/show":
            return httpx.Response(404, text="Not Found")

        if path in ("/user/edit", "/review/list"):
            return httpx.Response(
                200,
                text=(
                    '<html><head><meta name="csrf-token" content="csrf_tok_123"></head>'
                    '<body><a href="/user/show/424242-daniel-w">Daniel W</a></body></html>'
                ),
            )

        if path.startswith("/review/list/424242"):
            return httpx.Response(
                200,
                text="""
                <html><body>
                <table id="books"><tbody id="booksBody">
                  <tr id="review_9001" class="bookalike review">
                    <td class="field cover"><a href="/book/show/777111-lykke-per"><img src="https://covers.example/lykkeper.jpg"/></a></td>
                    <td class="field title"><div class="value"><a href="/book/show/777111-lykke-per" title="Lykke-Per">Lykke-Per</a></div></td>
                    <td class="field author"><a href="/author/show/1">Pontoppidan, Henrik</a></td>
                    <td class="field isbn"><div class="value">870012345X</div></td>
                    <td class="field isbn13"><div class="value">9788702325416</div></td>
                    <td class="field num_pages"><div class="value">742 pages</div></td>
                    <td class="field format"><div class="value">Paperback [edit]</div></td>
                    <td class="field date_pub_edition"><div class="value">2018</div></td>
                    <td class="field num_ratings"><div class="value">12,345</div></td>
                  </tr>
                </tbody></table>
                </body></html>
                """,
            )

        if path == "/search":
            q = unquote(request.url.params.get("q", ""))
            if "9780306406157" in q:
                # Real 302 redirect to book page just like Goodreads ISBN search
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.goodreads.com/book/show/555111-kongens-fald"},
                )
            if "Dune" in q:
                return httpx.Response(
                    200,
                    text="""
                    <html><body><table class="tableList">
                      <tr>
                        <td><img class="bookCover" src="https://covers.example/dune_audio.jpg"/></td>
                        <td>
                          <a class="bookTitle" href="/book/show/101-dune-audiobook">Dune (Audiobook)</a>
                          <a class="authorName">Frank Herbert</a>
                          <span>95,000 ratings · Audible Audio · 0 pages · published 2019</span>
                        </td>
                      </tr>
                      <tr>
                        <td><img class="bookCover" src="https://covers.example/dune_pb.jpg"/></td>
                        <td>
                          <a class="bookTitle" href="/book/show/102-dune">Dune</a>
                          <a class="authorName">Frank Herbert</a>
                          <span>1,500,000 ratings · Paperback · 688 pages · published 1990</span>
                        </td>
                      </tr>
                      <tr>
                        <td><img class="bookCover" src="https://covers.example/dune_guide.jpg"/></td>
                        <td>
                          <a class="bookTitle" href="/book/show/103-dune-study-guide">Dune Study Guide</a>
                          <a class="authorName">Frank Herbert</a>
                          <span>200 ratings · Paperback · 64 pages · published 2020</span>
                        </td>
                      </tr>
                    </table></body></html>
                    """,
                )
            if "Tvetydig" in q:
                return httpx.Response(
                    200,
                    text="""
                    <html><body><table class="tableList">
                      <tr>
                        <td><img class="bookCover" src="https://covers.example/ed1.jpg"/></td>
                        <td>
                          <a class="bookTitle" href="/book/show/301-tvetydig-bog">Tvetydig Bog (1. udg.)</a>
                          <a class="authorName">Anna Forfatter</a>
                          <span>120 ratings · Paperback · 210 pages · published 2015</span>
                        </td>
                      </tr>
                      <tr>
                        <td><img class="bookCover" src="https://covers.example/ed2.jpg"/></td>
                        <td>
                          <a class="bookTitle" href="/book/show/302-tvetydig-bog">Tvetydig Bog (Illustreret)</a>
                          <a class="authorName">Anna Forfatter</a>
                          <span>115 ratings · Hardcover · 240 pages · published 2021</span>
                        </td>
                      </tr>
                    </table></body></html>
                    """,
                )
            return httpx.Response(200, text="<html><body><table class='tableList'></table></body></html>")

        if path.startswith("/book/show/"):
            bid = path.split("/book/show/")[1].split("-")[0]
            pages_map = {"101": 0, "102": 688, "103": 64, "301": 210, "302": 240, "555111": 248, "777111": 742}
            fmt_map = {"101": "Audiobook", "102": "Paperback", "103": "Paperback", "301": "Paperback", "302": "Hardcover"}
            title_map = {"301": "Tvetydig Bog (1. udg.)", "302": "Tvetydig Bog (Illustreret)", "102": "Dune"}
            return httpx.Response(
                200,
                text=f"""
                <html><head>
                  <meta name="csrf-token" content="csrf_tok_123">
                  <script type="application/ld+json">
                    {{"@type": "Book", "name": "{title_map.get(bid, 'Bog')}", "bookFormat": "{fmt_map.get(bid, 'Paperback')}", "numberOfPages": {pages_map.get(bid, 300)}, "author": [{{"name": "Forfatter"}}], "aggregateRating": {{"ratingCount": 500}}}}
                  </script>
                </head><body></body></html>
                """,
            )

        if path.startswith("/review/edit/"):
            checked_read = 'checked="checked"' if self.initial_shelf == "read" else ""
            fin_attr = f'value="{self.initial_finished}"' if self.initial_finished else ""
            return httpx.Response(
                200,
                text=f"""
                <html><head><meta name="csrf-token" content="csrf_tok_123"></head>
                <body>
                  <form action="/review/update/88001">
                    <input type="radio" name="shelf" value="read" {checked_read}/>
                    <input type="text" name="finished_at" {fin_attr}/>
                  </form>
                </body></html>
                """,
            )

        if request.method == "POST":
            raw_body = request.content.decode("utf-8")
            parsed = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(raw_body).items()}
            self.posts.append({"path": path, "data": parsed, "csrf": request.headers.get("x-csrf-token", "")})
            return httpx.Response(200, json={"ok": True})

        return httpx.Response(404, text="Not found")


def test_isbn_normalization_and_epub_extraction():
    # Valid ISBN-10 -> ISBN-13
    i13, i10 = normalize_isbn("0-306-40615-2")
    assert i13 == "9780306406157"
    assert i10 == "0306406152"

    # Invalid checksum rejected
    assert normalize_isbn("9780306406150") == ("", "")
    assert normalize_isbn("urn:uuid:12345") == ("", "")

    # Extract from EPUB OPF
    epub = _make_sample_epub(isbn="978-87-02-32541-6")
    # Check digit check: let's test with a valid ISBN-13 (9780306406157)
    epub_valid = _make_sample_epub(isbn="urn:isbn:0306406152")
    assert extract_isbn_from_epub(epub_valid) == "9780306406157"


def test_want_to_read_match_and_3step_cascade(tmp_path):
    asyncio.run(_run_want_to_read_match_and_3step_cascade(tmp_path))


async def _run_want_to_read_match_and_3step_cascade(tmp_path):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(enabled=True, cookie_header="session-id=abc123; ccsid=xyz")

    mock = MockGoodreadsRouter()
    svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(mock.handler),
        date_provider=lambda: "2026-11-30",
    )

    ver = await svc.verify_session()
    assert ver["valid"] is True
    assert ver["user_id"] == "424242"

    # 1. Step 1: Direct ISBN-13 lookup takes precedence even if title is also in Want-to-Read
    db_isbn = _isolated_db(tmp_path / "isbn_prio")
    db_isbn.save_goodreads_config(enabled=True, cookie_header="session-id=abc123; ccsid=xyz")
    svc_isbn = GoodreadsSyncService(
        db=db_isbn,
        transport=httpx.MockTransport(mock.handler),
        date_provider=lambda: "2026-11-30",
    )
    await svc_isbn.verify_session()
    isbn_over_wtr = await svc_isbn.resolve_book_candidates(
        partial_md5="md5_lp_isbn",
        title="Lykke-Per",
        author="Henrik Pontoppidan",
        isbn="9780306406157",
    )
    assert isbn_over_wtr["status"] == "matched"
    assert isbn_over_wtr["mapping"]["goodreads_book_id"] == "555111"
    assert isbn_over_wtr["mapping"]["match_source"] == "isbn"

    # 2. Step 2: When ISBN is not found (or missing), fall back to Want-to-Read shelf (777111)
    wtr_res = await svc.resolve_book_candidates(
        partial_md5="md5_lp_wtr",
        title="Lykke-Per",
        author="Henrik Pontoppidan",
        isbn="9780140449136",
    )
    assert wtr_res["status"] == "matched"
    assert wtr_res["mapping"]["goodreads_book_id"] == "777111"
    assert wtr_res["mapping"]["match_source"] == "want_to_read"

    # 3. Step 3: Title+Author search filters out Audiobook (101) and Study Guide (103), picks Paperback Dune (102)
    search_res = await svc.resolve_book_candidates(partial_md5="md5_dune", title="Dune", author="Frank Herbert")
    assert search_res["status"] == "matched"
    assert search_res["mapping"]["goodreads_book_id"] == "102"
    assert search_res["mapping"]["matched_pages"] == 688

    # 4. Step 3: Ambiguous edition -> needs_review + candidates cached -> manual bind flushes queue
    ambig_sync = await svc.sync_reading_event(partial_md5="md5_ambig", title="Tvetydig Bog", author="Anna Forfatter", percentage=12.0)
    assert ambig_sync["status"] == "needs_review"
    assert len(ambig_sync["candidates"]) == 2

    bound = await svc.bind_manual_edition(partial_md5="md5_ambig", goodreads_book_id="302")
    assert bound["status"] == "matched"
    assert bound["mapping"]["goodreads_book_id"] == "302"
    assert bound["flushed"]["sent"] == 1
    assert any(p["path"] == "/user_status" and p["data"]["user_status[percent]"] == "12" for p in mock.posts)


def test_dates_debounce_finish_rating_and_reread(tmp_path):
    asyncio.run(_run_dates_debounce_finish_rating_and_reread(tmp_path))


async def _run_dates_debounce_finish_rating_and_reread(tmp_path):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(enabled=True, cookie_header="session-id=ok", user_id="424242")

    # Pre-bind Dune so we focus on lifecycle events
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_dune_life",
        "title": "Dune",
        "author": "Frank Herbert",
        "goodreads_book_id": "102",
        "matched_title": "Dune",
        "matched_pages": 688,
        "status": "matched",
    })

    mock = MockGoodreadsRouter()
    svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(mock.handler),
        date_provider=lambda: "2026-11-30",
    )

    # <= 2% browsing and < 10% non-WTR short session do not start reading on Goodreads
    r0 = await svc.sync_reading_event(partial_md5="md5_dune_life", percentage=1.5)
    assert r0["action"] == "debounced"
    assert r0["status"] == "skipped"
    assert len(mock.posts) == 0

    r_peek = await svc.sync_reading_event(partial_md5="md5_dune_life", percentage=5.0)
    assert r_peek["action"] == "debounced"
    assert r_peek["status"] == "skipped"
    assert len(mock.posts) == 0

    # >= 10% starts reading with started_at + user_status[percent]
    r1 = await svc.sync_reading_event(partial_md5="md5_dune_life", percentage=12.0)
    assert "started" in r1["action"]
    assert r1["started_at"] == "2026-11-30"
    assert any(p["path"] == "/shelf/add_to_shelf" and p["data"]["name"] == "currently-reading" for p in mock.posts)
    assert any(p["path"] == "/review/update/88001" and p["data"]["read_status[started_at]"] == "2026-11-30" for p in mock.posts)
    assert any(p["path"] == "/user_status" and p["data"]["user_status[percent]"] == "12" for p in mock.posts)

    # Small delta (< 5%) is debounced
    post_count_before = len(mock.posts)
    r2 = await svc.sync_reading_event(partial_md5="md5_dune_life", percentage=14.0)
    assert r2["action"] == "debounced"
    assert len(mock.posts) == post_count_before

    # >= 98% + rating finishes book on 'read' shelf with finished_at and 5 stars
    r3 = await svc.sync_reading_event(partial_md5="md5_dune_life", percentage=99.0, rating=5)
    assert "finished" in r3["action"]
    assert r3["shelf"] == "read"
    assert r3["finished_at"] == "2026-11-30"
    assert r3["rating"] == 5
    assert any(
        p["path"] == "/review/update/88001"
        and p["data"].get("read_status[finished_at]") == "2026-11-30"
        and p["data"].get("review[rating]") == "5"
        for p in mock.posts
    )

    # Reread protection: book already on 'read' shelf remotely must post /read_statuses with reread=true
    db2 = _isolated_db(tmp_path / "reread")
    db2.save_goodreads_config(enabled=True, cookie_header="session-id=ok", user_id="424242")
    db2.upsert_goodreads_mapping({
        "partial_md5": "md5_rr",
        "title": "Dune",
        "author": "Frank Herbert",
        "goodreads_book_id": "102",
        "status": "matched",
    })
    rr_mock = MockGoodreadsRouter(initial_shelf="read", initial_finished="2023-05-10")
    rr_svc = GoodreadsSyncService(
        db=db2,
        transport=httpx.MockTransport(rr_mock.handler),
        date_provider=lambda: "2026-11-30",
    )
    rr_res = await rr_svc.sync_reading_event(partial_md5="md5_rr", percentage=12.0)
    assert rr_res["is_reread"] is True
    assert any(p["path"] == "/read_statuses" and p["data"].get("reread") == "true" for p in rr_mock.posts)


def test_silent_session_expiry_queues_and_replays_on_reauth(tmp_path):
    asyncio.run(_run_silent_session_expiry_queues_and_replays_on_reauth(tmp_path))


async def _run_silent_session_expiry_queues_and_replays_on_reauth(tmp_path):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=expired",
        user_id="424242",
        session_valid=True,
        notify_webhook_url="https://webhook.example/gr-expired",
    )
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_exp",
        "title": "Dune",
        "author": "Frank Herbert",
        "goodreads_book_id": "102",
        "status": "matched",
    })

    mock = MockGoodreadsRouter(expired=True)
    svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(mock.handler),
        date_provider=lambda: "2026-11-30",
    )

    # Silent 200 OK login redirect must be caught, webhook fired, and update queued as needs_auth
    res = await svc.sync_reading_event(partial_md5="md5_exp", percentage=42.0)
    assert res["status"] == "needs_auth"
    assert db.get_goodreads_config()["session_valid"] is False
    assert len(mock.webhooks) == 1
    q = db.list_goodreads_queue(statuses=["needs_auth"])
    assert len(q) == 1

    # Renew cookie -> verify -> flush replays queued 42% update
    mock.expired = False
    ver = await svc.verify_session(cookie_header="session-id=fresh")
    assert ver["valid"] is True
    flushed = await svc.flush_queue()
    assert flushed["sent"] == 1
    assert any(p["path"] == "/user_status" and p["data"]["user_status[percent]"] == "42" for p in mock.posts)


def test_crosspoint_poller_syncs_active_and_skips_old_baseline(tmp_path):
    asyncio.run(_run_crosspoint_poller_syncs_active_and_skips_old_baseline(tmp_path))


async def _run_crosspoint_poller_syncs_active_and_skips_old_baseline(tmp_path):
    db = _isolated_db(tmp_path)
    now_ts = 1764530000
    old_ts = now_ts - (30 * 86400)  # 30 days ago

    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="424242",
        crosspoint_enabled=True,
        crosspoint_url="https://sync.crosspointreader.com",
        crosspoint_username="daniel",
        crosspoint_auth_key=hash_kosync_password("secret123"),
    )
    db.upsert_goodreads_mapping({
        "partial_md5": "doc_active",
        "title": "Dune",
        "author": "Frank Herbert",
        "goodreads_book_id": "102",
        "status": "matched",
    })

    assert normalize_crosspoint_percentage(0.4867) == pytest.approx(48.67)
    assert extract_title_author_from_item({"filename": "Lykke-Per - Henrik Pontoppidan.epub"}) == ("Lykke-Per", "Henrik Pontoppidan")

    gr_mock = MockGoodreadsRouter()
    gr_svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(gr_mock.handler),
        date_provider=lambda: "2026-11-30",
    )

    def cp_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-auth-user") == "daniel"
        assert request.headers.get("x-auth-key") == hash_kosync_password("secret123")
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "document": "doc_active",
                        "title": "Dune",
                        "authors": "Frank Herbert",
                        "percentage": 0.4867,
                        "status": "reading",
                        "device": "Xteink X4 Pro",
                        "timestamp": now_ts - 60,
                    },
                    {
                        "document": "doc_old_finished",
                        "title": "Gammel Roman",
                        "authors": "En Forfatter",
                        "percentage": 1.0,
                        "status": "finished",
                        "device": "Xteink X4 Pro",
                        "timestamp": old_ts,
                    },
                ],
                "next": None,
            },
        )

    cp_svc = CrossPointSyncService(db=db, transport=httpx.MockTransport(cp_handler))
    res = await cp_svc.poll_and_sync(gr_svc, now_ts=now_ts)

    assert res["status"] == "ok"
    assert res["total_items"] == 2
    assert res["synced_to_goodreads"] == 1
    assert res["skipped_old_baseline"] == 1
    # Verify Xteink X4 Pro progress was also mirrored into Ordpresse's local reading_progress
    local_prog = db.find_reading_progress(partial_md5="doc_active")
    assert local_prog is not None
    assert local_prog["percentage"] == pytest.approx(48.67)
    assert local_prog["device_name"] == "Xteink X4 Pro"
    assert any(p["path"] == "/user_status" and p["data"]["user_status[percent]"] == "49" for p in gr_mock.posts)


def test_goodreads_two_zone_security_and_koreader_api(client, auth_client, monkeypatch):
    """Verify LAN Goodreads routes are blocked externally (404) while KOReader Goodreads routes require X-API-Key."""
    db = Database()
    api_key, _ = db.create_api_key("Kindle GR Tester")

    # External request to LAN Goodreads config must return 404
    ext_lan = client.get("/api/v1/goodreads/status", headers={"CF-Connecting-IP": "198.51.100.5"})
    assert ext_lan.status_code == 404

    # External request to KOReader Goodreads endpoint without API key must return 401
    ext_no_key = client.get("/api/v1/koreader/goodreads/status", headers={"CF-Connecting-IP": "198.51.100.5"})
    assert ext_no_key.status_code == 401

    # Valid LAN status check works and includes visual status fields
    lan_ok = auth_client.get("/api/v1/goodreads/status")
    assert lan_ok.status_code == 200
    cfg_json = lan_ok.json()["config"]
    assert "goodreads_status" in cfg_json
    assert "crosspoint_status" in cfg_json

    # CrossPoint save without username must return explicit verification error rather than silent None
    prev_cfg = db.get_goodreads_config()
    try:
        cp_err = auth_client.post(
            "/api/v1/goodreads/crosspoint/config",
            json={"crosspoint_enabled": True, "crosspoint_username": "", "crosspoint_password": "pw", "verify": True},
        )
        assert cp_err.status_code == 200
        assert cp_err.json()["verification"]["valid"] is False
        assert "brugernavn" in cp_err.json()["verification"]["error"].lower()
    finally:
        db.save_goodreads_config(
            crosspoint_enabled=prev_cfg["crosspoint_enabled"],
            crosspoint_username=prev_cfg["crosspoint_username"],
            crosspoint_auth_key=prev_cfg["crosspoint_auth_key"],
            crosspoint_last_error=prev_cfg["crosspoint_last_error"],
        )

    # Valid external KOReader status check works
    ext_ok = client.get(
        "/api/v1/koreader/goodreads/status?title=Test",
        headers={"X-API-Key": api_key, "CF-Connecting-IP": "198.51.100.5"},
    )
    assert ext_ok.status_code == 200


def test_curl_cookie_extraction_and_extension_zip(client, auth_client):
    """Verify Copy-as-cURL cookie parsing and LAN-only MV3 extension ZIP download."""
    from ordpresse.web.routers.goodreads import extract_cookie_header_from_input

    assert extract_cookie_header_from_input("session-id=123; ccsid=abc") == "session-id=123; ccsid=abc"
    assert extract_cookie_header_from_input("Cookie: session-id=123; ccsid=abc") == "session-id=123; ccsid=abc"
    assert (
        extract_cookie_header_from_input(
            "curl 'https://www.goodreads.com/' -H 'accept: text/html' -b 'session-id=999; x-main=xyz'"
        )
        == "session-id=999; x-main=xyz"
    )
    assert (
        extract_cookie_header_from_input(
            "curl 'https://www.goodreads.com/' -H 'Cookie: session-id=888; at-main=tok'"
        )
        == "session-id=888; at-main=tok"
    )

    # Extension ZIP blocked externally and unauthenticated, served on LAN
    assert client.get("/api/v1/goodreads/extension.zip", headers={"CF-Connecting-IP": "198.51.100.5"}).status_code == 404
    assert client.get("/api/v1/goodreads/extension.zip").status_code == 401

    ext_res = auth_client.get("/api/v1/goodreads/extension.zip")
    assert ext_res.status_code == 200
    assert ext_res.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(ext_res.content), "r") as zf:
        names = set(zf.namelist())
        assert "ordpresse-goodreads-extension/manifest.json" in names
        assert "ordpresse-goodreads-extension/popup.html" in names
        assert "ordpresse-goodreads-extension/popup.js" in names
        manifest = json.loads(zf.read("ordpresse-goodreads-extension/manifest.json").decode("utf-8"))
        assert "cookies" in manifest["permissions"]
        popup_js = zf.read("ordpresse-goodreads-extension/popup.js").decode("utf-8")
        assert "chrome.cookies.getAll" in popup_js


def test_modern_goodreads_react_search_and_crosspoint_catchup(tmp_path):
    asyncio.run(_run_modern_goodreads_react_search_and_crosspoint_catchup(tmp_path))


async def _run_modern_goodreads_react_search_and_crosspoint_catchup(tmp_path):
    # 1. Modern logged-in Goodreads /search React card HTML + human-readable ratings
    react_search_html = """
    <html><body>
      <div data-testid="book-item-content">
        <div data-testid="book-item-title">
          <a href="/book/show/999111.Summary_The_Old_Man_and_the_Sea">Summary: The Old Man and the Sea by Ernest Hemingway</a>
        </div>
        <div data-testid="book-item-contributors">
          <a data-testid="name">BookCaps Study Guides</a>
        </div>
        <div data-testid="book-item-stats">420 ratings</div>
      </div>
      <div data-testid="book-item-content">
        <div data-testid="book-item-title">
          <a href="/book/show/2165.The_Old_Man_and_the_Sea">The Old Man and the Sea by Ernest Hemingway</a>
        </div>
        <div data-testid="book-item-contributors">
          <a data-testid="name">Ernest Hemingway</a>
        </div>
        <div data-testid="book-item-stats">4.2 rating · 1.3 million ratings</div>
      </div>
      <div data-testid="book-item-content">
        <div data-testid="book-item-title">
          <a href="/book/show/2166.The_Old_Man_Danish">Den gamle mand og havet</a>
        </div>
        <div data-testid="book-item-contributors">
          <a data-testid="name">Ernest Hemingway</a>
        </div>
        <div data-testid="book-item-stats">56.7 thousand ratings</div>
      </div>
    </body></html>
    """
    cands = parse_search_results_html(react_search_html)
    assert len(cands) == 3
    real_book = next(c for c in cands if c["goodreads_book_id"] == "2165")
    assert real_book["ratings_count"] == 1_300_000
    assert real_book["author"] == "Ernest Hemingway"
    danish_book = next(c for c in cands if c["goodreads_book_id"] == "2166")
    assert danish_book["ratings_count"] == 56_700

    # Trailing " by <author>" in modern search card title should still score cleanly
    summary_cand = next(c for c in cands if c["goodreads_book_id"] == "999111")
    assert score_edition_candidate(
        summary_cand,
        target_title="The Old Man and the Sea",
        target_author="Ernest Hemingway",
    ) < 0.40
    assert score_edition_candidate(
        real_book,
        target_title="The Old Man and the Sea",
        target_author="Ernest Hemingway",
    ) >= 0.78
    enriched_book = {**real_book, "num_pages": 127, "edition_format": "Paperback"}
    assert score_edition_candidate(
        enriched_book,
        target_title="The Old Man and the Sea",
        target_author="Ernest Hemingway",
    ) >= 0.95

    # 2. parse_book_page_html must ignore public /review/show/<id> links and only match user's own review
    public_only_html = """
    <html>
      <head><meta property="og:image" content="https://images-na.ssl-images-amazon.com/books/2165.jpg" /></head>
      <body>
        <a href="/review/show/42248298">Other reader review</a>
      </body>
    </html>
    """
    parsed_pub = parse_book_page_html(public_only_html)
    assert parsed_pub["review_id"] == ""
    assert parsed_pub["cover_url"] == "https://images-na.ssl-images-amazon.com/books/2165.jpg"

    edit_link_only_html = """
    <html><body>
      <img class="ResponsiveImage" src="https://images-na.ssl-images-amazon.com/books/own.jpg" />
      <a href="/review/show/42248298">Stranger review</a>
      <a href="/review/edit/2165">Review book link (takes book_id, not review_id)</a>
    </body></html>
    """
    parsed_edit_only = parse_book_page_html(edit_link_only_html, fallback_book_id="2165")
    assert parsed_edit_only["review_id"] == ""
    assert parsed_edit_only["cover_url"] == "https://images-na.ssl-images-amazon.com/books/own.jpg"

    own_review_html = """
    <html><body>
      <img class="ResponsiveImage" src="https://images-na.ssl-images-amazon.com/books/own.jpg" />
      <a href="/review/edit/2165">Edit my review</a>
      <form action="/review/update/987654321"></form>
    </body></html>
    """
    parsed_own = parse_book_page_html(own_review_html, fallback_book_id="2165")
    assert parsed_own["review_id"] == "987654321"
    assert parsed_own["cover_url"] == "https://images-na.ssl-images-amazon.com/books/own.jpg"

    shelf_table_html = """
    <html><body>
      <table id="books"><tbody>
        <tr id="review_9148671716">
          <td class="field title"><a href="/book/show/26040187-nybyggere">Nybyggere</a></td>
        </tr>
        <tr id="review_9148671865">
          <td class="field title"><a href="/book/show/2165.The_Old_Man_and_the_Sea">The Old Man and the Sea</a></td>
        </tr>
      </tbody></table>
    </body></html>
    """
    assert extract_review_id_for_book_from_shelf_html(shelf_table_html, "2165") == "9148671865"
    assert extract_review_id_for_book_from_shelf_html(shelf_table_html, "999999") == ""

    # 3. CrossPoint catchup: snapshot recorded BEFORE Goodreads was enabled (synced_to_goodreads=0)
    # must sync on the next poll once Goodreads is enabled even when remote_timestamp is unchanged.
    db = _isolated_db(tmp_path)
    now_ts = 1764530000
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="424242",
        crosspoint_enabled=True,
        crosspoint_url="https://sync.crosspointreader.com",
        crosspoint_username="daniel",
        crosspoint_auth_key=hash_kosync_password("secret123"),
    )
    db.upsert_goodreads_mapping({
        "partial_md5": "doc_catchup",
        "title": "Nybyggere",
        "author": "Vilhelm Moberg",
        "goodreads_book_id": "102",
        "status": "matched",
    })
    db.upsert_crosspoint_snapshot({
        "document": "doc_catchup",
        "title": "Nybyggere",
        "authors": "Vilhelm Moberg",
        "percentage": 10.89,
        "status": "reading",
        "device": "Xteink X4 Pro",
        "remote_timestamp": now_ts - 3600,
        "synced_to_goodreads": 0,
    })

    gr_mock = MockGoodreadsRouter()
    gr_svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(gr_mock.handler),
        date_provider=lambda: "2026-11-30",
    )

    def cp_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "document": "doc_catchup",
                        "title": "Nybyggere",
                        "authors": "Vilhelm Moberg",
                        "percentage": 0.1089,
                        "status": "reading",
                        "device": "Xteink X4 Pro",
                        "timestamp": now_ts - 3600,  # Unchanged timestamp
                    }
                ]
            },
        )

    cp_svc = CrossPointSyncService(db=db, transport=httpx.MockTransport(cp_handler))
    res = await cp_svc.poll_and_sync(gr_svc, now_ts=now_ts)
    assert res["synced_to_goodreads"] == 1
    assert any(
        p["path"] == "/user_status" and p["data"].get("user_status[percent]") == "11"
        for p in gr_mock.posts
    )
    snap = db.get_crosspoint_snapshot("doc_catchup")
    assert snap is not None
    assert int(snap["synced_to_goodreads"]) == 1


def test_luajit21_kosync_goodreads_edition_picker_and_finish_rating(tmp_path, client, monkeypatch):
    """Execute ordpresse-kosync.koplugin Goodreads UI flows in real LuaJIT 2.1 VM against FastAPI."""
    spec = importlib.util.spec_from_file_location("test_lua_vm_v160", Path(__file__).parent / "test_lua_vm_v160.py")
    assert spec and spec.loader
    vm_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vm_mod)
    KOReaderTestEnv = vm_mod.KOReaderTestEnv

    db = Database()
    api_key, _ = db.create_api_key("Kindle GR LuaJIT")
    mock = MockGoodreadsRouter()
    test_gr_svc = GoodreadsSyncService(
        transport=httpx.MockTransport(mock.handler),
        date_provider=lambda: "2026-11-30",
    )

    import ordpresse.web.routers.koreader as koreader_router
    monkeypatch.setattr(koreader_router, "goodreads_service", test_gr_svc)
    prev_cfg = db.get_goodreads_config()
    db.save_goodreads_config(enabled=True, cookie_header="session-id=ok", user_id="424242")

    try:
        # Seed an ambiguous book awaiting edition choice
        db.upsert_goodreads_mapping({
            "partial_md5": "11112222333344445555666677778888",
            "title": "Tvetydig Bog",
            "author": "Anna Forfatter",
            "status": "needs_review",
            "candidates": [
                {
                    "goodreads_book_id": "301",
                    "title": "Tvetydig Bog (1. udg.)",
                    "edition_format": "Paperback",
                    "num_pages": 210,
                    "pub_year": "2015",
                    "in_want_to_read": False,
                },
                {
                    "goodreads_book_id": "302",
                    "title": "Tvetydig Bog (Illustreret)",
                    "edition_format": "Hardcover",
                    "num_pages": 240,
                    "pub_year": "2021",
                    "in_want_to_read": True,
                },
            ],
        })

        env = KOReaderTestEnv(tmp_path, client=client, api_key=api_key, device_name="Kindle GR LuaJIT")
        kosync_cls = env.lua.eval('dofile("src/ordpresse/vendor/ordpresse-kosync.koplugin/main.lua")')
        inst = kosync_cls.new(kosync_cls, env.lua.table_from({
            "ui": env.lua.table_from({
                "document": env.lua.table_from({"file": "/books/tvetydig.epub"}),
                "doc_props": env.lua.table_from({"display_title": "Tvetydig Bog", "authors": "Anna Forfatter"}),
                "rolling": env.lua.table_from({"getLastPercent": lambda *a: 0.40}),
            }),
        }))

        # 1. Choose edition via ButtonDialog
        inst.chooseGoodreadsEdition(inst)
        dlg = env.shown_widgets[-1]["widget"]
        assert "[GR] Vælg Goodreads-udgave:" in str(dlg["title"])
        # Button 2 is the Want-to-Read edition (302)
        btn2 = dlg["buttons"][2][1]
        assert "[WTR]" in str(btn2["text"])
        btn2["callback"]()
        assert "[✓] Goodreads-udgave gemt" in str(env.shown_widgets[-1]["widget"]["text"])
        assert db.get_goodreads_mapping(partial_md5="11112222333344445555666677778888")["goodreads_book_id"] == "302"

        # 2. Mark finished & rate 5/5 via ButtonDialog
        inst.markGoodreadsFinishedDialog(inst)
        rate_dlg = env.shown_widgets[-1]["widget"]
        assert "[GR] Marker som færdig" in str(rate_dlg["title"])
        rate_dlg["buttons"][1][1]["callback"]()  # [5/5] Mesterværk
        assert "(5/5)" in str(env.shown_widgets[-1]["widget"]["text"])
        assert any(
            p["path"] == "/review/update/88001"
            and p["data"].get("review[rating]") == "5"
            and p["data"].get("read_status[finished_at]") == "2026-11-30"
            for p in mock.posts
        )
    finally:
        db.delete_goodreads_mapping("11112222333344445555666677778888")
        db.save_goodreads_config(
            enabled=prev_cfg["enabled"],
            cookie_header=prev_cfg["cookie_header"],
            user_id=prev_cfg["user_id"],
            session_valid=prev_cfg["session_valid"],
        )


def test_goodreads_review_edit_redirect_cookie_rotation_and_post_403(tmp_path):
    asyncio.run(_run_goodreads_review_edit_redirect_cookie_rotation_and_post_403(tmp_path))


async def _run_goodreads_review_edit_redirect_cookie_rotation_and_post_403(tmp_path):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(
        enabled=True,
        cookie_header="ccsid=initial; _session_id2=orig_123",
        user_id="424242",
        user_name="Daniel W",
        session_valid=True,
    )
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_rot",
        "title": "The Old Man and the Sea",
        "author": "Ernest Hemingway",
        "goodreads_book_id": "2165",
        "status": "matched",
    })

    seen_cookies: list[str] = []
    seen_posts: list[dict] = []
    post_returns_403 = {"flag": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        cookie_hdr = request.headers.get("cookie", "")
        seen_cookies.append(cookie_hdr)

        if path.startswith("/book/show/2165"):
            # Modern Next.js book page: NO csrf-token meta, AND rotates _session_id2
            return httpx.Response(
                200,
                headers={"Set-Cookie": "_session_id2=rotated_456; Path=/; Domain=.goodreads.com"},
                text='<html><body><script type="application/ld+json">{"@type":"Book","name":"The Old Man and the Sea"}</script></body></html>',
            )

        if path.startswith("/review/edit/"):
            # Simulate live Goodreads redirecting /review/edit/<id> to /user/sign_in
            return httpx.Response(
                200,
                text='<html><head><title>Sign in</title></head><body><form name="ap_signin_form" action="/user/sign_in">Sign in to Goodreads</form></body></html>',
                request=httpx.Request("GET", f"https://www.goodreads.com/user/sign_in?returnurl={path}"),
            )

        if path.startswith("/review/list/424242"):
            return httpx.Response(
                200,
                text="""
                <html><body>
                  <table id="books"><tbody>
                    <tr id="review_998877">
                      <td class="field title"><a href="/book/show/2165.The_Old_Man_and_the_Sea">The Old Man and the Sea</a></td>
                    </tr>
                  </tbody></table>
                </body></html>
                """,
            )

        if path in ("/user/edit", "/"):
            return httpx.Response(
                200,
                text=(
                    '<html><head><meta name="csrf-token" content="csrf_from_user_edit_88"></head>'
                    '<body><a href="/user/show/424242-daniel-w">Daniel W</a></body></html>'
                ),
            )

        if request.method == "POST":
            if post_returns_403["flag"]:
                return httpx.Response(403, text="Forbidden")
            if path.startswith("/review/update/"):
                return httpx.Response(404, text="Not Found")
            raw_body = request.content.decode("utf-8")
            parsed = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(raw_body).items()}
            seen_posts.append({
                "path": path,
                "data": parsed,
                "csrf": request.headers.get("x-csrf-token", ""),
                "origin": request.headers.get("origin", ""),
                "cookie": cookie_hdr,
            })
            return httpx.Response(200, json={"ok": True})

        return httpx.Response(404, text="Not Found")

    svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(handler),
        date_provider=lambda: "2026-12-02",
    )

    # 1 & 2: /review/edit redirect + no CSRF on /book/show + Set-Cookie rotation + /review/update 404 resilience
    res = await svc.sync_reading_event(partial_md5="md5_rot", percentage=12.0)
    assert res["status"] == "synced"
    assert db.get_goodreads_config()["session_valid"] is True
    assert res["mapping"]["goodreads_review_id"] == "998877"
    assert res["mapping"]["last_synced_shelf"] == "currently-reading"
    assert res["mapping"]["last_synced_pct"] == pytest.approx(12.0)
    assert any(p["path"] == "/user_status" and p["data"].get("user_status[percent]") == "12" for p in seen_posts)
    for post in seen_posts:
        assert post["csrf"] == "csrf_from_user_edit_88"
        assert post["origin"] == "https://www.goodreads.com"
        assert "_session_id2=rotated_456" in post["cookie"]
    assert "_session_id2=rotated_456" in db.get_goodreads_config()["cookie_header"]
    assert "ccsid=initial" in db.get_goodreads_config()["cookie_header"]

    # Finish + rating=5 when /review/update 404s -> falls back to POST /review/rate/2165
    res_fin = await svc.sync_reading_event(partial_md5="md5_rot", percentage=100.0, finished=True, rating=5)
    assert res_fin["status"] == "synced"
    assert res_fin["mapping"]["last_synced_shelf"] == "read"
    assert any(p["path"] == "/review/rate/2165" and p["data"].get("rating") == "5" for p in seen_posts)

    # 3: Single POST returning 403 while /user/edit is still valid keeps session_valid=True and queues pending
    post_returns_403["flag"] = True
    res2 = await svc.sync_reading_event(partial_md5="md5_rot", percentage=35.0, rating=4, force=True)
    assert res2["status"] == "queued"
    assert db.get_goodreads_config()["session_valid"] is True
    pending = db.list_goodreads_queue(statuses=["pending"])
    assert len(pending) == 1
    assert len(db.list_goodreads_queue(statuses=["needs_auth"])) == 0


def test_goodreads_shelf_match_date_read_edition_switcher_and_librarian_metadata(tmp_path, auth_client, monkeypatch):
    asyncio.run(_run_goodreads_shelf_match_date_read_edition_switcher_and_librarian_metadata(tmp_path, auth_client, monkeypatch))


async def _run_goodreads_shelf_match_date_read_edition_switcher_and_librarian_metadata(tmp_path, auth_client, monkeypatch):
    # 1. Verify currently-reading shelf matching BEFORE /search prevents duplicate edition matching
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="182948353",
        user_name="Daniel W",
        session_valid=True,
    )
    # Seed want-to-read cache with an unrelated dummy item so it stays non-empty and doesn't trigger a to-read fetch
    db.replace_goodreads_want_to_read([{"goodreads_book_id": "111", "title": "Anden bog", "author": "X"}])

    search_called = {"flag": False}
    date_posts: list[dict] = []

    shelf_html = """
    <html><head><meta name="csrf-token" content="csrf_tok_abc"></head>
    <body>
      <table id="books"><tbody id="booksBody">
        <tr id="review_9143105387" class="bookalike review">
          <td class="field title"><div class="value"><a href="/book/show/91316240-nybyggere" title="Nybyggere">Nybyggere</a></div></td>
          <td class="field author"><a href="/author/show/1">Moberg, Vilhelm</a></td>
          <td class="field date_read"><div class="value">
            <a href="#" onclick="reviewEditor.summon(this, 91316240, 'read_at', {value: {}, reading_session_id: &quot;amzn1.gr.reading_session.v1.test-session-123&quot;}); return false;">[edit]</a>
          </div></td>
        </tr>
      </tbody></table>
    </body></html>
    """

    rid_ext, sess_ext = extract_review_and_session_from_shelf_html(shelf_html, "91316240")
    assert rid_ext == "9143105387"
    assert sess_ext == "amzn1.gr.reading_session.v1.test-session-123"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/search":
            search_called["flag"] = True
            return httpx.Response(200, text="<html></html>")
        if path.startswith("/review/list/182948353"):
            if "shelf=currently-reading" in str(request.url) or "shelf=read" in str(request.url):
                return httpx.Response(200, text=shelf_html)
            return httpx.Response(200, text="<html><body><table id='books'><tbody></tbody></table></body></html>")
        if path.startswith("/book/show/91316240"):
            return httpx.Response(
                200,
                text='<html><head><meta name="csrf-token" content="csrf_tok_abc"></head><body><script type="application/ld+json">{"@type":"Book","name":"Nybyggere","numberOfPages":310,"author":[{"name":"Vilhelm Moberg"}]}</script></body></html>',
            )
        if path.startswith("/review/edit/"):
            return httpx.Response(
                200,
                text='<html><head><title>Sign in</title></head><body><form name="ap_signin_form" action="/user/sign_in">Sign in</form></body></html>',
                request=httpx.Request("GET", "https://www.goodreads.com/user/sign_in"),
            )
        if request.method == "POST" and path.startswith("/review/update/"):
            parsed = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(request.content.decode("utf-8")).items()}
            if parsed.get("_method") == "put":
                return httpx.Response(404, text="Not Found")
            date_posts.append({"path": path, **parsed})
            return httpx.Response(200, json={"object": {"id": 9143105387}})
        if request.method == "POST":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, text="Not Found")

    svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(handler),
        date_provider=lambda: "2026-12-02",
    )

    # 2. Finishing Nybyggere matches currently-reading shelf without /search and sets date_read via POST /review/update/{book_id}
    res = await svc.sync_reading_event(
        partial_md5="md5_nybyggere",
        title="Nybyggere",
        author="Vilhelm Moberg",
        percentage=100.0,
        finished=True,
        event_date="2026-11-28",
    )
    assert res["status"] == "synced"
    assert search_called["flag"] is False
    assert res["mapping"]["goodreads_book_id"] == "91316240"
    assert res["mapping"]["match_source"] == "currently-reading_shelf"
    assert len(date_posts) == 1
    assert date_posts[0]["path"] == "/review/update/91316240"
    assert date_posts[0]["format"] == "json"
    assert date_posts[0]["view"] == "table"
    assert date_posts[0]["reading_session_id"] == "amzn1.gr.reading_session.v1.test-session-123"
    assert date_posts[0]["review[read_at(1i)]"] == "2026"
    assert date_posts[0]["review[read_at(2i)]"] == "11"
    assert date_posts[0]["review[read_at(3i)]"] == "28"

    # 3. Edition switcher endpoint reopens a matched mapping into needs_review with candidates
    import ordpresse.web.routers.goodreads as gr_router
    app_db = Database()
    prev_cfg = app_db.get_goodreads_config()
    app_mock = MockGoodreadsRouter()
    app_svc = GoodreadsSyncService(transport=httpx.MockTransport(app_mock.handler))
    monkeypatch.setattr(gr_router, "goodreads_service", app_svc)
    app_db.save_goodreads_config(enabled=True, cookie_header="session-id=ok", user_id="424242")
    app_db.upsert_goodreads_mapping({
        "partial_md5": "md5_switch_test",
        "title": "Dune",
        "author": "Frank Herbert",
        "goodreads_book_id": "101",
        "status": "matched",
    })
    try:
        switch_resp = auth_client.post("/api/v1/goodreads/mappings/md5_switch_test/search", json={"query": ""})
        assert switch_resp.status_code == 200
        sw_data = switch_resp.json()
        assert sw_data["status"] == "needs_review"
        assert len(sw_data["candidates"]) >= 1
        assert app_db.get_goodreads_mapping(book_key="md5_switch_test")["status"] == "needs_review"
    finally:
        app_db.delete_goodreads_mapping("md5_switch_test")
        app_db.save_goodreads_config(
            enabled=prev_cfg["enabled"],
            cookie_header=prev_cfg["cookie_header"],
            user_id=prev_cfg["user_id"],
            session_valid=prev_cfg["session_valid"],
        )

    # 4. Librarian EPUB metadata extraction endpoint returns clean OPF fields
    from ordpresse.services.opds_service import get_books_dir
    epub_buf = io.BytesIO()
    with zipfile.ZipFile(epub_buf, "w") as zf:
        zf.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>')
        zf.writestr("OEBPS/cover.jpg", b"\xff\xd8\xff\xe0cover")
        zf.writestr(
            "OEBPS/content.opf",
            """<?xml version="1.0" encoding="utf-8"?>
            <package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/">
              <metadata>
                <dc:title>Udvandrerne</dc:title>
                <dc:creator>Vilhelm Moberg</dc:creator>
                <dc:identifier>urn:isbn:9788702325416</dc:identifier>
                <dc:publisher>Gyldendal</dc:publisher>
                <dc:date>2020-05-14T00:00:00Z</dc:date>
                <dc:language>da</dc:language>
                <dc:description>&lt;p&gt;Klassisk &lt;strong&gt;svensk&lt;/strong&gt; roman.&lt;/p&gt;</dc:description>
                <meta name="cover" content="cover-img" />
              </metadata>
            </package>""",
        )
    test_md5 = "aabbccddeeff00112233445566778899"
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)
    test_fn = "Udvandrerne - Vilhelm Moberg (test_librarian).epub"
    (books_dir / test_fn).write_bytes(epub_buf.getvalue())
    app_db.save_downloaded_book(
        md5=test_md5,
        title="Udvandrerne",
        author="Vilhelm Moberg",
        filename=test_fn,
        size_bytes=len(epub_buf.getvalue()),
        download_source="test",
    )
    try:
        lib_resp = auth_client.get(f"/api/books/{test_md5}/librarian-metadata")
        assert lib_resp.status_code == 200
        meta = lib_resp.json()
        assert meta["title"] == "Udvandrerne"
        assert meta["author"] == "Vilhelm Moberg"
        assert meta["isbn13"] == "9788702325416"
        assert meta["publisher"] == "Gyldendal"
        assert meta["pub_date"] == "2020-05-14"
        assert meta["language"] == "da"
        assert meta["description"] == "Klassisk svensk roman."
        assert meta["has_cover"] is True
        assert "ISBN-13: 9788702325416" in meta["formatted_text"]
    finally:
        app_db.delete_downloaded_book(test_md5)
        (books_dir / test_fn).unlink(missing_ok=True)


def test_goodreads_edition_rebind_and_missing_shelf_self_healing(tmp_path):
    asyncio.run(_run_goodreads_edition_rebind_and_missing_shelf_self_healing(tmp_path))


async def _run_goodreads_edition_rebind_and_missing_shelf_self_healing(tmp_path):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="182948353",
        user_name="Daniel W",
        session_valid=True,
    )
    db.upsert_reading_progress(
        partial_md5="cc79b7e171529ef021dce543cb014dde",
        title="Nybyggere",
        author="Vilhelm Moberg",
        percentage=43.13,
        device_name="KindlePaperWhite5",
    )
    db.upsert_goodreads_mapping({
        "partial_md5": "cc79b7e171529ef021dce543cb014dde",
        "title": "Nybyggere",
        "author": "Vilhelm Moberg",
        "goodreads_book_id": "26040187",
        "goodreads_review_id": "9148671716",
        "matched_title": "Nybyggere (Utvandrerne #2, part 2 of 2)",
        "last_synced_shelf": "currently-reading",
        "last_synced_pct": 30.0,
        "status": "matched",
    })

    shelf_books_in_cr = {"26040187"}
    posts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/book/show/91316240"):
            return httpx.Response(
                200,
                text=(
                    '<html><head><meta name="csrf-token" content="csrf_rebind"></head>'
                    '<body><script type="application/ld+json">{"@type":"Book","name":"Nybyggere (Danish Edition)"}</script></body></html>'
                ),
            )
        if path.startswith("/review/list/182948353"):
            rows_html = ""
            if "91316240" in shelf_books_in_cr:
                rows_html = (
                    '<tr id="review_999111" class="bookalike">'
                    '<td class="field title"><a href="/book/show/91316240">Nybyggere (Danish Edition)</a></td>'
                    "</tr>"
                )
            elif "26040187" in shelf_books_in_cr:
                rows_html = (
                    '<tr id="review_9148671716" class="bookalike">'
                    '<td class="field title"><a href="/book/show/26040187">Nybyggere</a></td>'
                    "</tr>"
                )
            return httpx.Response(200, text=f'<html><body><table id="books"><tbody id="booksBody">{rows_html}</tbody></table></body></html>')
        if request.method == "POST":
            parsed = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(request.content.decode("utf-8")).items()}
            posts.append({"path": path, "data": parsed})
            if path == "/shelf/add_to_shelf" and parsed.get("name") == "currently-reading":
                shelf_books_in_cr.add(parsed.get("book_id", ""))
                return httpx.Response(200, json={"review_id": "999111"})
            if path.startswith("/review/update/"):
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, text="Not Found")

    svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(handler),
        date_provider=lambda: "2026-12-05",
    )

    # 1. Rebinding from 26040187 -> 91316240 clears stale sync state and syncs 43.13% onto currently-reading
    res1 = await svc.bind_manual_edition(
        book_key="cc79b7e171529ef021dce543cb014dde",
        goodreads_book_id="91316240",
    )
    assert res1["status"] == "matched"
    m1 = res1["mapping"]
    assert m1["goodreads_book_id"] == "91316240"
    assert m1["last_synced_shelf"] == "currently-reading"
    assert m1["last_synced_pct"] == pytest.approx(43.13)
    assert m1["goodreads_review_id"] == "999111"
    assert any(
        p["path"] == "/shelf/add_to_shelf"
        and p["data"].get("book_id") == "91316240"
        and p["data"].get("name") == "currently-reading"
        for p in posts
    )
    assert any(
        p["path"] == "/user_status"
        and p["data"].get("user_status[book_id]") == "91316240"
        and p["data"].get("user_status[percent]") == "43"
        for p in posts
    )

    # 2. Self-healing when local mapping thinks 91316240 is on currently-reading, but Goodreads shelf lacks it
    posts.clear()
    shelf_books_in_cr.discard("91316240")
    res2 = await svc.sync_reading_event(
        partial_md5="cc79b7e171529ef021dce543cb014dde",
        title="Nybyggere",
        author="Vilhelm Moberg",
        percentage=45.0,
        force=True,
    )
    assert res2["status"] == "synced"
    assert "91316240" in shelf_books_in_cr
    assert any(
        p["path"] == "/shelf/add_to_shelf"
        and p["data"].get("book_id") == "91316240"
        and p["data"].get("name") == "currently-reading"
        for p in posts
    )
    assert any(
        p["path"] == "/user_status"
        and p["data"].get("user_status[book_id]") == "91316240"
        and p["data"].get("user_status[percent]") == "45"
        for p in posts
    )


def test_luajit21_kosync_2pct_auto_sync_threshold(tmp_path, client):
    """Auto-sync (close/suspend) skips books below 2.0%, while manual interactive Push still works."""
    spec = importlib.util.spec_from_file_location("test_lua_vm_v160", Path(__file__).parent / "test_lua_vm_v160.py")
    assert spec and spec.loader
    vm_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vm_mod)
    KOReaderTestEnv = vm_mod.KOReaderTestEnv

    db = Database()
    api_key, _ = db.create_api_key("Kindle 2pct Threshold")
    env = KOReaderTestEnv(tmp_path, client=client, api_key=api_key, device_name="Kindle 2pct")

    recorded_reqs: list[tuple[str, str]] = []
    orig_request = client.request

    def tracking_request(method, url, *args, **kwargs):
        recorded_reqs.append((str(method), str(url)))
        return orig_request(method, url, *args, **kwargs)

    client.request = tracking_request
    try:
        kosync_cls = env.lua.eval('dofile("src/ordpresse/vendor/ordpresse-kosync.koplugin/main.lua")')
        pct_holder = [0.01]  # 1.0% (below 2.0%)
        inst = kosync_cls.new(kosync_cls, env.lua.table_from({
            "ui": env.lua.table_from({
                "document": env.lua.table_from({"file": "/books/hurtig_tjek.epub"}),
                "doc_props": env.lua.table_from({"display_title": "Hurtig Tjek", "authors": "Test Forfatter"}),
                "rolling": env.lua.table_from({"getLastPercent": lambda *a: pct_holder[0]}),
            }),
        }))

        assert inst.shouldAutoSync(inst, env.lua.table_from({"percentage": 0.5})) is False
        assert inst.shouldAutoSync(inst, env.lua.table_from({"percentage": 1.9})) is False
        assert inst.shouldAutoSync(inst, env.lua.table_from({"percentage": 2.0})) is True
        assert inst.shouldAutoSync(inst, env.lua.table_from({"percentage": 15.0})) is True

        # Non-interactive close/suspend at 1.0% -> 0 HTTP requests, 0 offline queue items
        inst.pushProgress(inst, False, True)
        inst.onCloseDocument(inst)
        inst.onSuspend(inst)
        assert recorded_reqs == []
        assert inst.getOfflineQueueCount(inst) == 0

        # Manual interactive Push at 1.0% STILL works
        inst.pushProgress(inst, True, False)
        assert len(recorded_reqs) == 1
        assert recorded_reqs[0][0] == "PUT"
        assert "/api/v1/koreader/sync/progress" in recorded_reqs[0][1]
        assert "[✓] Læseposition gemt (1.0 %)." in str(env.shown_widgets[-1]["widget"]["text"])

        # Auto-sync at >= 2.0% pushes normally
        pct_holder[0] = 0.025  # 2.5%
        inst.pushProgress(inst, False, True)
        assert len(recorded_reqs) == 2
    finally:
        client.request = orig_request


def test_crosspoint_sync_skips_goodreads_below_start_threshold(tmp_path):
    asyncio.run(_run_crosspoint_sync_skips_goodreads_below_start_threshold(tmp_path))


async def _run_crosspoint_sync_skips_goodreads_below_start_threshold(tmp_path):
    db = _isolated_db(tmp_path)
    now_ts = int(time.time())
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="424242",
        session_valid=True,
        crosspoint_enabled=True,
        crosspoint_username="daniel",
        crosspoint_auth_key="abcd" * 8,
        start_threshold_pct=2.0,
    )
    db.upsert_goodreads_mapping({
        "partial_md5": "doc_1pct",
        "title": "Kort Kig Bog",
        "author": "Test Forfatter",
        "goodreads_book_id": "555",
        "status": "matched",
    })

    gr_mock = MockGoodreadsRouter()
    gr_svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(gr_mock.handler),
        date_provider=lambda: "2026-12-06",
    )

    remote_pct = [0.01]  # 1.0% first, then 2.5%

    def cp_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "document": "doc_1pct",
                        "title": "Kort Kig Bog",
                        "authors": "Test Forfatter",
                        "percentage": remote_pct[0],
                        "status": "reading",
                        "device": "Kindle",
                        "timestamp": now_ts if remote_pct[0] < 0.02 else now_ts + 60,
                    }
                ]
            },
        )

    cp_svc = CrossPointSyncService(db=db, transport=httpx.MockTransport(cp_handler))
    res1 = await cp_svc.poll_and_sync(gr_svc, now_ts=now_ts)
    assert res1["synced_to_goodreads"] == 0
    assert gr_mock.posts == []

    remote_pct[0] = 0.025  # 2.5% -> reaches >= 2.0%
    res2 = await cp_svc.poll_and_sync(gr_svc, now_ts=now_ts + 60)
    assert res2["synced_to_goodreads"] == 1
    assert len(gr_mock.posts) >= 1


def test_smart_auto_sync_rules_wtr_session_pdf_and_force(tmp_path):
    asyncio.run(_run_smart_auto_sync_rules_wtr_session_pdf_and_force(tmp_path))


async def _run_smart_auto_sync_rules_wtr_session_pdf_and_force(tmp_path):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="424242",
        session_valid=True,
    )
    db.replace_goodreads_want_to_read([
        {
            "goodreads_book_id": "777111",
            "title": "Lykke-Per",
            "author": "Henrik Pontoppidan",
            "isbn13": "9788702325416",
        }
    ])

    mock = MockGoodreadsRouter()
    svc = GoodreadsSyncService(
        db=db,
        transport=httpx.MockTransport(mock.handler),
        date_provider=lambda: "2026-12-09",
    )

    # 1. < 10% non-WTR short session -> skipped before Goodreads HTTP or mapping creation
    r_skip = await svc.sync_reading_event(
        partial_md5="md5_emil_peek",
        title="Emil fra Lønneberg",
        author="Astrid Lindgren",
        percentage=5.0,
        session_seconds=30,
    )
    assert r_skip["status"] == "skipped"
    assert r_skip["reason"] == "below_threshold"
    assert mock.posts == []
    assert db.get_goodreads_mapping(partial_md5="md5_emil_peek") is None

    # 2. Want-to-Read book at 4% -> syncs automatically
    r_wtr = await svc.sync_reading_event(
        partial_md5="md5_lykke_wtr",
        title="Lykke-Per",
        author="Henrik Pontoppidan",
        percentage=4.0,
        session_seconds=20,
    )
    assert r_wtr["status"] == "synced"
    assert any(p["path"] == "/user_status" and p["data"]["user_status[percent]"] == "4" for p in mock.posts)

    # 3. KOReader session >= 300s at 4% -> syncs automatically
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_long_sess",
        "title": "Dune",
        "author": "Frank Herbert",
        "goodreads_book_id": "102",
        "status": "matched",
    })
    r_sess = await svc.sync_reading_event(
        partial_md5="md5_long_sess",
        title="Dune",
        author="Frank Herbert",
        percentage=4.0,
        session_seconds=320,
    )
    assert r_sess["status"] == "synced"
    assert r_sess["shelf"] == "currently-reading"

    # 4. PDF book follows exact same rule (>= 10% -> syncs automatically)
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_pdf_book",
        "title": "Sebastian Klein - [PDF] Verdens farligste fortidsøgler",
        "author": "Sebastian Klein",
        "goodreads_book_id": "102",
        "status": "matched",
    })
    r_pdf = await svc.sync_reading_event(
        partial_md5="md5_pdf_book",
        title="Sebastian Klein - [PDF] Verdens farligste fortidsøgler",
        author="Sebastian Klein",
        percentage=12.0,
    )
    assert r_pdf["status"] == "synced"
    assert r_pdf["shelf"] == "currently-reading"

    # 5. Manual force=True at 1% starts reading and posts 1%
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_force_1pct",
        "title": "Mio, min Mio",
        "author": "Astrid Lindgren",
        "goodreads_book_id": "102",
        "status": "matched",
    })
    r_force = await svc.sync_reading_event(
        partial_md5="md5_force_1pct",
        title="Mio, min Mio",
        author="Astrid Lindgren",
        percentage=1.0,
        force=True,
    )
    assert r_force["status"] == "synced"
    assert any(p["path"] == "/user_status" and p["data"]["user_status[percent]"] == "1" for p in mock.posts)


def test_unified_books_api_dedup_and_book_actions(auth_client, monkeypatch):
    import ordpresse.web.routers.goodreads as gr_router

    db = Database()
    prev_cfg = db.get_goodreads_config()
    now_ts = int(time.time())
    mock = MockGoodreadsRouter()
    test_gr_svc = GoodreadsSyncService(
        transport=httpx.MockTransport(mock.handler),
        date_provider=lambda: "2026-12-09",
    )
    monkeypatch.setattr(gr_router, "goodreads_service", test_gr_svc)
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="424242",
        session_valid=True,
        start_threshold_pct=10.0,
    )

    test_keys = [
        "test_uni_reading",
        "test_uni_finished",
        "test_uni_ignored",
        "test_uni_local_cp",
        "test_uni_old_cp",
        "test_uni_koreader_only",
    ]
    try:
        # 1. Active reading book (mapping + CrossPoint + mirrored reading_progress -> deduplicated to 1)
        db.upsert_goodreads_mapping({
            "partial_md5": "test_uni_reading",
            "title": "Nybyggere",
            "author": "Vilhelm Moberg",
            "goodreads_book_id": "102",
            "matched_title": "Nybyggere",
            "last_synced_shelf": "currently-reading",
            "last_synced_pct": 80.0,
            "status": "matched",
        })
        db.upsert_crosspoint_snapshot({
            "document": "test_uni_reading",
            "title": "Nybyggere",
            "authors": "Vilhelm Moberg",
            "percentage": 80.0,
            "status": "reading",
            "device": "CrossPoint",
            "remote_timestamp": now_ts - 60,
            "synced_to_goodreads": 1,
        })
        db.upsert_reading_progress(
            partial_md5="test_uni_reading",
            title="Nybyggere",
            author="Vilhelm Moberg",
            percentage=80.0,
            device_name="CrossPoint",
        )

        # 2. Finished book -> ui_section == "finished"
        db.upsert_goodreads_mapping({
            "partial_md5": "test_uni_finished",
            "title": "Mod nye hjem",
            "author": "Vilhelm Moberg",
            "goodreads_book_id": "102",
            "matched_title": "Mod nye hjem",
            "last_synced_shelf": "read",
            "last_synced_pct": 100.0,
            "finished_at": "2026-11-28",
            "status": "matched",
        })

        # 3. Ignored book (with bound edition) -> ui_section == "ignored"
        db.upsert_goodreads_mapping({
            "partial_md5": "test_uni_ignored",
            "title": "Pippi Langstrømpe",
            "author": "Astrid Lindgren",
            "goodreads_book_id": "102",
            "status": "ignored",
        })

        # 4. Unmapped CrossPoint book at 5% -> ui_section == "local" with below_threshold
        db.upsert_crosspoint_snapshot({
            "document": "test_uni_local_cp",
            "title": "Emil fra Lønneberg",
            "authors": "Astrid Lindgren",
            "percentage": 5.0,
            "status": "reading",
            "device": "CrossPoint",
            "remote_timestamp": now_ts - 120,
            "synced_to_goodreads": 0,
        })

        # 5. Old finished CrossPoint book -> ui_section == "local" with old_baseline
        db.upsert_crosspoint_snapshot({
            "document": "test_uni_old_cp",
            "title": "Opbrud fra bygden",
            "authors": "Vilhelm Moberg",
            "percentage": 72.0,
            "status": "finished",
            "device": "KindlePaperWhite5",
            "remote_timestamp": now_ts - (14 * 86400),
            "synced_to_goodreads": 0,
        })

        # 6. KOReader-only book at 1% -> ui_section == "local" with just_opened & source == "KOReader"
        db.upsert_reading_progress(
            partial_md5="test_uni_koreader_only",
            title="Mio, min Mio",
            author="Astrid Lindgren",
            percentage=1.0,
            device_name="KindleKOReader",
        )

        st_res = auth_client.get("/api/v1/goodreads/status")
        assert st_res.status_code == 200
        payload = st_res.json()
        assert "books" in payload
        assert "smart_sync_rules" in payload
        by_key = {b["book_key"]: b for b in payload["books"]}

        assert by_key["test_uni_reading"]["ui_section"] == "reading"
        assert by_key["test_uni_reading"]["source"] == "CrossPoint Sync"
        assert by_key["test_uni_finished"]["ui_section"] == "finished"
        assert by_key["test_uni_ignored"]["ui_section"] == "ignored"
        assert by_key["test_uni_local_cp"]["ui_section"] == "local"
        assert by_key["test_uni_local_cp"]["reason_code"] == "below_threshold"
        assert by_key["test_uni_old_cp"]["ui_section"] == "local"
        assert by_key["test_uni_old_cp"]["reason_code"] == "old_baseline"
        assert by_key["test_uni_koreader_only"]["ui_section"] == "local"
        assert by_key["test_uni_koreader_only"]["source"] == "KOReader"
        assert by_key["test_uni_koreader_only"]["reason_code"] == "just_opened"

        # Ignore an unmapped local book & verify queued items are cleared
        db.enqueue_goodreads_sync("test_uni_local_cp", "sync_progress", {"partial_md5": "test_uni_local_cp"}, status="needs_match")
        ign_res = auth_client.post(
            "/api/v1/goodreads/books/ignore",
            json={
                "book_key": "test_uni_local_cp",
                "partial_md5": "test_uni_local_cp",
                "title": "Emil fra Lønneberg",
                "author": "Astrid Lindgren",
            },
        )
        assert ign_res.status_code == 200
        assert db.get_goodreads_mapping(book_key="test_uni_local_cp")["status"] == "ignored"
        assert not any(q["book_key"] == "test_uni_local_cp" for q in db.list_goodreads_queue(statuses=["needs_match"]))

        # Restore unbound ignored book -> deleted back to local
        rest_local = auth_client.post(
            "/api/v1/goodreads/books/restore",
            json={"book_key": "test_uni_local_cp"},
        )
        assert rest_local.status_code == 200
        assert rest_local.json()["restored_to"] == "local"
        assert db.get_goodreads_mapping(book_key="test_uni_local_cp") is None

        # Restore bound ignored book -> restored to matched
        rest_bound = auth_client.post(
            "/api/v1/goodreads/books/restore",
            json={"book_key": "test_uni_ignored"},
        )
        assert rest_bound.status_code == 200
        assert rest_bound.json()["restored_to"] == "matched"
        assert db.get_goodreads_mapping(book_key="test_uni_ignored")["status"] == "matched"

        # Force-sync a local 1% KOReader book (pre-mapped to Dune 102)
        db.upsert_goodreads_mapping({
            "partial_md5": "test_uni_koreader_only",
            "title": "Mio, min Mio",
            "author": "Astrid Lindgren",
            "goodreads_book_id": "102",
            "status": "matched",
        })
        sync_res = auth_client.post(
            "/api/v1/goodreads/books/sync",
            json={
                "book_key": "test_uni_koreader_only",
                "partial_md5": "test_uni_koreader_only",
                "title": "Mio, min Mio",
                "author": "Astrid Lindgren",
                "percentage": 1.0,
            },
        )
        assert sync_res.status_code == 200
        assert sync_res.json()["status"] == "synced"
        assert any(p["path"] == "/user_status" and p["data"]["user_status[percent]"] == "1" for p in mock.posts)
    finally:
        with db._write_lock:
            with db.cache_conn as conn:
                for k in test_keys:
                    conn.execute("DELETE FROM goodreads_book_mappings WHERE book_key = ? OR partial_md5 = ?", (k, k))
                    conn.execute("DELETE FROM crosspoint_snapshots WHERE document = ?", (k,))
                    conn.execute("DELETE FROM reading_progress WHERE book_key = ? OR partial_md5 = ?", (k, k))
                    conn.execute("DELETE FROM goodreads_sync_queue WHERE book_key = ?", (k,))
        db.save_goodreads_config(
            enabled=prev_cfg["enabled"],
            cookie_header=prev_cfg["cookie_header"],
            user_id=prev_cfg["user_id"],
            session_valid=prev_cfg["session_valid"],
            start_threshold_pct=prev_cfg["start_threshold_pct"],
        )


def test_goodreads_smart_sync_migration_upgrades_default_2pct_once(tmp_path):
    import sqlite3

    # 1. Legacy DB with old 2.0% default -> upgraded once to 10.0%
    legacy_cache = tmp_path / "legacy_cache.sqlite3"
    conn = sqlite3.connect(legacy_cache)
    conn.execute(
        """
        CREATE TABLE goodreads_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER NOT NULL DEFAULT 0,
            cookie_header TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            user_name TEXT NOT NULL DEFAULT '',
            session_valid INTEGER NOT NULL DEFAULT 0,
            last_verified_at TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            notify_webhook_url TEXT NOT NULL DEFAULT '',
            min_progress_delta REAL NOT NULL DEFAULT 5.0,
            start_threshold_pct REAL NOT NULL DEFAULT 2.0,
            finish_threshold_pct REAL NOT NULL DEFAULT 98.0,
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute("INSERT INTO goodreads_config (id, enabled, start_threshold_pct) VALUES (1, 1, 2.0)")
    conn.commit()
    conn.close()

    db = Database(datasets_path=tmp_path / "datasets.sqlite3", cache_path=legacy_cache)
    assert db.get_goodreads_config()["start_threshold_pct"] == pytest.approx(10.0)

    # Once migrated, explicit user override back to 2.0 is preserved on reopen
    db.save_goodreads_config(start_threshold_pct=2.0)
    db.close()
    db_reopened = Database(datasets_path=tmp_path / "datasets.sqlite3", cache_path=legacy_cache)
    assert db_reopened.get_goodreads_config()["start_threshold_pct"] == pytest.approx(2.0)
    db_reopened.close()

    # 2. Legacy DB with custom 6.0% -> preserved during migration
    custom_cache = tmp_path / "custom_cache.sqlite3"
    conn2 = sqlite3.connect(custom_cache)
    conn2.execute(
        """
        CREATE TABLE goodreads_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER NOT NULL DEFAULT 0,
            cookie_header TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            user_name TEXT NOT NULL DEFAULT '',
            session_valid INTEGER NOT NULL DEFAULT 0,
            last_verified_at TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            notify_webhook_url TEXT NOT NULL DEFAULT '',
            min_progress_delta REAL NOT NULL DEFAULT 5.0,
            start_threshold_pct REAL NOT NULL DEFAULT 2.0,
            finish_threshold_pct REAL NOT NULL DEFAULT 98.0,
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn2.execute("INSERT INTO goodreads_config (id, enabled, start_threshold_pct) VALUES (1, 1, 6.0)")
    conn2.commit()
    conn2.close()

    db_custom = Database(datasets_path=tmp_path / "datasets2.sqlite3", cache_path=custom_cache)
    assert db_custom.get_goodreads_config()["start_threshold_pct"] == pytest.approx(6.0)
    db_custom.close()


def test_goodreads_read_statuses_404_missing_review_id_and_reread_fallback(tmp_path):
    """Live bug regression: /read_statuses returning HTTP 404 or missing review_id must NOT block progress/finish sync."""
    asyncio.run(_run_goodreads_read_statuses_404_and_reread_fallback(tmp_path))


async def _run_goodreads_read_statuses_404_and_reread_fallback(tmp_path):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(enabled=True, cookie_header="session-id=ok", user_id="424242", session_valid=True)
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_404_new",
        "title": "Mumifars erindringsbog",
        "author": "Tove Jansson",
        "goodreads_book_id": "224538",
        "status": "matched",
    })
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_404_rr",
        "title": "Guld og vand",
        "author": "Vilhelm Moberg",
        "goodreads_book_id": "55376107",
        "status": "matched",
    })

    posts: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET":
            if path == "/book/show/224538":
                return httpx.Response(200, text='<html><head><meta name="csrf-token" content="tok123"></head><body><h1>Mumifars erindringsbog</h1></body></html>')
            if path == "/book/show/55376107":
                return httpx.Response(200, text='<html><head><meta name="csrf-token" content="tok123"></head><body><span data-testid="shelfStatus">Read</span><h1>Guld og vand</h1></body></html>')
            if path.startswith("/review/list/"):
                # Simulate Goodreads HTTP 202 anti-bot challenge on shelf list
                return httpx.Response(202, text="<html><script>window.awsWafCookieDomainList=[]</script></html>")
            return httpx.Response(404, text="not found")

        from urllib.parse import parse_qs
        raw_body = request.content.decode("utf-8", errors="ignore")
        form = {k: v[0] for k, v in parse_qs(raw_body).items()}
        posts.append((path, form))
        if path == "/read_statuses":
            return httpx.Response(404, text="not found")
        if path == "/shelf/add_to_shelf":
            return httpx.Response(200, text='{"ok": true}')
        if path == "/user_status":
            return httpx.Response(200, text='{"ok": true}')
        if path.startswith("/review/update/"):
            return httpx.Response(200, text='{"ok": true}')
        if path.startswith("/review/rate/"):
            return httpx.Response(200, text='{"ok": true}')
        return httpx.Response(404, text="not found")

    svc = GoodreadsSyncService(db=db, transport=httpx.MockTransport(handler), date_provider=lambda: "2026-12-29")

    # 1. Start reading with NO review_id -> must NOT call /read_statuses, must send /shelf/add_to_shelf + /user_status
    res_start = await svc.sync_reading_event(partial_md5="md5_404_new", percentage=24.9)
    assert res_start["status"] == "synced"
    assert res_start["shelf"] == "currently-reading"
    assert res_start["percentage"] == pytest.approx(24.9)
    assert not any(p == "/read_statuses" for p, _ in posts)
    assert any(p == "/shelf/add_to_shelf" and d.get("name") == "currently-reading" for p, d in posts)
    assert any(p == "/user_status" and d.get("user_status[percent]") == "25" for p, d in posts)

    # 2. Finish with NO review_id -> must NOT call /read_statuses, must persist shelf=read & rating fallback
    posts.clear()
    res_fin = await svc.sync_reading_event(partial_md5="md5_404_new", percentage=100.0, finished=True, rating=5)
    assert res_fin["status"] == "synced"
    assert res_fin["shelf"] == "read"
    assert not any(p == "/read_statuses" for p, _ in posts)
    assert any(p == "/shelf/add_to_shelf" and d.get("name") == "read" for p, d in posts)
    assert any(p == "/review/rate/224538" and d.get("rating") == "5" for p, d in posts)

    # 3. Reread where /read_statuses returns 404 -> falls back gracefully to shelf + date + /user_status
    posts.clear()
    res_rr = await svc.sync_reading_event(partial_md5="md5_404_rr", percentage=40.8)
    assert res_rr["status"] == "synced"
    assert res_rr["is_reread"] is True
    assert any(p == "/read_statuses" for p, _ in posts)
    assert any(p == "/shelf/add_to_shelf" and d.get("name") == "currently-reading" for p, d in posts)
    assert any(p == "/user_status" and d.get("user_status[percent]") == "41" for p, d in posts)
    db.close()


def test_goodreads_post_202_queue_coalescing_backoff_and_debounced_stats(tmp_path, monkeypatch):
    """Regression tests for _gr_post HTTP 202 guard, finish coalescing, backoff in flush_queue/CrossPoint, and debounced counter."""
    asyncio.run(_run_goodreads_post_202_queue_coalescing_backoff_and_debounced_stats(tmp_path, monkeypatch))


async def _run_goodreads_post_202_queue_coalescing_backoff_and_debounced_stats(tmp_path, monkeypatch):
    db = _isolated_db(tmp_path)
    db.save_goodreads_config(
        enabled=True,
        cookie_header="session-id=ok",
        user_id="424242",
        session_valid=True,
        crosspoint_enabled=True,
        crosspoint_username="u",
        crosspoint_auth_key="0" * 32,
        finish_threshold_pct=90.0,
    )
    db.upsert_goodreads_mapping({
        "partial_md5": "md5_202",
        "title": "Blocked Book",
        "author": "Test Author",
        "goodreads_book_id": "999111",
        "status": "matched",
    })

    # 1. _gr_post HTTP 202 anti-bot must raise GoodreadsSyncError (queues instead of fake success)
    def waf_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text='<html><head><meta name="csrf-token" content="tok"></head><body><h1>Blocked Book</h1></body></html>')
        return httpx.Response(202, text="<html><script>window.awsWafCookieDomainList=[]</script></html>")

    svc = GoodreadsSyncService(db=db, transport=httpx.MockTransport(waf_handler), date_provider=lambda: "2026-12-29")
    res_waf = await svc.sync_reading_event(partial_md5="md5_202", percentage=30.0)
    assert res_waf["status"] == "queued"

    # 2. enqueue_goodreads_sync with event_type='finish' supersedes pending 'sync_progress'
    db.enqueue_goodreads_sync("bk_coal", "sync_progress", {"partial_md5": "bk_coal", "title": "Coalesce", "percentage": 94.0}, status="pending")
    db.enqueue_goodreads_sync("bk_coal", "finish", {"partial_md5": "bk_coal", "title": "Coalesce", "percentage": 100.0, "finished": True}, status="pending")
    q_coal = [it for it in db.list_goodreads_queue(statuses=["pending"]) if it["book_key"] == "bk_coal"]
    assert len(q_coal) == 1
    assert q_coal[0]["event_type"] == "finish"
    db.cache_conn.execute("DELETE FROM goodreads_sync_queue WHERE book_key = 'bk_coal'")
    db.cache_conn.commit()

    # 3. flush_queue(respect_backoff=True) defers recently retried items
    q_waf = [it for it in db.list_goodreads_queue(statuses=["pending"]) if it["book_key"] == "md5_202"][0]
    db.update_goodreads_queue_item(q_waf["id"], "pending", last_error="HTTP 202", increment_attempts=True)
    fl_defer = await svc.flush_queue(respect_backoff=True, now_ts=int(q_waf["created_at"]) + 60)
    assert fl_defer["sent"] == 0
    assert fl_defer["deferred"] >= 1

    # 4. CrossPoint poller respects backoff for unchanged failing book & does not count debounced as synced
    now_ts = 1_798_500_000
    db.upsert_crosspoint_snapshot({
        "document": "md5_202",
        "title": "Blocked Book",
        "authors": "Test Author",
        "filename": "blocked.epub",
        "percentage": 30.0,
        "status": "reading",
        "device": "CrossPoint",
        "remote_timestamp": now_ts,
        "synced_to_goodreads": 0,
    })
    db.cache_conn.execute(
        "UPDATE goodreads_sync_queue SET created_at = ? WHERE id = ?",
        (now_ts, q_waf["id"]),
    )
    db.cache_conn.commit()
    gr_calls = {"n": 0}

    class SpyGR:
        def is_book_in_want_to_read_cache(self, **kw):
            return False

        async def sync_reading_event(self, **kw):
            gr_calls["n"] += 1
            return {"status": "synced", "action": "debounced"}

    cp_items = [
        {"document": "md5_202", "title": "Blocked Book", "authors": "Test Author", "percentage": 0.30, "status": "reading", "timestamp": now_ts},
        {"document": "md5_deb", "title": "Debounced Book", "authors": "Deb Author", "percentage": 0.20, "status": "reading", "timestamp": now_ts},
    ]
    cp_svc = CrossPointSyncService(
        db=db,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"items": cp_items})),
    )
    cp_res = await cp_svc.poll_and_sync(SpyGR(), now_ts=now_ts + 30)
    assert gr_calls["n"] == 1  # only md5_deb called; md5_202 skipped due to backoff
    assert cp_res["synced_to_goodreads"] == 0  # debounced MUST NOT increment synced_to_goodreads

    # 5. sync_single_crosspoint_book_admin respects configured finish_threshold_pct (90.0)
    import ordpresse.web.routers.goodreads as gr_router
    from ordpresse.web.auth import create_session_token
    from ordpresse.web.app import app
    from starlette.testclient import TestClient

    db.upsert_crosspoint_snapshot({
        "document": "md5_92",
        "title": "Almost Done",
        "authors": "Fin Author",
        "filename": "done.epub",
        "percentage": 92.0,
        "status": "reading",
        "device": "CrossPoint",
        "remote_timestamp": now_ts,
        "synced_to_goodreads": 0,
    })
    captured: dict = {}

    async def fake_sync_ev(self, **kw):
        captured.update(kw)
        return {"status": "synced", "action": "finished"}

    monkeypatch.setattr(GoodreadsSyncService, "sync_reading_event", fake_sync_ev)
    monkeypatch.setattr(gr_router, "Database", lambda: db)
    # Prevent TestClient endpoint's `with Database()` from closing our handle early before assertion
    monkeypatch.setattr(db, "__exit__", lambda *a: None)
    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token())
    r_single = client.post("/api/v1/goodreads/crosspoint/books/md5_92/sync")
    assert r_single.status_code == 200
    assert captured["finished"] is True  # 92% >= configured finish_threshold_pct=90%
    db.close()


def test_parse_goodreads_avg_ratings_across_all_html_formats():
    from ordpresse.services.goodreads_sync import (
        parse_book_page_discovery_context,
        parse_goodreads_avg_rating,
        parse_want_to_read_html,
    )

    assert parse_goodreads_avg_rating("4.32") == 4.32
    assert parse_goodreads_avg_rating("4,15") == 4.15
    assert parse_goodreads_avg_rating(5) == 5.0
    assert parse_goodreads_avg_rating(0) is None
    assert parse_goodreads_avg_rating(-1.2) is None
    assert parse_goodreads_avg_rating(5.1) is None
    assert parse_goodreads_avg_rating(float("nan")) is None
    assert parse_goodreads_avg_rating(float("inf")) is None
    assert parse_goodreads_avg_rating(True) is None
    assert parse_goodreads_avg_rating("4.32 avg rating") is None

    # Want-to-Read shelf HTML with avg_rating
    wtr_html = """
    <html><body><table id="books"><tbody id="booksBody">
      <tr id="review_501" class="bookalike">
        <td class="field title"><a href="/book/show/777111-lykke-per">Lykke-Per</a></td>
        <td class="field author"><a href="/author/show/1">Pontoppidan, Henrik</a></td>
        <td class="field avg_rating"><div class="value">avg rating 4.21</div></td>
        <td class="field num_ratings"><div class="value">12,345</div></td>
      </tr>
      <tr id="review_502" class="bookalike">
        <td class="field title"><a href="/book/show/777222-no-rating">No Rating Book</a></td>
        <td class="field author"><a href="/author/show/2">Anon</a></td>
        <td class="field avg_rating"><div class="value">0.00</div></td>
        <td class="field num_ratings"><div class="value">0</div></td>
      </tr>
    </tbody></table></body></html>
    """
    wtr = parse_want_to_read_html(wtr_html)
    assert wtr[0]["avg_rating"] == 4.21
    assert wtr[0]["ratings_count"] == 12345
    assert wtr[1]["avg_rating"] is None

    # JSON-LD book page
    ld_html = """
    <html><head><script type="application/ld+json">
      {"@type": "Book", "name": "Dune", "aggregateRating": {"ratingValue": "4.27", "ratingCount": 1450000}}
    </script></head><body></body></html>
    """
    ld_info = parse_book_page_html(ld_html, fallback_book_id="44767458")
    assert ld_info["avg_rating"] == 4.27
    assert ld_info["ratings_count"] == 1450000
    ld_ctx = parse_book_page_discovery_context(ld_html, current_book_id="44767458")
    assert ld_ctx["avg_rating"] == 4.27
    assert ld_ctx["ratings_count"] == 1450000

    # Modern DOM ignores review card / relatedWorks ratings
    mod_html = """
    <html><body>
      <article class="ReviewCard"><div class="RatingStatistics__rating">1.11</div></article>
      <div data-testid="relatedWorks"><div class="RatingStatistics__rating">2.22</div></div>
      <div class="RatingStatistics__rating">4.51</div>
      <span data-testid="ratingsCount">98,765 ratings</span>
    </body></html>
    """
    mod_info = parse_book_page_html(mod_html, fallback_book_id="12345")
    assert mod_info["avg_rating"] == 4.51
    assert mod_info["ratings_count"] == 98765

    # Classic DOM
    classic_html = """
    <html><body>
      <span itemprop="ratingValue">3.94</span>
      <meta itemprop="ratingCount" content="42100"/>
    </body></html>
    """
    cl_info = parse_book_page_html(classic_html, fallback_book_id="999")
    assert cl_info["avg_rating"] == 3.94
    assert cl_info["ratings_count"] == 42100

    # __NEXT_DATA__ primary Book/Work only (never similarBooks!)
    next_html = """
    <html><head><script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "apolloState": {
            "Book:other": {"legacyId": 888, "stats": {"averageRating": 1.23, "ratingsCount": 10}},
            "Book:primary": {"legacyId": 555, "stats": {"averageRating": 4.18, "ratingsCount": 5500}},
            "ROOT_QUERY": {"getBookByLegacyId({\\"id\\":\\"555\\"})": {"__ref": "Book:primary"}}
          }
        }
      }
    }
    </script></head><body></body></html>
    """
    nx_info = parse_book_page_html(next_html, fallback_book_id="555")
    assert nx_info["avg_rating"] == 4.18
    assert nx_info["ratings_count"] == 5500

    # Search results: classic tableList + modern React cards without false-matching title "1984"
    search_classic = """
    <html><body><table class="tableList">
      <tr>
        <td>
          <a class="bookTitle" href="/book/show/61439040-1984">1984</a>
          <a class="authorName">George Orwell</a>
          <span class="minirating">4.19 avg rating — 4,800,000 ratings</span>
        </td>
      </tr>
      <tr>
        <td>
          <a class="bookTitle" href="/book/show/61439041-1984">1984 Annotated</a>
          <a class="authorName">George Orwell</a>
          <span>312 pages</span>
        </td>
      </tr>
    </table></body></html>
    """
    sc = parse_search_results_html(search_classic)
    assert sc[0]["avg_rating"] == 4.19
    assert sc[0]["ratings_count"] == 4800000
    assert sc[1]["avg_rating"] is None

    search_modern = """
    <html><body>
      <div data-testid="book-item-content">
        <div data-testid="book-item-title"><a href="/book/show/22222-hail-mary">Project Hail Mary</a></div>
        <div data-testid="book-item-contributors"><span data-testid="name">Andy Weir</span></div>
        <div data-testid="book-item-stats">4.51 · 650,000 ratings</div>
      </div>
    </body></html>
    """
    sm = parse_search_results_html(search_modern)
    assert sm[0]["avg_rating"] == 4.51
    assert sm[0]["ratings_count"] == 650000

    # Regression: __NEXT_DATA__ ROOT_QUERY must not substring-match book id "123" against "12345"
    next_collision_html = """
    <html><head><script id="__NEXT_DATA__" type="application/json">
    {
      "props": {
        "pageProps": {
          "apolloState": {
            "Book:wrong": {"legacyId": 12345, "stats": {"averageRating": 1.11, "ratingsCount": 9}},
            "Book:right": {"legacyId": 123, "stats": {"averageRating": 4.42, "ratingsCount": 2100}},
            "ROOT_QUERY": {
              "getBookByLegacyId({\\"id\\":\\"12345\\"})": {"__ref": "Book:wrong"},
              "getBookByLegacyId({\\"id\\":\\"123\\"})": {"__ref": "Book:right"}
            }
          }
        }
      }
    }
    </script></head><body></body></html>
    """
    col_info = parse_book_page_html(next_collision_html, fallback_book_id="123")
    assert col_info["avg_rating"] == 4.42
    assert col_info["ratings_count"] == 2100

    # Regression: JSON-LD @graph + comma-formatted ratingCount must parse cleanly
    graph_html = """
    <html><head><script type="application/ld+json">
      {"@context":"https://schema.org","@graph":[{"@type":"WebPage"},{"@type":"Book","name":"Graph Book","aggregateRating":{"ratingValue":"4.05","ratingCount":"1,234"}}]}
    </script></head><body></body></html>
    """
    gr_info = parse_book_page_html(graph_html, fallback_book_id="777")
    assert gr_info["avg_rating"] == 4.05
    assert gr_info["ratings_count"] == 1234

    # Regression: modern search card with "2.50 million ratings" and no avg rating must NOT match 2.50
    search_million_only = """
    <html><body>
      <div data-testid="book-item-content">
        <div data-testid="book-item-title"><a href="/book/show/33333-big">Big Book</a></div>
        <div data-testid="book-item-contributors"><span data-testid="name">A. Author</span></div>
        <div data-testid="book-item-stats">2.50 million ratings</div>
      </div>
    </body></html>
    """
    sm_mil = parse_search_results_html(search_million_only)
    assert sm_mil[0]["avg_rating"] is None
    assert sm_mil[0]["ratings_count"] == 2500000

