"""Tests for Opdag 'mark-read' (ratings + date modes) and outbound Hardcover reading-progress sync."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from starlette.testclient import TestClient

from ordpresse.db import Database
from ordpresse.services.crosspoint_sync import CrossPointSyncService
from ordpresse.services.discovery.store import (
    create_hunt,
    get_recommendation_feed,
    get_hunt_feed,
    list_signals,
    replace_or_upsert_recommendations,
    save_discovery_config,
    upsert_book_candidate,
    upsert_hunt_match,
)
from ordpresse.services.discovery.taste import _parse_iso_dt
from ordpresse.services.goodreads_sync import GoodreadsSyncService
from ordpresse.services.hardcover_sync import (
    HardcoverProgressSyncService,
    _match_in_user_library,
    mark_hardcover_book_read,
)
from ordpresse.web.app import app
from ordpresse.web.auth import create_session_token


def _make_db(tmp_path) -> Database:
    return Database()


def test_match_in_user_library_handles_scandinavian_variants_and_edition_titles():
    """Matches 'Velsignet kvinde' -> 'Velsignet kvinne' and 'Bogen om Emil fra Lønneberg' via edition.title."""
    lib = [
        {
            "id": 10,
            "status_id": 2,
            "edition": {"id": 101, "title": "Velsignet kvinne", "pages": 225},
            "book": {
                "id": 201,
                "title": "Velsignet kvinne",
                "pages": 225,
                "cached_contributors": [{"author": {"name": "Vilhelm Moberg"}, "contribution": "Author"}],
            },
        },
        {
            "id": 11,
            "status_id": 2,
            "edition": {"id": 102, "title": "Bogen om Emil fra Lønneberg", "pages": 460},
            "book": {
                "id": 202,
                "title": "Stora Emil-boken",
                "pages": 235,
                "cached_contributors": [{"author": {"name": "Astrid Lindgren"}, "contribution": "Author"}],
            },
        },
        {
            "id": 12,
            "status_id": 1,
            "edition": {"id": 103, "title": "Dune", "pages": 500},
            "book": {
                "id": 203,
                "title": "Dune",
                "pages": 500,
                "cached_contributors": [{"author": {"name": "Frank Herbert"}, "contribution": "Author"}],
            },
        },
    ]

    m1 = _match_in_user_library(lib, "Velsignet kvinde", "Vilhelm Moberg")
    assert m1 is not None and m1["id"] == 10

    m2 = _match_in_user_library(lib, "Bogen om Emil fra Lønneberg", "Astrid Lindgren")
    assert m2 is not None and m2["id"] == 11

    # Wrong author must not match
    assert _match_in_user_library(lib, "Dune", "Someone Else") is None


def test_taste_parse_iso_dt_supports_year_and_month():
    dt_y = _parse_iso_dt("2019")
    assert dt_y is not None and dt_y.year == 2019 and dt_y.month == 6
    dt_ym = _parse_iso_dt("2026-12")
    assert dt_ym is not None and dt_ym.year == 2026 and dt_ym.month == 12
    assert _parse_iso_dt("") is None


def test_mark_hardcover_book_read_unknown_vs_dated_and_insert_vs_update():
    """Verify unknown date skips user_book_reads; dated mode updates open read or inserts new read."""
    ops: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body.get("query") or ""
        v = body.get("variables") or {}
        if "MeUserBookById" in q:
            bid = v.get("bookId")
            if bid == 555:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "me": [{
                                "user_books": [{
                                    "id": 9001,
                                    "status_id": 2,
                                    "edition_id": 77,
                                    "book": {"id": 555, "pages": 320, "default_physical_edition": {"id": 77, "pages": 320}},
                                    "user_book_reads": [{"id": 8801, "started_at": None, "finished_at": None, "edition_id": 77}],
                                }]
                            }]
                        }
                    },
                )
            return httpx.Response(200, json={"data": {"me": [{"user_books": []}]}})
        if "UpdateHardcoverBookRead" in q:
            ops.append(("update_ub", v))
            return httpx.Response(200, json={"data": {"update_user_book": {"id": v["id"], "error": None}}})
        if "InsertHardcoverBookRead" in q:
            ops.append(("insert_ub", v))
            return httpx.Response(200, json={"data": {"insert_user_book": {"id": 9002, "error": None}}})
        if "UpdateReadDates" in q:
            ops.append(("update_read", v))
            return httpx.Response(200, json={"data": {"update_user_book_read": {"id": v["id"], "error": None}}})
        if "InsertReadDates" in q:
            ops.append(("insert_read", v))
            return httpx.Response(200, json={"data": {"insert_user_book_read": {"id": 8802, "error": None}}})
        return httpx.Response(200, json={"data": {}})

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            r1 = await mark_hardcover_book_read(
                client,
                "hc_tok",
                hardcover_id="555",
                rating=5.0,
                started_at=None,
                finished_at=None,
            )
            r2 = await mark_hardcover_book_read(
                client,
                "hc_tok",
                hardcover_id="555",
                rating=4.0,
                started_at="2024-05-01",
                finished_at="2024-05-20",
            )
            r3 = await mark_hardcover_book_read(
                client,
                "hc_tok",
                hardcover_id="666",
                rating=None,
                finished_at="2019-01-01",
            )
            return r1, r2, r3

    r1, r2, r3 = asyncio.run(_run())
    assert r1["synced"] is True
    assert r2["synced"] is True
    assert r3["synced"] is True

    # Unknown date: only update_ub (status_id=3, rating=5.0), NO read-date mutation
    assert ops[0] == ("update_ub", {"id": 9001, "object": {"status_id": 3, "rating": 5.0}})
    # Existing open read with range: update_ub + update_read
    assert ops[1] == ("update_ub", {"id": 9001, "object": {"status_id": 3, "rating": 4.0}})
    assert ops[2][0] == "update_read"
    assert ops[2][1]["object"]["started_at"] == "2024-05-01"
    assert ops[2][1]["object"]["finished_at"] == "2024-05-20"
    assert ops[2][1]["object"]["progress_pages"] == 320
    # Brand-new book with year date: insert_ub + insert_read
    assert ops[3] == ("insert_ub", {"object": {"book_id": 666, "status_id": 3}})
    assert ops[4][0] == "insert_read"
    assert ops[4][1]["read"]["finished_at"] == "2019-01-01"


def test_discovery_mark_read_endpoint_validation_signals_and_feed_exclusion(monkeypatch):
    """POST /api/discovery/candidates/{id}/mark-read validates dates, maps ratings, excludes from feeds, and syncs."""
    with Database() as db:
        save_discovery_config(db, hardcover_api_token="hc_tok_api")
        db.save_goodreads_config(enabled=True, cookie_header="session_id=abc", user_id="42", session_valid=1)

        c_fav = upsert_book_candidate(db, {"hardcover_id": "101", "goodreads_id": "111", "title": "Fiskerne", "author": "Hans Kirk", "language": "da", "source": "tbr"})
        c_unr = upsert_book_candidate(db, {"hardcover_id": "102", "goodreads_id": "222", "title": "Old Read", "author": "Old Author", "language": "en", "source": "cf"})
        c_dis = upsert_book_candidate(db, {"hardcover_id": "103", "title": "Bad Book", "author": "Bad Auth", "language": "en", "source": "cf"})

        replace_or_upsert_recommendations(
            db,
            "for_you",
            [
                {"candidate_id": c_fav["id"], "rerank_score": 90, "match_reason": "Klassiker"},
                {"candidate_id": c_unr["id"], "rerank_score": 85, "match_reason": "God"},
                {"candidate_id": c_dis["id"], "rerank_score": 80, "match_reason": "Ok"},
            ],
        )
        hunt = create_hunt(db, name="Test Hunt", description="Danish classics", languages=["da", "en"])
        upsert_hunt_match(db, hunt_id=hunt["id"], candidate_id=c_fav["id"], concept_score=90, taste_score=90, evidence_summary="ok", taste_match_reason="ok")
        token = create_session_token(db)

    hc_calls: list[dict] = []
    gr_calls: list[dict] = []

    async def fake_hc(client, tok, **kwargs):
        hc_calls.append(kwargs)
        return {"synced": True, "hardcover_id": kwargs.get("hardcover_id") or "101", "detail": ""}

    async def fake_gr(**kwargs):
        gr_calls.append(kwargs)
        return {"status": "synced", "remote_synced": True, "goodreads_book_id": kwargs.get("goodreads_book_id") or "", "detail": ""}

    import ordpresse.web.routers.discovery as disc_router

    monkeypatch.setattr(disc_router, "mark_hardcover_book_read", fake_hc)
    monkeypatch.setattr(disc_router.goodreads_service, "mark_book_read", fake_gr)

    client = TestClient(app)
    client.cookies.set("ordpresse_session", token)

    # Validation errors (400)
    assert client.post(f"/api/discovery/candidates/{c_fav['id']}/mark-read", json={"date_mode": "year"}).status_code == 400
    assert client.post(f"/api/discovery/candidates/{c_fav['id']}/mark-read", json={"date_mode": "month", "year": 2020}).status_code == 400
    assert client.post(
        f"/api/discovery/candidates/{c_fav['id']}/mark-read",
        json={"date_mode": "range", "started_at": "2024-05-10", "finished_at": "2024-05-01"},
    ).status_code == 400

    # 1. Favorite with year/month
    r1 = client.post(
        f"/api/discovery/candidates/{c_fav['id']}/mark-read",
        json={"rating": 5, "date_mode": "month", "year": 2019, "month": 7},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["hardcover_synced"] is True
    assert d1["goodreads_synced"] is True
    assert d1["signal_date"] == "2019-07"
    assert d1["signal"]["signal_type"] == "favorite"
    assert hc_calls[-1]["finished_at"] == "2019-07-01"
    assert gr_calls[-1]["finished_at"] == "2019-07"

    # 2. Unrated with unknown date (no date sent to Hardcover or Goodreads!)
    r2 = client.post(
        f"/api/discovery/candidates/{c_unr['id']}/mark-read",
        json={"rating": None, "date_mode": "unknown"},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["signal_date"] == ""
    assert d2["signal"]["signal_type"] == "read"
    assert hc_calls[-1]["finished_at"] is None
    assert gr_calls[-1]["finished_at"] == ""

    # 3. Dislike with date range
    r3 = client.post(
        f"/api/discovery/candidates/{c_dis['id']}/mark-read",
        json={"rating": 2, "date_mode": "range", "started_at": "2023-02-01", "finished_at": "2023-02-14"},
    )
    assert r3.status_code == 200
    assert r3.json()["signal"]["signal_type"] == "dislike"
    assert hc_calls[-1]["started_at"] == "2023-02-01"
    assert hc_calls[-1]["finished_at"] == "2023-02-14"

    # All three excluded from for_you and hunt feeds
    with Database() as db:
        assert get_recommendation_feed(db, "for_you") == []
        assert get_hunt_feed(db, hunt["id"]) == []
        sigs = {s["title"]: s for s in list_signals(db, limit=20)}
        assert sigs["Fiskerne"]["weight"] == 2.0
        assert sigs["Old Read"]["signal_type"] == "read"
        assert sigs["Bad Book"]["weight"] == -1.0


def test_hardcover_progress_sync_service_and_crosspoint_and_koreader(tmp_path, monkeypatch):
    """HardcoverProgressSyncService pushes progress/pages/finish, debounces, and runs from CrossPoint & KOReader."""
    db = _make_db(tmp_path)
    save_discovery_config(db, hardcover_api_token="hc_tok_prog")
    db.save_goodreads_config(
        enabled=False,
        start_threshold_pct=10.0,
        finish_threshold_pct=98.0,
        min_progress_delta=5.0,
        crosspoint_enabled=True,
        crosspoint_username="u",
        crosspoint_auth_key="k",
    )

    mutations: list[tuple[str, dict]] = []
    remote_progress = {"val": None}
    remote_status = {"val": 2}

    def hc_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body.get("query") or ""
        v = body.get("variables") or {}
        if "MeUserBooksForSync" in q:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "me": [{
                            "user_books": [{
                                "id": 5001,
                                "status_id": remote_status["val"],
                                "rating": None,
                                "edition_id": 601,
                                "edition": {"id": 601, "title": "Velsignet kvinne", "pages": 225},
                                "book": {
                                    "id": 701,
                                    "title": "Velsignet kvinne",
                                    "pages": 225,
                                    "cached_contributors": [{"author": {"name": "Vilhelm Moberg"}, "contribution": "Author"}],
                                    "default_physical_edition": {"id": 601, "pages": 225},
                                },
                                "user_book_reads": [{
                                    "id": 801,
                                    "started_at": None,
                                    "finished_at": None,
                                    "progress": remote_progress["val"],
                                    "progress_pages": None,
                                    "edition_id": 601,
                                }],
                            }]
                        }]
                    }
                },
            )
        if "UpdateHardcoverReadProgress" in q:
            mutations.append(("update_read", v))
            remote_progress["val"] = v["object"].get("progress")
            return httpx.Response(200, json={"data": {"update_user_book_read": {"id": v["id"], "error": None}}})
        if "UpdateHardcoverUserBook" in q:
            mutations.append(("update_ub", v))
            remote_status["val"] = v["object"].get("status_id")
            return httpx.Response(200, json={"data": {"update_user_book": {"id": v["id"], "error": None}}})
        return httpx.Response(200, json={"data": {}})

    hc_svc = HardcoverProgressSyncService(db=db, transport=httpx.MockTransport(hc_handler))

    # 1. CrossPoint poll syncs Velsignet kvinde (40.8%) -> ~92 of 225 pages even though Goodreads is disabled!
    def cp_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [{
                    "document": "679a4dacb31272f9261f35f3e16aa260",
                    "title": "Velsignet kvinde",
                    "authors": "Vilhelm Moberg",
                    "percentage": 40.8,
                    "status": "reading",
                    "timestamp": int(time.time()),
                }]
            },
        )

    cp_svc = CrossPointSyncService(db=db, transport=httpx.MockTransport(cp_handler))
    gr_svc = GoodreadsSyncService(db=db)
    poll_res = asyncio.run(cp_svc.poll_and_sync(gr_svc, hardcover_service=hc_svc))
    assert poll_res["synced_to_hardcover"] == 1
    assert len(mutations) == 1
    assert mutations[0][0] == "update_read"
    assert mutations[0][1]["object"]["progress"] == 40.8
    assert mutations[0][1]["object"]["progress_pages"] == 92

    # 2. Second identical poll is debounced (0 new mutations!)
    mutations.clear()
    poll_res2 = asyncio.run(cp_svc.poll_and_sync(gr_svc, hardcover_service=hc_svc))
    assert poll_res2["synced_to_hardcover"] == 0
    assert mutations == []

    # 3. Finishing book updates status_id -> 3 and sets finished_at + progress_pages=225
    fin_res = asyncio.run(
        hc_svc.sync_reading_event(
            partial_md5="679a4dacb31272f9261f35f3e16aa260",
            title="Velsignet kvinde",
            author="Vilhelm Moberg",
            percentage=100.0,
            finished=True,
            event_date="2026-12-29",
        )
    )
    assert fin_res["status"] == "synced"
    assert fin_res["action"] == "finished"
    assert ("update_ub", {"id": 5001, "object": {"status_id": 3}}) in mutations
    upd_read = next(m[1]["object"] for m in mutations if m[0] == "update_read")
    assert upd_read["finished_at"] == "2026-12-29"
    assert upd_read["progress_pages"] == 225

    # 4. KOReader progress endpoint forwards to hardcover_sync_service cleanly
    with Database() as web_db:
        api_key, _ = web_db.create_api_key("TestReader")

    called_hc: list[dict] = []

    async def fake_hc_sync(**kwargs):
        called_hc.append(kwargs)
        return {"status": "synced", "action": "progress", "percentage": kwargs.get("percentage")}

    import ordpresse.web.routers.koreader as kor_router

    monkeypatch.setattr(kor_router.hardcover_sync_service, "sync_reading_event", fake_hc_sync)
    client = TestClient(app)
    r = client.put(
        "/api/v1/koreader/sync/progress",
        headers={"X-API-Key": api_key},
        json={"partial_md5": "abc123", "title": "Dune", "author": "Frank Herbert", "percentage": 55.0},
    )
    assert r.status_code == 200
    assert r.json()["hardcover"]["status"] == "synced"
    assert len(called_hc) == 1 and called_hc[0]["percentage"] == 55.0


def test_goodreads_mark_book_read_supports_partial_dates(tmp_path):
    """GoodreadsSyncService._split_ymd handles YYYY, YYYY-MM, and YYYY-MM-DD."""
    assert GoodreadsSyncService._split_ymd("2026-12-29") == ("2026", "12", "29")
    assert GoodreadsSyncService._split_ymd("2021-06") == ("2021", "6", "")
    assert GoodreadsSyncService._split_ymd("2019") == ("2019", "", "")
    assert GoodreadsSyncService._split_ymd("") is None


def test_review_fixes_sequel_matching_no_downgrade_refetch_date_error_and_dedup(tmp_path, monkeypatch):
    """Regression tests for H1, H2, H3, H4, M1, M3, M4 from adversarial review of 7c2a9b4."""
    # M1: _match_in_user_library rejects sequel / distinct-subtitle mismatches
    lib = [
        {
            "id": 1,
            "status_id": 2,
            "edition": {"id": 11, "title": "Mistborn 1", "pages": 500},
            "book": {"id": 21, "title": "Mistborn 1", "pages": 500, "cached_contributors": [{"author": {"name": "Brandon Sanderson"}}]},
        },
        {
            "id": 2,
            "status_id": 3,
            "edition": {"id": 12, "title": "Dune", "pages": 600},
            "book": {"id": 22, "title": "Dune", "pages": 600, "cached_contributors": [{"author": {"name": "Frank Herbert"}}]},
            "user_book_reads": [{"id": 32, "started_at": "2024-01-01", "finished_at": "2024-01-20", "progress": 100.0}],
        },
    ]
    assert _match_in_user_library(lib, "Mistborn 2", "Brandon Sanderson") is None
    assert _match_in_user_library(lib, "Dune: Messiah", "Frank Herbert") is None
    assert _match_in_user_library(lib, "Mistborn 1", "Brandon Sanderson") is not None

    # H1: already-finished Hardcover book (status_id=3) is NEVER downgraded to status_id=2 by low-progress duplicate file
    db = Database()
    save_discovery_config(db, hardcover_api_token="hc_tok_rev")
    db.save_goodreads_config(enabled=False, start_threshold_pct=10.0, finish_threshold_pct=98.0, min_progress_delta=5.0)
    mutations: list[tuple[str, dict]] = []

    def hc_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body.get("query") or ""
        v = body.get("variables") or {}
        if "MeUserBooksForSync" in q:
            return httpx.Response(200, json={"data": {"me": [{"user_books": [lib[1]]}]}})
        if "UpdateHardcoverUserBook" in q or "UpdateHardcoverReadProgress" in q or "InsertHardcoverReadProgress" in q:
            mutations.append((q, v))
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(200, json={"data": {}})

    hc_svc = HardcoverProgressSyncService(db=db, transport=httpx.MockTransport(hc_handler))
    res_dup = asyncio.run(
        hc_svc.sync_reading_event(
            partial_md5="dup15",
            title="Dune",
            author="Frank Herbert",
            percentage=15.0,
            finished=False,
        )
    )
    assert res_dup["status"] == "synced" and res_dup["action"] == "already_read"
    assert mutations == []
    assert hc_svc.needs_sync(partial_md5="dup15", title="Dune", author="Frank Herbert", percentage=25.0, finished=False) is False

    # H4: upsert_hardcover_progress_sync reuses existing book_key matched by normalized_key (no split rows)
    db.upsert_hardcover_progress_sync({
        "book_key": "empty_or_other_md5",
        "title": "Dune",
        "author": "Frank Herbert",
        "last_synced_status_id": 3,
        "last_synced_pct": 100.0,
        "last_synced_at": "2026-12-29T10:00:00+00:00",
    })
    rows = db.cache_conn.execute(
        "SELECT book_key FROM hardcover_progress_sync WHERE title = 'Dune'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["book_key"] == "dup15"

    # H2: mark_hardcover_book_read re-fetches after insert_user_book and surfaces read-date errors
    h2_ops: list[tuple[str, dict]] = []

    def h2_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body.get("query") or ""
        v = body.get("variables") or {}
        if "InsertHardcoverBookRead" in q:
            h2_ops.append(("insert_ub", v))
            return httpx.Response(200, json={"data": {"insert_user_book": {"id": 7777, "error": None}}})
        if "MeUserBookById" in q:
            if not h2_ops:
                return httpx.Response(200, json={"data": {"me": [{"user_books": []}]}})
            # Simulate Hardcover auto-creating an open user_book_read after insert_user_book
            return httpx.Response(
                200,
                json={
                    "data": {
                        "me": [{
                            "user_books": [{
                                "id": 7777,
                                "status_id": 3,
                                "edition_id": 88,
                                "book": {"id": 888, "pages": 250, "default_physical_edition": {"id": 88, "pages": 250}},
                                "user_book_reads": [{"id": 9999, "started_at": None, "finished_at": None, "edition_id": 88}],
                            }]
                        }]
                    }
                },
            )
        if "UpdateReadDates" in q:
            h2_ops.append(("update_read", v))
            return httpx.Response(200, json={"data": {"update_user_book_read": {"id": None, "error": "Invalid date format"}}})
        if "InsertReadDates" in q:
            h2_ops.append(("insert_read", v))
            return httpx.Response(200, json={"data": {"insert_user_book_read": {"id": 1, "error": None}}})
        return httpx.Response(200, json={"data": {}})

    async def _run_h2():
        async with httpx.AsyncClient(transport=httpx.MockTransport(h2_handler)) as c:
            return await mark_hardcover_book_read(c, "hc_tok_rev", hardcover_id="888", rating=4.0, finished_at="2025-05-01")

    h2_res = asyncio.run(_run_h2())
    assert h2_res["synced"] is True
    assert h2_res["date_synced"] is False
    assert "Invalid date format" in h2_res["detail"]
    # Must update the auto-created open read (9999), NOT insert a duplicate read!
    assert [o[0] for o in h2_ops] == ["insert_ub", "update_read"]
    assert h2_ops[1][1]["object"]["edition_id"] == 88
    assert h2_ops[1][1]["object"]["progress_pages"] == 250

    # H3: CrossPoint old finished book (>7d) is NOT pushed to Hardcover on a second poll even when changed=True
    old_ts = int(time.time()) - (10 * 86400)
    db.upsert_crosspoint_snapshot({
        "document": "oldfin1",
        "title": "Old Finished Book",
        "authors": "Old Author",
        "percentage": 100.0,
        "status": "finished",
        "device": "CrossPoint",
        "remote_timestamp": old_ts,
        "synced_to_goodreads": 0,
    })
    hc_called: list[str] = []

    class FakeHcSvc:
        def needs_sync(self, **kwargs):
            return True

        async def sync_reading_event(self, **kwargs):
            hc_called.append(kwargs.get("title", ""))
            return {"status": "synced", "action": "finished"}

    cp_svc = CrossPointSyncService(
        db=db,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"items": [{"document": "oldfin1", "title": "Old Finished Book", "authors": "Old Author", "percentage": 100.0, "status": "finished", "timestamp": old_ts + 5}]},
            )
        ),
    )
    asyncio.run(cp_svc.poll_and_sync(GoodreadsSyncService(db=db), hardcover_service=FakeHcSvc()))
    assert hc_called == []

    # M3 & M4: mark-read updates existing dismissed signal in place AND skips Goodreads when enabled=0
    db.save_goodreads_config(enabled=False, cookie_header="session_id=still_here", user_id="42", session_valid=1)
    c_upd = upsert_book_candidate(db, {"hardcover_id": "303", "goodreads_id": "404", "title": "Reclaimed Book", "author": "Auth R", "language": "en", "source": "cf"})
    token = create_session_token(db)
    gr_called = {"n": 0}

    async def fake_gr(**kwargs):
        gr_called["n"] += 1
        return {"status": "synced", "remote_synced": True, "goodreads_book_id": "404", "detail": ""}

    async def fake_hc_ok(client, tok, **kwargs):
        return {"synced": True, "date_synced": True, "hardcover_id": "303", "detail": ""}

    import ordpresse.web.routers.discovery as disc_router

    monkeypatch.setattr(disc_router, "mark_hardcover_book_read", fake_hc_ok)
    monkeypatch.setattr(disc_router.goodreads_service, "mark_book_read", fake_gr)

    client = TestClient(app)
    client.cookies.set("ordpresse_session", token)
    # First dismiss it -> creates norm:... or gr:404 dismissed signal
    assert client.post(f"/api/discovery/candidates/{c_upd['id']}/dismiss").status_code == 200
    # Then mark it read with 5 stars -> must update existing signal row in place, and skip Goodreads (enabled=False)!
    r_mr = client.post(f"/api/discovery/candidates/{c_upd['id']}/mark-read", json={"rating": 5, "date_mode": "unknown"})
    assert r_mr.status_code == 200
    assert r_mr.json()["goodreads_synced"] is False
    assert gr_called["n"] == 0
    reclaimed_sigs = [s for s in list_signals(db, limit=50) if s["title"] == "Reclaimed Book"]
    assert len(reclaimed_sigs) == 1
    assert reclaimed_sigs[0]["signal_type"] == "favorite"


def test_round2_fixes_backoff_isolation_lock_refetch_wtr_cleanup_and_warning_flag(monkeypatch):
    """Regression tests for Round 2 M1, M2, M3a, and M3b."""
    db = Database()

    # M1: Goodreads backoff must NOT skip Hardcover sync when Hardcover needs sync
    save_discovery_config(db, hardcover_api_token="hc_tok_r2")
    db.save_goodreads_config(
        enabled=True,
        start_threshold_pct=10.0,
        finish_threshold_pct=98.0,
        min_progress_delta=5.0,
        crosspoint_enabled=True,
        crosspoint_username="u",
        crosspoint_auth_key="k",
    )
    now_ts = int(time.time())
    db.upsert_crosspoint_snapshot({
        "document": "backoff_doc_1",
        "title": "Backoff Book",
        "authors": "Backoff Author",
        "percentage": 42.0,
        "status": "reading",
        "device": "CrossPoint",
        "remote_timestamp": now_ts - 60,
        "synced_to_goodreads": 0,
    })
    db.enqueue_goodreads_sync(
        "backoff_doc_1",
        "sync_progress",
        {"percentage": 42.0},
        status="needs_auth",
        last_error="expired",
    )

    gr_called = {"n": 0}
    hc_called: list[dict] = []

    class FakeGrSvc:
        def is_book_in_want_to_read_cache(self, **kwargs):
            return False

        async def sync_reading_event(self, **kwargs):
            gr_called["n"] += 1
            return {"status": "needs_auth"}

    class FakeHcSvc:
        def needs_sync(self, **kwargs):
            return True

        async def sync_reading_event(self, **kwargs):
            hc_called.append(kwargs)
            return {"status": "synced", "action": "progress"}

    cp_svc = CrossPointSyncService(
        db=db,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "items": [{
                        "document": "backoff_doc_1",
                        "title": "Backoff Book",
                        "authors": "Backoff Author",
                        "percentage": 42.0,
                        "status": "reading",
                        "timestamp": now_ts - 60,
                    }]
                },
            )
        ),
    )
    poll_res = asyncio.run(cp_svc.poll_and_sync(FakeGrSvc(), hardcover_service=FakeHcSvc()))
    assert gr_called["n"] == 0
    assert len(hc_called) == 1
    assert poll_res["synced_to_hardcover"] == 1
    assert db.get_crosspoint_snapshot("backoff_doc_1")["synced_to_goodreads"] == 0

    # M2: reset_cache() must NOT drop _sync_lock on the same running event loop
    lock_svc = HardcoverProgressSyncService(db=db)

    async def _check_lock():
        lock_before = lock_svc._get_lock()
        lock_svc.reset_cache()
        lock_after = lock_svc._get_lock()
        assert lock_after is lock_before

    asyncio.run(_check_lock())

    # M3a: mark_hardcover_book_read updating status_id=1 (WTR) -> 3 re-fetches and updates auto-created open read
    m3a_ops: list[tuple[str, dict]] = []

    def m3a_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        q = body.get("query") or ""
        v = body.get("variables") or {}
        if "MeUserBookById" in q:
            if not m3a_ops:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "me": [{
                                "user_books": [{
                                    "id": 4444,
                                    "status_id": 1,
                                    "edition_id": 55,
                                    "book": {"id": 999, "pages": 300, "default_physical_edition": {"id": 55, "pages": 300}},
                                    "user_book_reads": [],
                                }]
                            }]
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "me": [{
                            "user_books": [{
                                "id": 4444,
                                "status_id": 3,
                                "edition_id": 55,
                                "book": {"id": 999, "pages": 300, "default_physical_edition": {"id": 55, "pages": 300}},
                                "user_book_reads": [{"id": 5555, "started_at": None, "finished_at": None, "edition_id": 55}],
                            }]
                        }]
                    }
                },
            )
        if "UpdateHardcoverBookRead" in q:
            m3a_ops.append(("update_ub", v))
            return httpx.Response(200, json={"data": {"update_user_book": {"id": 4444, "error": None}}})
        if "UpdateReadDates" in q:
            m3a_ops.append(("update_read", v))
            return httpx.Response(200, json={"data": {"update_user_book_read": {"id": 5555, "error": None}}})
        if "InsertReadDates" in q:
            m3a_ops.append(("insert_read", v))
            return httpx.Response(200, json={"data": {"insert_user_book_read": {"id": 6666, "error": None}}})
        return httpx.Response(200, json={"data": {}})

    async def _run_m3a():
        async with httpx.AsyncClient(transport=httpx.MockTransport(m3a_handler)) as c:
            return await mark_hardcover_book_read(c, "hc_tok_r2", hardcover_id="999", rating=5.0, finished_at="2026-12-29")

    m3a_res = asyncio.run(_run_m3a())
    assert m3a_res["synced"] is True
    assert m3a_res["date_synced"] is True
    assert [op[0] for op in m3a_ops] == ["update_ub", "update_read"]
    assert m3a_ops[1][1]["id"] == 5555
    assert m3a_ops[1][1]["object"]["progress_pages"] == 300

    # M3b: mark-read with Goodreads disabled still removes matching row from goodreads_want_to_read and exposes has_warning
    db.save_goodreads_config(enabled=False, cookie_header="")
    wtr_cand = upsert_book_candidate(db, {"hardcover_id": "505", "goodreads_id": "606", "title": "Stale WTR Book", "author": "Auth W", "language": "en", "source": "tbr"})
    wtr_norm = db.normalize_book_key("Stale WTR Book", "Auth W")
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                """
                INSERT INTO goodreads_want_to_read (
                    goodreads_book_id, work_id, title, author, norm_key, isbn13, isbn10,
                    num_pages, pub_year, edition_format, cover_url, ratings_count, review_id, fetched_at
                ) VALUES ('606', '', 'Stale WTR Book', 'Auth W', ?, '', '', 200, '2020', '', '', 0, '', ?)
                """,
                (wtr_norm, now_ts),
            )
    token = create_session_token(db)

    async def fake_hc_warn(client, tok, **kwargs):
        return {"synced": True, "date_synced": False, "hardcover_id": "505", "detail": "dato-fejl"}

    import ordpresse.web.routers.discovery as disc_router

    monkeypatch.setattr(disc_router, "mark_hardcover_book_read", fake_hc_warn)
    client = TestClient(app)
    client.cookies.set("ordpresse_session", token)
    r_wtr = client.post(
        f"/api/discovery/candidates/{wtr_cand['id']}/mark-read",
        json={"rating": 4, "date_mode": "today"},
    )
    assert r_wtr.status_code == 200
    body_wtr = r_wtr.json()
    assert body_wtr["remote_synced"] is True
    assert body_wtr["has_warning"] is True
    assert "dato-fejl" in body_wtr["detail"]
    leftover = db.cache_conn.execute(
        "SELECT 1 FROM goodreads_want_to_read WHERE goodreads_book_id = '606' OR norm_key = ?",
        (wtr_norm,),
    ).fetchall()
    assert leftover == []
