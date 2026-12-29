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
