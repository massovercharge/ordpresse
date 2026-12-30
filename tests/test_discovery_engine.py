"""Comprehensive tests for the AI-driven Book Recommendation Engine ('Opdag')."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.testclient import TestClient

from ordpresse import config as ordpresse_config
from ordpresse.db import Database
from ordpresse.services.discovery.enrichment import (
    _extract_hardcover_author,
    _profile_batch_in_one_call,
    add_hardcover_want_to_read,
    ensure_author_profile,
    ensure_book_profile,
    fetch_hardcover_user_library,
    profile_candidates_concurrently,
    verify_book_candidate_externally,
)
from ordpresse.services.discovery.hunts import run_book_hunt
from ordpresse.services.discovery.llm_client import (
    LLMRateLimitError,
    call_json_llm,
    extract_partial_json_array_objects,
    parse_json_object,
)
from ordpresse.services.discovery.pipeline import (
    generate_llm_seed_candidates,
    rerank_batches_blind,
    run_discovery_pipeline,
)
from ordpresse.services.discovery.signals import import_goodreads_csv, sync_discovery_signals
from ordpresse.services.discovery.store import (
    create_hunt,
    get_hunt_feed,
    get_recommendation_feed,
    get_taste_summary,
    list_book_candidates,
    list_calibration_responses,
    list_signals,
    save_discovery_config,
    set_signal_dnf_override,
    update_hunt,
    upsert_book_candidate,
    upsert_signal,
)
from ordpresse.services.discovery.taste import (
    apply_hypothesis_action,
    generate_calibration_questions,
    save_calibration_responses,
    synthesize_taste_summary,
)
from ordpresse.services.goodreads_sync import (
    GoodreadsSyncService,
    is_bot_challenge_response,
    parse_book_page_discovery_context,
    parse_read_shelf_html,
)
from ordpresse.web.app import app
from ordpresse.web.auth import create_session_token
from ordpresse.web.state import book_job_queue, goodreads_service


def _make_isolated_db(tmp_path: Path, monkeypatch) -> Database:
    datasets_p = tmp_path / "datasets.sqlite3"
    cache_p = tmp_path / "cache.sqlite3"
    monkeypatch.setattr(ordpresse_config, "DATASETS_DB_PATH", datasets_p)
    monkeypatch.setattr(ordpresse_config, "CACHE_DB_PATH", cache_p)
    return Database(datasets_path=datasets_p, cache_path=cache_p)


# ---------------------------------------------------------------------
# 1. Goodreads Read-Shelf & Signal Harvesting + Implicit DNF
# ---------------------------------------------------------------------


def test_parse_read_shelf_and_book_page_context():
    html = """
    <html><body>
      <table id="books"><tbody id="booksBody">
        <tr id="review_101" class="bookalike">
          <td class="field cover"><img src="https://i.gr-assets.com/1.jpg"/></td>
          <td class="field title"><a href="/book/show/11111-the-martian">The Martian</a></td>
          <td class="field author"><a href="/author/show/1">Weir, Andy</a></td>
          <td class="field num_pages"><div class="value">384 pages</div></td>
          <td class="field date_pub"><div class="value">2014</div></td>
          <td class="field rating"><span class="staticStars" title="it was amazing"><span class="staticStar p10"></span><span class="staticStar p10"></span><span class="staticStar p10"></span><span class="staticStar p10"></span><span class="staticStar p10"></span></span></td>
          <td class="field review"><div class="value">Fantastisk første-principper problemløsning!</div></td>
          <td class="field date_read"><div class="value">Jan 12, 2026</div></td>
        </tr>
        <tr id="review_102" class="bookalike">
          <td class="field title"><a href="/book/show/22222-melodrama-novel">Melodrama Novel</a></td>
          <td class="field author"><a href="/author/show/2">Drama, Dan</a></td>
          <td class="field rating"><span class="staticStars" title="it was ok"></span></td>
          <td class="field review"><div class="value">None</div></td>
        </tr>
      </tbody></table>
    </body></html>
    """
    items = parse_read_shelf_html(html)
    assert len(items) == 2
    assert items[0]["goodreads_book_id"] == "11111"
    assert items[0]["author"] == "Andy Weir"
    assert items[0]["rating"] == 5
    assert items[0]["date_read"] == "2026-01-12"
    assert "problemløsning" in items[0]["review_text"]
    assert items[1]["rating"] == 2
    assert items[1]["review_text"] == ""

    book_html = """
    <html><body>
      <div data-testid="description"><span class="Formatted">A gripping historical engineering tale.</span></div>
      <div data-testid="genresList"><a href="/genres/history">Historical Fiction</a><a href="/genres/science">Science</a></div>
      <div data-testid="relatedWorks">
        <a href="/book/show/33333-pillars" title="The Pillars of the Earth">The Pillars of the Earth</a>
      </div>
      <article class="ReviewCard">
        <span aria-label="Rating 5 out of 5"></span>
        <div class="ReviewText__content"><span class="Formatted">Loved the astonishing medieval architecture detail and steady pacing.</span></div>
      </article>
      <article class="ReviewCard">
        <span aria-label="Rating 2 out of 5"></span>
        <div class="ReviewText__content"><span class="Formatted">Too much soap-opera melodrama and predictable villain arcs.</span></div>
      </article>
    </body></html>
    """
    ctx = parse_book_page_discovery_context(book_html)
    assert "engineering" in ctx["description"]
    assert "Historical Fiction" in ctx["tags"]
    assert ctx["similar_books"][0]["goodreads_id"] == "33333"
    assert len(ctx["positive_reviews"]) == 1
    assert len(ctx["critical_reviews"]) == 1


def test_sync_signals_ratings_implicit_dnf_and_override(tmp_path, monkeypatch):
    db = _make_isolated_db(tmp_path, monkeypatch)
    now_ts = int(datetime(2026, 12, 28, tzinfo=timezone.utc).timestamp())
    old_ts = now_ts - 75 * 86400
    recent_ts = now_ts - 10 * 86400

    # CrossPoint: 1 stagnant DNF (22%, 75d old), 1 active (22%, 10d old), 1 already marked read on GR
    db.upsert_crosspoint_snapshot({
        "document": "doc1", "title": "Abandoned Tale", "authors": "Slow Author",
        "percentage": 22.0, "status": "reading", "remote_timestamp": old_ts,
    })
    db.upsert_crosspoint_snapshot({
        "document": "doc2", "title": "Active Read", "authors": "Good Author",
        "percentage": 25.0, "status": "reading", "remote_timestamp": recent_ts,
    })
    db.upsert_crosspoint_snapshot({
        "document": "doc3", "title": "Finished Elsewhere", "authors": "Classic Author",
        "percentage": 20.0, "status": "reading", "remote_timestamp": old_ts,
    })
    # TBR
    db.replace_goodreads_want_to_read([{
        "goodreads_book_id": "9001", "title": "Project Hail Mary", "author": "Andy Weir",
        "num_pages": 496, "pub_year": "2021", "cover_url": "",
    }])

    class FakeGR:
        async def fetch_read_shelf(self, max_pages=3):
            return [
                {"goodreads_book_id": "1", "title": "The Martian", "author": "Andy Weir", "rating": 5, "review_text": "Mesterværk", "date_read": "2026-12-01"},
                {"goodreads_book_id": "2", "title": "Solid Sci-Fi", "author": "Kim Robinson", "rating": 4, "review_text": "", "date_read": "2026-08-01"},
                {"goodreads_book_id": "3", "title": "Bad Book", "author": "X Writer", "rating": 2, "review_text": "Meget melodrama", "date_read": "2026-09-01"},
                {"goodreads_book_id": "4", "title": "Neutral Nuance", "author": "Y Writer", "rating": 3, "review_text": "Fin idé, men langsom slutning", "date_read": "2026-10-01"},
                {"goodreads_book_id": "5", "title": "Neutral Empty", "author": "Z Writer", "rating": 3, "review_text": "", "date_read": "2026-10-01"},
                {"goodreads_book_id": "6", "title": "Finished Elsewhere", "author": "Classic Author", "rating": 4, "review_text": "", "date_read": "2026-11-01"},
            ]

        async def refresh_want_to_read(self, force=False):
            return []

    res = asyncio.run(sync_discovery_signals(db, FakeGR(), fetch_remote=True, now_ts=now_ts))
    assert res["tbr_synced"] == 1
    assert res["dnf_synced"] == 1

    sigs = {s["title"]: s for s in list_signals(db)}
    assert sigs["The Martian"]["signal_type"] == "favorite"
    assert sigs["The Martian"]["weight"] == 2.0
    assert sigs["Solid Sci-Fi"]["signal_type"] == "like"
    assert sigs["Solid Sci-Fi"]["weight"] == 1.0
    assert sigs["Bad Book"]["signal_type"] == "dislike"
    assert sigs["Neutral Nuance"]["signal_type"] == "neutral"
    assert "Neutral Empty" not in sigs
    assert sigs["Abandoned Tale"]["signal_type"] == "dnf"
    assert "Active Read" not in sigs
    assert sigs["Finished Elsewhere"]["signal_type"] == "like"  # NOT DNF because read on GR

    # User overrides DNF -> excluded from active DNF counts
    set_signal_dnf_override(db, sigs["Abandoned Tale"]["signal_key"], True)
    active_dnfs = [s for s in list_signals(db, include_overridden_dnf=False) if s["signal_type"] == "dnf"]
    assert len(active_dnfs) == 0
    assert any(c["title"] == "Project Hail Mary" for c in list_book_candidates(db, source="tbr"))


# ---------------------------------------------------------------------
# 2. Lag A & B Profiles + Hallucination Verification Gate
# ---------------------------------------------------------------------


def test_author_and_book_profile_caching_and_verification(tmp_path, monkeypatch):
    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key", llm_model="mock")

    def mock_http(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "wikipedia.org/api/rest_v1/page/summary" in url:
            return httpx.Response(200, json={"extract": "Andy Weir is an American novelist known for hard sci-fi."})
        if "openlibrary.org/search.json" in url:
            params = dict(request.url.params)
            title = (params.get("title") or "").lower()
            if "hallucinated" in title or "fake" in title:
                return httpx.Response(200, json={"docs": []})
            if "real science novel" in title or "hail mary" in title:
                return httpx.Response(200, json={
                    "docs": [{
                        "key": "/works/OL123W",
                        "title": "Project Hail Mary",
                        "author_name": ["Andy Weir"],
                        "number_of_pages_median": 496,
                        "first_publish_year": 2021,
                        "language": ["eng"],
                        "subject": ["Science fiction", "Space"],
                    }]
                })
            return httpx.Response(200, json={"docs": []})
        if "openlibrary.org/works/OL123W.json" in url:
            return httpx.Response(200, json={"description": {"value": "A lone astronaut saves Earth using science."}})
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_http)
    calls = {"author": 0, "book": 0}

    async def fake_llm(system_prompt, user_prompt, **kwargs):
        if "forfatterprofil" in system_prompt:
            calls["author"] += 1
            return {
                "writing_style": "Nøgtern, teknisk og humoristisk",
                "typical_themes": ["problemløsning", "rumfart", "overlevelse"],
                "research_depth": "high",
                "melodrama_risk": "low",
                "short_summary": "Hard sci-fi med stærkt fokus på første-principper.",
            }
        if "bogprofil" in system_prompt:
            calls["book"] += 1
            return {
                "primary_driver": "ideas_craft",
                "realism_level": "hard_speculative",
                "pacing": "fast",
                "prose_style": "Direkte, analytisk og letlæselig",
                "primary_themes": ["videnskab", "samarbejde", "overlevelse"],
                "strengths": ["klog problemløsning", "godt tempo"],
                "common_criticisms": ["lidt flade bipersoner", "teknisk jargon"],
                "summary_of_appeal": "En opfindsom rumrejse bygget på realistisk fysik.",
            }
        if "Foreslå" in system_prompt:
            return {
                "proposals": [
                    {"title": "Project Hail Mary", "author": "Andy Weir", "language": "en"},
                    {"title": "Completely Hallucinated Fake Book", "author": "Ghost Author", "language": "en"},
                ]
            }
        return {}

    # AuthorProfile cached on second call
    ap1 = asyncio.run(ensure_author_profile(db, "Andy Weir", cfg, transport=transport, llm_caller=fake_llm))
    ap2 = asyncio.run(ensure_author_profile(db, "Andy Weir", cfg, transport=transport, llm_caller=fake_llm))
    assert ap1["profile"]["research_depth"] == "high"
    assert ap2["author_key"] == ap1["author_key"]
    assert calls["author"] == 1

    # BookProfile validated & cached
    cand = upsert_book_candidate(db, {"title": "Project Hail Mary", "author": "Andy Weir", "source": "tbr"})
    bp1 = asyncio.run(ensure_book_profile(db, cand, cfg, transport=transport, llm_caller=fake_llm))
    bp2 = asyncio.run(ensure_book_profile(db, bp1, cfg, transport=transport, llm_caller=fake_llm))
    assert bp1["profile"]["primary_driver"] == "ideas_craft"
    assert bp2["id"] == bp1["id"]
    assert calls["book"] == 1

    # Hallucination verification gate: real passes, hallucinated is 100% rejected
    verified_ok = asyncio.run(verify_book_candidate_externally("Project Hail Mary", "Andy Weir", cfg, transport=transport))
    verified_bad = asyncio.run(verify_book_candidate_externally("Completely Hallucinated Fake Book", "Ghost Author", cfg, transport=transport))
    assert verified_ok is not None and verified_ok["openlibrary_key"] == "/works/OL123W"
    assert verified_bad is None

    seeds, rejected = asyncio.run(
        generate_llm_seed_candidates({"core_summary": "test", "hypotheses": []}, [], cfg, transport=transport, llm_caller=fake_llm)
    )
    assert len(seeds) == 1
    assert seeds[0]["title"] == "Project Hail Mary"
    assert rejected == 1


# ---------------------------------------------------------------------
# 3. Taste Synthesis, Beta 90d Time Decay, Hypotheses & A/B Calibration
# ---------------------------------------------------------------------


def test_taste_synthesis_incremental_full_and_calibration(tmp_path, monkeypatch):
    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key", enable_time_decay_beta=False)

    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    upsert_signal(db, signal_key="gr:1", title="Fav 1", author="A", signal_type="favorite", weight=2.0, rating=5, signal_date="2025-01-01", updated_at=t0.isoformat())
    upsert_signal(db, signal_key="gr:2", title="Like 1", author="B", signal_type="like", weight=1.0, rating=4, signal_date="2026-11-25", updated_at=t0.isoformat())
    upsert_signal(db, signal_key="gr:3", title="Dislike 1", author="C", signal_type="dislike", weight=-1.0, rating=2, signal_date="2026-11-20", updated_at=t0.isoformat())

    # Save an A/B calibration response (initially uncompressed)
    save_calibration_responses(db, [{
        "tested_axis": "Håndværk vs. melodrama",
        "premise_a": "Ingeniører bygger en bro i 1400-tallet.",
        "premise_b": "Et hedt trekantsdrama på et gods.",
        "choice": "A",
        "optional_note": "Elsker konkret faglighed",
    }])

    captured_prompts: list[dict] = []

    async def fake_llm(system_prompt, user_prompt, **kwargs):
        if "A/B-kalibreringskort" in system_prompt:
            return {
                "questions": [
                    {"tested_axis": "Episk vs. intim", "premise_a": "Et århundrede.", "premise_b": "Én uge."},
                    {"tested_axis": "Hard vs. soft", "premise_a": "Fysik-drevet.", "premise_b": "Psykologisk."},
                    {"tested_axis": "Tempo", "premise_a": "Slow burn.", "premise_b": "Hurtigt plot."},
                ]
            }
        data = json.loads(user_prompt)
        captured_prompts.append({"sys": system_prompt, "user": data})
        return {
            "core_summary": "Brugeren foretrækker nøgtern, forskningsbaseret fiktion med stærkt håndværk.",
            "hypotheses": [
                {"id": "h1", "statement": "Elsker første-principper problemløsning", "polarity": "like"},
                {"id": "h2", "statement": "Fravælger tungt familiedrama", "polarity": "dislike"},
                {"id": "h3", "statement": "Sætter pris på rolig opbygning", "polarity": "nuance"},
            ],
        }

    # First run: full synthesis
    r1 = asyncio.run(synthesize_taste_summary(db, cfg, llm_caller=fake_llm, now=t0))
    assert r1["mode"] == "full"
    assert r1["calibrations_used"] == 1
    assert len(list_calibration_responses(db, uncompressed_only=True)) == 0

    # Confirm h1 and reject h2
    apply_hypothesis_action(db, hypothesis_id="h1", action="confirm")
    apply_hypothesis_action(db, hypothesis_id="h2", action="reject")

    # Add 3 new signals -> triggers incremental mode
    t1 = t0 + timedelta(days=5)
    for idx in (4, 5, 6):
        upsert_signal(db, signal_key=f"gr:{idx}", title=f"Book {idx}", author="D", signal_type="like", weight=1.0, rating=4, updated_at=t1.isoformat())

    r2 = asyncio.run(synthesize_taste_summary(db, cfg, llm_caller=fake_llm, now=t1))
    assert r2["mode"] == "incremental"
    # Confirmed & rejected preserved, no duplicate of h1
    hyps = get_taste_summary(db)["hypotheses"]
    assert any(h["id"] == "h1" and h["status"] == "confirmed" for h in hyps)
    assert any(h["id"] == "h2" and h["status"] == "rejected" for h in hyps)
    assert len([h for h in hyps if "første-principper" in h["statement"].lower()]) == 1

    # Enable Beta 90-day time decay -> full recompute loads ALL calibrations regardless of compressed_at
    cfg_decay = save_discovery_config(db, enable_time_decay_beta=True)
    r3 = asyncio.run(synthesize_taste_summary(db, cfg_decay, force_full=True, llm_caller=fake_llm, now=t1))
    assert r3["mode"] == "full"
    assert r3["time_decay_enabled"] is True
    assert r3["calibrations_used"] == 1  # Previously compressed A/B was reloaded!
    last_call = captured_prompts[-1]
    assert "90 dage" in last_call["sys"]
    assert any(s.get("recency") in ("recent_90d", "historical") for s in last_call["user"]["book_signals"])

    # Calibration question generation
    q_res = asyncio.run(generate_calibration_questions(db, cfg_decay, llm_caller=fake_llm))
    assert q_res["status"] == "ok"
    assert len(q_res["questions"]) == 3


# ---------------------------------------------------------------------
# 4. Blind 3x10 Reranker, Relative Wildcard Rescue & Truncated JSON Salvage
# ---------------------------------------------------------------------


def test_blind_reranker_wildcard_rescue_and_salvage(tmp_path, monkeypatch):
    # Partial JSON salvage helper
    truncated = '{"results": [{"candidate_index": 1, "reasoning": "God", "rerank_score": 82, "match_reason": "Fin"}, {"candidate_ind'
    salvaged = extract_partial_json_array_objects(truncated, "results")
    assert len(salvaged) == 1
    assert salvaged[0]["rerank_score"] == 82

    # Parse JSON stripping think block & fences
    parsed = parse_json_object('<think>hmm</think>\n```json\n{"ok": true}\n```')
    assert parsed == {"ok": True}

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")

    # Seed 4 safe candidates + 2 wildcards
    safe_cands = [
        upsert_book_candidate(db, {"title": f"Safe Book {i}", "author": f"Author {i}", "source": "cf", "language": "en"})
        for i in range(1, 5)
    ]
    wild_pass = upsert_book_candidate(db, {"title": "Wild Pass", "author": "W1", "source": "llm_seed", "language": "en"})
    wild_fail = upsert_book_candidate(db, {"title": "Wild Fail", "author": "W2", "source": "llm_seed", "language": "en"})
    upsert_book_candidate(db, {"title": "TBR One", "author": "T1", "source": "tbr", "language": "da", "pages": 320})

    # Verify blindness: prompt must NOT contain 'llm_seed' or 'is_wildcard'
    seen_prompts: list[str] = []

    async def fake_rerank_llm(system_prompt, user_prompt, **kwargs):
        if "bogprofil" in system_prompt:
            return {
                "primary_driver": "plot", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Klar", "primary_themes": ["historie", "håndværk"],
                "strengths": ["god"], "common_criticisms": ["lidt lang"], "summary_of_appeal": "Fin bog.",
            }
        if "forfatterprofil" in system_prompt:
            return {
                "writing_style": "Klar", "typical_themes": ["historie"],
                "research_depth": "high", "melodrama_risk": "low", "short_summary": "God forfatter.",
            }
        if "Foreslå" in system_prompt:
            return {"proposals": []}
        seen_prompts.append(user_prompt)
        data = json.loads(user_prompt)
        results = []
        for c in data["candidates"]:
            t = c["title"]
            # safe median = median([60, 70, 80, 90]) = 75
            score_map = {
                "Safe Book 1": 60,
                "Safe Book 2": 70,
                "Safe Book 3": 80,
                "Safe Book 4": 90,
                "Wild Pass": 85,   # >= 75 AND >= 70 -> RESCUED!
                "Wild Fail": 72,   # >= 70 BUT < safe_median (75) -> NOT rescued!
                "TBR One": 88,
            }
            results.append({
                "candidate_index": c["candidate_index"],
                "reasoning": "Analyseret før score.",
                "rerank_score": score_map.get(t, 50),
                "match_reason": f"Matcher fordi {t}.",
            })
        return {"results": results}

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=fake_rerank_llm, seed=42))
    assert res["status"] == "completed"
    assert res["wildcards_rescued"] == 1
    assert seen_prompts and "llm_seed" not in seen_prompts[0] and "is_wildcard" not in seen_prompts[0]

    feed = get_recommendation_feed(db, "for_you")
    titles = {x["title"]: x for x in feed}
    assert "Wild Pass" in titles and titles["Wild Pass"]["is_wildcard_rescue"] is True
    assert "Wild Fail" not in titles
    assert len(titles) == 5

    # Also test TBR ranking
    tbr_res = asyncio.run(run_discovery_pipeline(db, feed_type="tbr", cfg=cfg, transport=transport, llm_caller=fake_rerank_llm, seed=42))
    assert tbr_res["ranked"] == 1
    tbr_feed = get_recommendation_feed(db, "tbr")
    assert tbr_feed[0]["title"] == "TBR One"
    assert tbr_feed[0]["rerank_score"] == 88.0


# ---------------------------------------------------------------------
# 5. Concept Hunters ("Bog-Jagter")
# ---------------------------------------------------------------------


def test_concept_hunt_scoring_gate_and_edit_reset(tmp_path, monkeypatch):
    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")

    upsert_book_candidate(db, {"title": "The Cathedral Builder", "author": "Craft Master", "language": "en", "source": "hunt"})
    upsert_book_candidate(db, {"title": "Pure Romance", "author": "Drama Queen", "language": "en", "source": "hunt"})

    hunt = create_hunt(
        db,
        name="Historisk håndværk",
        description="Bøger om middelalderligt byggeri og første-principper.",
        seed_authors=["Craft Master"],
        languages=["en", "da"],
    )

    async def fake_hunt_llm(system_prompt, user_prompt, **kwargs):
        if "Foreslå" in system_prompt:
            return {"proposals": []}
        if "bogprofil" in system_prompt:
            return {
                "primary_driver": "ideas_craft", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Nøgtern", "primary_themes": ["byggeri", "historie"],
                "strengths": ["faglig dybde"], "common_criticisms": ["langsom start"], "summary_of_appeal": "Fin.",
            }
        data = json.loads(user_prompt)
        out = []
        for c in data["candidates"]:
            if c["title"] == "The Cathedral Builder":
                out.append({
                    "candidate_index": c["candidate_index"],
                    "reasoning": "Rammer håndværk og smag.",
                    "concept_score": 90,
                    "taste_score": 80,
                    "evidence_summary": "Fokus på stenhuggeri og arkitektur.",
                    "taste_match_reason": "Passer til præferencen for research.",
                })
            else:
                out.append({
                    "candidate_index": c["candidate_index"],
                    "reasoning": "Ingen håndværk.",
                    "concept_score": 30,  # Below 60 gate!
                    "taste_score": 90,
                    "evidence_summary": "Kun romantik.",
                    "taste_match_reason": "Matcher ikke.",
                })
        return {"results": out}

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res = asyncio.run(run_book_hunt(db, hunt["id"], cfg=cfg, transport=transport, llm_caller=fake_hunt_llm))
    assert res["matches_above_gate"] == 1

    feed = get_hunt_feed(db, hunt["id"])
    assert len(feed) == 1
    assert feed[0]["title"] == "The Cathedral Builder"
    # combined = 0.45 * 90 + 0.55 * 80 = 40.5 + 44.0 = 84.5
    assert feed[0]["combined_score"] == 84.5

    # Updating description clears stale matches
    updated = update_hunt(db, hunt["id"], description="Tidlig medicin og kirurgi i 1800-tallet.")
    assert updated["match_count"] == 0
    assert get_hunt_feed(db, hunt["id"]) == []


# ---------------------------------------------------------------------
# 6. API Endpoints, Actions, Background Queue, Graceful Degradation & Two-Zone Security
# ---------------------------------------------------------------------


def test_discovery_api_graceful_no_llm_actions_queue_and_security(tmp_path, monkeypatch):
    db = _make_isolated_db(tmp_path, monkeypatch)
    book_job_queue._jobs.clear()
    # Explicitly no LLM API key (graceful degradation mode)
    monkeypatch.delenv("ORDPRESSE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    cand_da = upsert_book_candidate(db, {"goodreads_id": "55501", "title": "Dansk Kort Bog", "author": "Hans Jensen", "language": "da", "pages": 240, "source": "cf"})
    cand_en = upsert_book_candidate(db, {"goodreads_id": "55502", "title": "Long English Book", "author": "Jane Smith", "language": "en", "pages": 820, "source": "cf"})

    from ordpresse.services.goodreads_sync import GoodreadsSyncService

    monkeypatch.setattr(
        GoodreadsSyncService,
        "add_to_want_to_read",
        AsyncMock(return_value={"status": "synced", "remote_synced": True, "goodreads_book_id": "55501", "detail": ""}),
    )

    with TestClient(app) as client:
        # Security Layer 1: External Cloudflare request must get 404
        ext_resp = client.get("/api/discovery/feed", headers={"CF-Connecting-IP": "1.2.3.4"})
        assert ext_resp.status_code == 404

        # Security Layer 2: Unauthenticated LAN request must get 401
        client.cookies.clear()
        unauth_resp = client.get("/api/discovery/feed")
        assert unauth_resp.status_code == 401

        # Authenticate LAN session
        client.cookies.set("ordpresse_session", create_session_token(db))

        # Queue background discovery run without LLM key (metadata-only fallback)
        run_resp = client.post("/api/discovery/run?feed=for_you")
        assert run_resp.status_code == 202
        assert run_resp.json()["status"] == "queued"

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            jobs = client.get("/api/discovery/jobs").json()
            if jobs["active_count"] == 0:
                break
            time.sleep(0.05)

        feed_all = client.get("/api/discovery/feed?feed=for_you").json()
        assert feed_all["mode"] == "metadata_only"
        assert feed_all["count"] == 2

        # Filter by language and max_pages
        feed_da = client.get("/api/discovery/feed?feed=for_you&language=da&max_pages=300").json()
        assert [x["id"] for x in feed_da["items"]] == [cand_da["id"]]

        # + Want-to-Read action
        wtr_resp = client.post(f"/api/discovery/candidates/{cand_da['id']}/want-to-read")
        assert wtr_resp.status_code == 200
        assert wtr_resp.json()["remote_synced"] is True

        # Dismiss action removes book immediately and logs negative signal
        dis_resp = client.post(f"/api/discovery/candidates/{cand_en['id']}/dismiss")
        assert dis_resp.status_code == 200
        assert dis_resp.json()["signal"]["signal_type"] == "dismissed"

        feed_after = client.get("/api/discovery/feed?feed=for_you").json()
        assert all(x["id"] != cand_en["id"] for x in feed_after["items"])

        # Calibration gracefully reports not_configured without LLM key (no 500)
        cal_resp = client.post("/api/discovery/calibration/generate")
        assert cal_resp.status_code == 200
        assert cal_resp.json()["status"] == "not_configured"


# ---------------------------------------------------------------------
# 7. Adversarial Review Regression Tests (#1-#9)
# ---------------------------------------------------------------------


def test_resync_idempotency_and_no_duplicate_dnf(tmp_path, monkeypatch):
    """Unchanged Goodreads re-sync must NOT bump updated_at or create duplicate norm: DNF signals."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    now_ts = int(datetime(2026, 12, 28, tzinfo=timezone.utc).timestamp())
    old_ts = now_ts - 80 * 86400

    # CrossPoint has stagnant 22% progress for a book that IS rated on Goodreads
    db.upsert_crosspoint_snapshot({
        "document": "doc_dup", "title": "Shared Book", "authors": "Known Author",
        "percentage": 22.0, "status": "reading", "remote_timestamp": old_ts,
    })

    class FakeGR:
        async def fetch_read_shelf(self, max_pages=3):
            return [{
                "goodreads_book_id": "777",
                "title": "Shared Book",
                "author": "Known Author",
                "rating": 5,
                "review_text": "Top!",
                "date_read": "2026-05-01",
            }]

        async def refresh_want_to_read(self, force=False):
            return []

    asyncio.run(sync_discovery_signals(db, FakeGR(), fetch_remote=True, now_ts=now_ts))
    sig_before = list_signals(db)[0]
    old_upd = "2026-01-01T00:00:00+00:00"
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                "UPDATE discovery_signals SET updated_at = ? WHERE signal_key = ?",
                (old_upd, sig_before["signal_key"]),
            )

    # Re-sync with identical data must keep updated_at unchanged
    asyncio.run(sync_discovery_signals(db, FakeGR(), fetch_remote=True, now_ts=now_ts))
    sig_after = list_signals(db)[0]
    assert sig_after["updated_at"] == old_upd

    # Re-sync with fetch_remote=False must NOT emit a duplicate norm: DNF row
    asyncio.run(sync_discovery_signals(db, FakeGR(), fetch_remote=False, now_ts=now_ts))
    all_sigs = list_signals(db)
    assert len(all_sigs) == 1
    assert all_sigs[0]["signal_key"] == "gr:777"
    assert all_sigs[0]["signal_type"] == "favorite"


def test_taste_profiles_signal_books_and_allows_few_new_hypotheses(tmp_path, monkeypatch):
    """synthesize_taste_summary must profile unprofiled signal books and NOT fail when <3 new hypotheses returned."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")
    c1 = upsert_book_candidate(db, {"goodreads_id": "11", "title": "Book A", "author": "Auth A", "source": "signal"})
    upsert_signal(db, signal_key="gr:11", goodreads_id="11", title="Book A", author="Auth A", signal_type="favorite", weight=2.0, rating=5, candidate_id=c1["id"])
    upsert_signal(db, signal_key="gr:12", goodreads_id="12", title="Book B", author="Auth B", signal_type="like", weight=1.0, rating=4)

    # Seed existing summary with 8 confirmed hypotheses
    from ordpresse.services.discovery.store import save_taste_summary
    save_taste_summary(
        db,
        core_summary="Eksisterende profil",
        hypotheses=[{"id": f"h{i}", "statement": f"Bekræftet udsagn {i}", "polarity": "like", "status": "confirmed"} for i in range(1, 9)],
        time_decay_enabled=False,
        signals_count_at_gen=2,
        generated_at="2026-01-01T00:00:00+00:00",
    )

    profile_calls = {"count": 0}
    saw_book_profile = {"ok": False}

    async def fake_llm(system_prompt, user_prompt, **kwargs):
        if "kondenseret bogprofil" in system_prompt:
            profile_calls["count"] += 1
            return {
                "primary_driver": "ideas_craft", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Præcis", "primary_themes": ["håndværk", "historie"],
                "strengths": ["dybde"], "common_criticisms": ["langsom"], "summary_of_appeal": "Fin bog.",
            }
        data = json.loads(user_prompt)
        if any("book_profile" in s for s in data.get("book_signals", [])):
            saw_book_profile["ok"] = True
        # Return only 1 new hypothesis (previously crashed with ValidationError min_length=3!)
        return {
            "core_summary": "Opdateret profil med mange bekræftede hypoteser.",
            "hypotheses": [{"id": "new1", "statement": "Foretrækker nøgterne dialoger", "polarity": "like"}],
        }

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res = asyncio.run(synthesize_taste_summary(db, cfg, force_full=True, transport=transport, llm_caller=fake_llm))
    assert res["status"] == "completed"
    assert profile_calls["count"] >= 1
    assert saw_book_profile["ok"] is True
    assert len(res["summary"]["hypotheses"]) == 9


def test_transient_llm_error_preserves_existing_feed_and_hunt_cascade(tmp_path, monkeypatch):
    """Empty rerank output with warnings must preserve book_recommendations; delete_hunt leaves 0 orphans."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")
    cand = upsert_book_candidate(db, {"goodreads_id": "901", "title": "Kept Book", "author": "Good Auth", "source": "cf"})
    from ordpresse.services.discovery.store import delete_hunt, replace_or_upsert_recommendations, upsert_hunt_match
    replace_or_upsert_recommendations(db, "for_you", [{"candidate_id": cand["id"], "rerank_score": 88.0, "match_reason": "God"}])

    async def failing_llm(system_prompt, user_prompt, **kwargs):
        if "bogprofil" in system_prompt:
            return {
                "primary_driver": "plot", "realism_level": "contemporary_realistic", "pacing": "fast",
                "prose_style": "Klar", "primary_themes": ["spænding", "drama"],
                "strengths": ["godt tempo"], "common_criticisms": ["kort"], "summary_of_appeal": "Fin.",
            }
        raise RuntimeError("Simulated 429 rate limit")

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=failing_llm))
    assert res["status"] == "partial_error"
    assert len(get_recommendation_feed(db, "for_you")) == 1  # NOT wiped!

    # Delete hunt must remove all matches (no orphans)
    hunt = create_hunt(db, name="Test Hunt", description="Test beskrivelse for cascade sletning.")
    upsert_hunt_match(db, hunt_id=hunt["id"], candidate_id=cand["id"], concept_score=80, taste_score=75)
    assert delete_hunt(db, hunt["id"]) is True
    rem = db.cache_conn.execute("SELECT COUNT(*) FROM book_hunt_matches WHERE hunt_id = ?", (hunt["id"],)).fetchone()[0]
    assert rem == 0


def test_candidate_goodreads_id_collision_no_integrity_error(tmp_path, monkeypatch):
    """Merging candidate metadata when goodreads_id belongs to another row must not raise IntegrityError."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    r1 = upsert_book_candidate(db, {"goodreads_id": "444", "title": "Original Title", "author": "Auth X", "source": "cf"})
    r2 = upsert_book_candidate(db, {"openlibrary_key": "/works/OL999W", "title": "Alt Title", "author": "Auth Y", "source": "hunt"})
    assert r1["id"] != r2["id"]
    # Merging with conflicting goodreads_id resolves cleanly without IntegrityError
    merged = upsert_book_candidate(db, {"openlibrary_key": "/works/OL999W", "goodreads_id": "444", "title": "Alt Title", "author": "Auth Y", "source": "hunt"})
    assert merged["id"] in (r1["id"], r2["id"])


def test_llm_client_http_retry_and_ssrf_blocking():
    """Test call_json_llm HTTP path + retry + HTTP error + SSRF blocking on obfuscated metadata IPs."""
    from ordpresse.services.discovery.llm_client import call_json_llm, validate_llm_base_url

    for bad_url in (
        "http://metadata.google.internal/v1",
        "http://169.254.169.254/v1",
        "http://2852039166/v1",  # decimal 169.254.169.254
        "http://[::ffff:169.254.169.254]/v1",
    ):
        with pytest.raises(ValueError):
            validate_llm_base_url(bad_url)

    # LAN / local Ollama remains allowed
    assert validate_llm_base_url("http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/v1"

    attempts = {"n": 0}

    def mock_llm_http(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "NOT JSON AT ALL"}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

    cfg = {"llm_api_key": "sk-test", "llm_api_base_url": "https://api.example.com/v1", "llm_model": "test-model"}
    out = asyncio.run(
        call_json_llm(cfg, system_prompt="sys", user_prompt="usr", retries=1, transport=httpx.MockTransport(mock_llm_http))
    )
    assert out == {"ok": True}
    assert attempts["n"] == 2

    def mock_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal failure")

    with pytest.raises(RuntimeError, match="HTTP 500"):
        asyncio.run(call_json_llm(cfg, system_prompt="sys", user_prompt="usr", transport=httpx.MockTransport(mock_500)))


def test_hardcover_cached_tags_dict_parsing():
    """Hardcover cached_tags dict format must extract actual tag names and moods, not dict keys."""
    from ordpresse.services.discovery.enrichment import _parse_hardcover_result_fields

    parsed = _parse_hardcover_result_fields(
        {
            "id": 42,
            "title": "Test Book",
            "author_names": ["Author A"],
            "cached_tags": {
                "Genre": [{"tag": "Historical Fiction"}, {"name": "Science"}],
                "Mood": [{"tag": "Reflective"}, "Analytical"],
            },
        },
        "Test Book",
        "Author A",
    )
    assert "Historical Fiction" in parsed["tags"]
    assert "Science" in parsed["tags"]
    assert "Genre" not in parsed["tags"]
    assert "Reflective" in parsed["moods"]
    assert "Analytical" in parsed["moods"]


def test_discovery_queue_does_not_block_download_queue():
    """Slow discovery job must run on separate queue so book downloads are never blocked."""
    import asyncio as _asyncio
    from ordpresse.services.book_jobs import BookJobQueueService

    svc = BookJobQueueService(mirror_prober=None, laundry_service=None, fxl_converter=None)

    async def _run():
        started_dl = _asyncio.Event()
        disc_gate = _asyncio.Event()

        async def slow_discovery(job):
            await disc_gate.wait()
            return {"status": "done"}

        async def fake_dl(job):
            started_dl.set()
            job.status = "done"
            job.progress_pct = 100

        svc._run_download_job = fake_dl  # type: ignore[method-assign]
        svc.enqueue_discovery("disc:test", "Slow Discovery", slow_discovery)
        svc.enqueue_download("0" * 32, title="Fast Book", author="Author", target_format="epub")
        await _asyncio.wait_for(started_dl.wait(), timeout=2.0)
        disc_gate.set()
        await svc.wait_until_idle(timeout=2.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------
# 8. Round 2 Regression Tests
# ---------------------------------------------------------------------


def test_book_job_queue_separate_event_loops():
    """Starting discovery worker on a new loop must not leave download worker bound to an old closed loop."""
    from ordpresse.services.book_jobs import BookJobQueueService

    svc = BookJobQueueService(mirror_prober=None, laundry_service=None, fxl_converter=None)

    async def _run_dl():
        done = asyncio.Event()

        async def fake_dl(job):
            done.set()
            job.status = "done"

        svc._run_download_job = fake_dl  # type: ignore[method-assign]
        svc.enqueue_download("1" * 32, title="Loop 1 Book", author="A", target_format="epub")
        await asyncio.wait_for(done.wait(), timeout=2.0)

    async def _run_both_new_loop():
        disc_done = asyncio.Event()
        dl_done = asyncio.Event()

        async def fake_disc(job):
            disc_done.set()
            return {"ok": True}

        async def fake_dl(job):
            dl_done.set()
            job.status = "done"

        svc._run_download_job = fake_dl  # type: ignore[method-assign]
        # Start discovery FIRST on loop 2, then download on loop 2
        svc.enqueue_discovery("disc:loop2", "Loop 2 Disc", fake_disc)
        svc.enqueue_download("2" * 32, title="Loop 2 Book", author="B", target_format="epub")
        await asyncio.wait_for(disc_done.wait(), timeout=2.0)
        await asyncio.wait_for(dl_done.wait(), timeout=2.0)

    asyncio.run(_run_dl())
    asyncio.run(_run_both_new_loop())


def test_goodreads_add_wtr_no_local_id_pollution_and_auth_expiry(tmp_path, monkeypatch):
    """add_to_want_to_read must never insert 'local:...' into goodreads_want_to_read and must expire session on auth error."""
    from ordpresse.services.goodreads_sync import GoodreadsSyncService

    db = _make_isolated_db(tmp_path, monkeypatch)
    db.save_goodreads_config(enabled=True, cookie_header="session-id=expired", user_id="123", session_valid=True)

    def expired_gr(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<title>Sign in</title><form name='ap_signin_form'>Sign in</form>",
            request=httpx.Request("GET", "https://www.goodreads.com/user/sign_in"),
        )

    gr = GoodreadsSyncService(db=db, transport=httpx.MockTransport(expired_gr))
    # Auth error on fetch_read_shelf marks session invalid
    assert asyncio.run(gr.fetch_read_shelf()) == []
    assert db.get_goodreads_config()["session_valid"] is False

    # Reset valid flag and verify add_to_want_to_read marks expired + does NOT pollute goodreads_want_to_read
    db.save_goodreads_config(session_valid=True)
    res = asyncio.run(gr.add_to_want_to_read(goodreads_book_id="", title="Unmapped Book", author="No ID"))
    assert res["status"] == "needs_auth"
    assert db.get_goodreads_config()["session_valid"] is False
    assert db.list_goodreads_want_to_read() == []

    # API endpoint still promotes candidate to local TBR pool without polluting goodreads_want_to_read
    from ordpresse.services.goodreads_sync import GoodreadsSyncService

    cand = upsert_book_candidate(db, {"title": "Promote Me", "author": "Auth Z", "source": "cf"})
    monkeypatch.setattr(GoodreadsSyncService, "add_to_want_to_read", AsyncMock(return_value={"status": "local_only", "remote_synced": False, "goodreads_book_id": "", "detail": ""}))
    with TestClient(app) as client:
        r = client.post(f"/api/discovery/candidates/{cand['id']}/want-to-read")
        assert r.status_code == 200
    assert any(c["id"] == cand["id"] for c in list_book_candidates(db, source="tbr"))


def test_parse_gr_book_page_no_soup_fallback_and_next_data():
    """Without relatedWorks container, must NOT scrape unrelated links or self; __NEXT_DATA__ must work."""
    html_no_container = """
    <html><body>
      <nav><a href="/book/show/99999-nav-link">Nav Book</a></nav>
      <a href="/book/show/11111-self">Self Book</a>
    </body></html>
    """
    ctx1 = parse_book_page_discovery_context(html_no_container, current_book_id="11111")
    assert ctx1["similar_books"] == []

    next_json = {
        "props": {
            "pageProps": {
                "book": {
                    "__typename": "Book",
                    "title": "Main Book",
                    "description": "<p>A detailed historical craft novel.</p>",
                    "bookGenres": [{"genre": {"name": "Historical Fiction"}}],
                    "similarBooks": [
                        {"__typename": "Book", "legacyId": "11111", "title": "Main Book"},
                        {"__typename": "Book", "legacyId": "22222", "title": "Real Neighbor", "primaryContributorEdge": {"node": {"name": "Neighbor Auth"}}},
                    ],
                }
            }
        }
    }
    html_next = f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_json)}</script></body></html>'
    ctx2 = parse_book_page_discovery_context(html_next, current_book_id="11111")
    assert "historical craft" in ctx2["description"]
    assert "Historical Fiction" in ctx2["tags"]
    assert len(ctx2["similar_books"]) == 1
    assert ctx2["similar_books"][0]["goodreads_id"] == "22222"


def test_clear_llm_key_disables_env_fallback(tmp_path, monkeypatch):
    """Clearing LLM API key must disable LLM even when ORDPRESSE_LLM_API_KEY env var is set."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("ORDPRESSE_LLM_API_KEY", "sk-env-secret-123456")

    with TestClient(app) as client:
        c0 = client.get("/api/discovery/config").json()
        assert c0["llm_configured"] is True
        assert c0["llm_key_source"] == "env"

        c1 = client.patch("/api/discovery/config", json={"clear_llm_api_key": True}).json()
        assert c1["llm_configured"] is False
        assert c1["llm_key_source"] == "disabled"

        c2 = client.patch("/api/discovery/config", json={"llm_api_key": "sk-db-new-999999"}).json()
        assert c2["llm_configured"] is True
        assert c2["llm_key_source"] == "db"


def test_strict_language_filter_and_proxy_safe_signal_patch(tmp_path, monkeypatch):
    """Selecting language=da must exclude unknown-language books; PATCH /api/discovery/signals handles '/' in title."""
    from ordpresse.services.discovery.store import get_discovery_config, replace_or_upsert_recommendations

    db = _make_isolated_db(tmp_path, monkeypatch)
    c_da = upsert_book_candidate(db, {"title": "Rødder i jorden", "author": "Dansk Forf", "language": "da", "source": "cf"})
    c_unk = upsert_book_candidate(db, {"title": "Dune", "author": "Frank Herbert", "language": "", "source": "cf"})
    replace_or_upsert_recommendations(db, "for_you", [
        {"candidate_id": c_da["id"], "rerank_score": 80.0, "match_reason": "da"},
        {"candidate_id": c_unk["id"], "rerank_score": 90.0, "match_reason": "unknown"},
    ])
    da_only = get_recommendation_feed(db, "for_you", language="da")
    assert [x["id"] for x in da_only] == [c_da["id"]]

    sig_key = "norm:krig/fred::tolstoj"
    upsert_signal(db, signal_key=sig_key, title="Krig/Fred", author="Tolstoj", signal_type="dnf", weight=-1.0, progress_pct=20.0)
    with TestClient(app) as client:
        r = client.patch("/api/discovery/signals", json={"signal_key": sig_key, "dnf_overridden": True})
        assert r.status_code == 200
        assert r.json()["signal"]["dnf_overridden"] is True


def test_rejected_hypothesis_cap_and_idempotent_reject(tmp_path, monkeypatch):
    """Rejected hypotheses must be capped at 20, and rejecting an already-rejected hypothesis returns changed=False."""
    from ordpresse.services.discovery.store import save_taste_summary
    from ordpresse.services.discovery.taste import _merge_hypotheses

    db = _make_isolated_db(tmp_path, monkeypatch)
    many_rejected = [
        {"id": f"r{i}", "statement": f"Afvist udsagn nummer {i} om emne {i}", "polarity": "dislike", "status": "rejected"}
        for i in range(30)
    ]
    merged = _merge_hypotheses([], many_rejected)
    assert len([h for h in merged if h["status"] == "rejected"]) == 20

    save_taste_summary(
        db,
        core_summary="Test",
        hypotheses=[{"id": "h1", "statement": "Afvist ting", "polarity": "dislike", "status": "rejected"}],
        time_decay_enabled=False,
        signals_count_at_gen=1,
    )
    _, changed = apply_hypothesis_action(db, hypothesis_id="h1", action="reject")
    assert changed is False


def test_hardcover_cover_host_allowed():
    """assets.hardcover.app must be permitted by metadata_enrichment cover proxy allowlist."""
    from ordpresse.services.metadata_enrichment import _is_allowed_cover_url

    assert _is_allowed_cover_url("https://assets.hardcover.app/edition/12345/cover.jpg") != ""


# ---------------------------------------------------------------------
# 9. Round 5 Regression Tests
# ---------------------------------------------------------------------


def test_multidevice_dnf_aggregation_and_stale_dnf_cleanup(tmp_path, monkeypatch):
    """Recent/progressed KOReader entry must override stagnant CrossPoint DNF and delete stale implicit DNF."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    now_ts = int(datetime(2026, 12, 28, tzinfo=timezone.utc).timestamp())
    old_ts = now_ts - 80 * 86400
    recent_ts = now_ts - 5 * 86400

    # CrossPoint stuck at 22% (80d old), KOReader progressed to 80% (5d old) -> NOT DNF
    db.upsert_crosspoint_snapshot({
        "document": "doc_multi", "title": "Multi Device Book", "authors": "Sync Author",
        "percentage": 22.0, "status": "reading", "remote_timestamp": old_ts,
    })
    db.upsert_reading_progress(
        partial_md5="koreader_multi",
        title="Multi Device Book",
        author="Sync Author",
        percentage=80.0,
    )
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                "UPDATE reading_progress SET updated_at = ? WHERE partial_md5 = ?",
                (recent_ts, "koreader_multi"),
            )

    # Book 2: previously recorded implicit DNF, now resumed recently on CrossPoint
    db.upsert_crosspoint_snapshot({
        "document": "doc_resumed", "title": "Resumed Book", "authors": "Comeback Author",
        "percentage": 24.0, "status": "reading", "remote_timestamp": old_ts,
    })
    res1 = asyncio.run(sync_discovery_signals(db, None, fetch_remote=False, now_ts=now_ts))
    assert res1["dnf_synced"] == 1
    sigs1 = {s["title"]: s for s in list_signals(db)}
    assert "Multi Device Book" not in sigs1
    assert sigs1["Resumed Book"]["signal_type"] == "dnf"

    # Now user resumes "Resumed Book" (recent timestamp at 28%)
    db.upsert_crosspoint_snapshot({
        "document": "doc_resumed", "title": "Resumed Book", "authors": "Comeback Author",
        "percentage": 28.0, "status": "reading", "remote_timestamp": recent_ts,
    })
    res2 = asyncio.run(sync_discovery_signals(db, None, fetch_remote=False, now_ts=now_ts))
    assert res2["dnf_synced"] == 0
    sigs2 = {s["title"]: s for s in list_signals(db)}
    assert "Resumed Book" not in sigs2


def test_patch_taste_summary_409_does_not_mutate_when_locked(tmp_path, monkeypatch):
    """Holding _taste_recompute_lock must return 409 WITHOUT persisting enable_time_decay_beta or hypothesis edits."""
    from ordpresse.services.discovery.store import save_taste_summary
    from ordpresse.web.routers import discovery as disc_router

    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, llm_api_key="sk-test", enable_time_decay_beta=False)
    save_taste_summary(
        db,
        core_summary="Original",
        hypotheses=[{"id": "h1", "statement": "Original stmt", "polarity": "like", "status": "inferred"}],
        time_decay_enabled=False,
        signals_count_at_gen=1,
    )

    async def _run():
        async with disc_router._taste_recompute_lock:
            with TestClient(app) as client:
                r1 = client.patch("/api/discovery/taste-summary", json={"enable_time_decay_beta": True})
                assert r1.status_code == 409
                r2 = client.patch(
                    "/api/discovery/taste-summary",
                    json={"hypothesis": {"id": "h1", "action": "reject"}},
                )
                assert r2.status_code == 409
                # Non-recomputing confirm still works instantly
                r3 = client.patch(
                    "/api/discovery/taste-summary",
                    json={"hypothesis": {"id": "h1", "action": "confirm"}},
                )
                assert r3.status_code == 200

    asyncio.run(_run())
    assert db.cache_conn.execute("SELECT enable_time_decay_beta FROM discovery_config WHERE id = 1").fetchone()[0] == 0
    hyps = get_taste_summary(db)["hypotheses"]
    assert hyps[0]["status"] == "confirmed"


def test_clear_hardcover_token_disables_env_fallback(tmp_path, monkeypatch):
    """Clearing Hardcover token must disable env fallback until a new token is explicitly saved."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("HARDCOVER_API_TOKEN", "hc-env-secret-123456")

    with TestClient(app) as client:
        c0 = client.get("/api/discovery/config").json()
        assert c0["hardcover_configured"] is True
        assert c0["hardcover_token_source"] == "env"

        c1 = client.patch("/api/discovery/config", json={"clear_hardcover_token": True}).json()
        assert c1["hardcover_configured"] is False
        assert c1["hardcover_disabled"] is True
        assert c1["hardcover_token_source"] == "disabled"

        c2 = client.patch("/api/discovery/config", json={"hardcover_api_token": "hc-db-new-999999"}).json()
        assert c2["hardcover_configured"] is True
        assert c2["hardcover_disabled"] is False
        assert c2["hardcover_token_source"] == "db"


def test_hunt_and_tbr_metadata_to_llm_upgrade_and_hunt_partial_error(tmp_path, monkeypatch):
    """Upgrading from metadata-only to LLM re-evaluates metadata-scored hunt & TBR rows with force=False; hunt returns partial_error on total LLM failure."""
    from ordpresse.services.discovery.store import get_hunt

    db = _make_isolated_db(tmp_path, monkeypatch)
    # 1. Hunt: run once without LLM (metadata-only), then with LLM (force=False)
    upsert_book_candidate(db, {"title": "Bridge Builders", "author": "Craft Auth", "language": "en", "source": "hunt"})
    hunt = create_hunt(db, name="Bridges", description="Historical bridge engineering", seed_authors=["Craft Auth"], languages=["en"])
    cfg_no_llm = save_discovery_config(db, llm_api_key="", llm_disabled=True)
    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res_meta = asyncio.run(run_book_hunt(db, hunt["id"], cfg=cfg_no_llm, transport=transport))
    assert res_meta["mode"] == "metadata_only"
    assert res_meta["evaluated"] == 1

    # Now with LLM: must re-evaluate the metadata-only row even when force=False
    cfg_llm = save_discovery_config(db, llm_api_key="sk-test", llm_disabled=False)

    async def fail_eval_llm(system_prompt, user_prompt, **kwargs):
        if "Foreslå" in system_prompt:
            return {"proposals": []}
        if "bogprofil" in system_prompt:
            return {
                "primary_driver": "ideas_craft", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Nøgtern", "primary_themes": ["byggeri", "historie"],
                "strengths": ["dybde"], "common_criticisms": ["langsom"], "summary_of_appeal": "Fin.",
            }
        raise RuntimeError("Simulated LLM outage")

    res_fail = asyncio.run(run_book_hunt(db, hunt["id"], cfg=cfg_llm, force=False, transport=transport, llm_caller=fail_eval_llm))
    assert res_fail["status"] == "partial_error"

    async def ok_eval_llm(system_prompt, user_prompt, **kwargs):
        if "Foreslå" in system_prompt:
            return {"proposals": []}
        if "bogprofil" in system_prompt:
            return {
                "primary_driver": "ideas_craft", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Nøgtern", "primary_themes": ["byggeri", "historie"],
                "strengths": ["dybde"], "common_criticisms": ["langsom"], "summary_of_appeal": "Fin.",
            }
        data = json.loads(user_prompt)
        return {
            "results": [
                {
                    "candidate_index": c["candidate_index"],
                    "reasoning": "AI vurderet.",
                    "concept_score": 88,
                    "taste_score": 82,
                    "evidence_summary": "Fokus på brobygning.",
                    "taste_match_reason": "Passer til smag.",
                }
                for c in data["candidates"]
            ]
        }

    res_llm = asyncio.run(run_book_hunt(db, hunt["id"], cfg=cfg_llm, force=False, transport=transport, llm_caller=ok_eval_llm))
    assert res_llm["status"] == "completed"
    assert res_llm["evaluated"] == 1
    assert get_hunt_feed(db, hunt["id"])[0]["concept_score"] == 88.0

    # Blocked author must be excluded from hunt["match_count"] too
    save_discovery_config(db, blocked_authors=["Craft Auth"])
    assert get_hunt(db, hunt["id"])["match_count"] == 0

    # 2. TBR (>30): metadata-only rows get re-ranked when upgrading to LLM
    for i in range(32):
        upsert_book_candidate(db, {"goodreads_id": f"800{i}", "title": f"TBR Book {i}", "author": f"Auth {i}", "source": "tbr"})
    res_tbr_meta = asyncio.run(run_discovery_pipeline(db, feed_type="tbr", cfg=cfg_no_llm, transport=transport))
    assert res_tbr_meta["mode"] == "metadata_only"
    assert res_tbr_meta["ranked"] == 30

    async def ok_tbr_llm(system_prompt, user_prompt, **kwargs):
        if "bogprofil" in system_prompt:
            return {
                "primary_driver": "plot", "realism_level": "contemporary_realistic", "pacing": "steady",
                "prose_style": "Klar", "primary_themes": ["drama", "liv"],
                "strengths": ["god"], "common_criticisms": ["kort"], "summary_of_appeal": "Fin.",
            }
        data = json.loads(user_prompt)
        return {
            "results": [
                {
                    "candidate_index": c["candidate_index"],
                    "reasoning": "AI TBR",
                    "rerank_score": 77,
                    "match_reason": "AI-match for TBR.",
                }
                for c in data["candidates"]
            ]
        }

    res_tbr_llm = asyncio.run(run_discovery_pipeline(db, feed_type="tbr", cfg=cfg_llm, transport=transport, llm_caller=ok_tbr_llm))
    assert res_tbr_llm["mode"] == "llm"
    assert res_tbr_llm["ranked"] == 30
    ai_rows = db.cache_conn.execute(
        "SELECT COUNT(*) FROM book_recommendations WHERE feed_type = 'tbr' AND match_reason = 'AI-match for TBR.'"
    ).fetchone()[0]
    assert ai_rows == 30


def test_wtr_demotion_respects_remote_refresh_and_empty_shelf(tmp_path, monkeypatch):
    """Unconfigured/offline WTR must NOT demote local TBR rows with numeric goodreads_id; real remote refresh (including empty shelf) must demote."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    c1 = upsert_book_candidate(db, {"goodreads_id": "99001", "title": "Local Promoted", "author": "Auth 1", "source": "tbr"})
    c2 = upsert_book_candidate(db, {"goodreads_id": "99002", "title": "Still On WTR", "author": "Auth 2", "source": "tbr"})

    class FakeGR:
        def __init__(self, rows):
            self.rows = rows

        async def fetch_read_shelf(self, max_pages=3):
            return []

        async def refresh_want_to_read(self, force=False):
            db.replace_goodreads_want_to_read(self.rows)
            return self.rows

    # Without cookie/user_id configured -> no demotion
    asyncio.run(sync_discovery_signals(db, FakeGR([]), fetch_remote=True))
    tbr_ids = {c["id"] for c in list_book_candidates(db, source="tbr")}
    assert {c1["id"], c2["id"]} <= tbr_ids

    # With cookie/user_id configured and remote WTR contains only 99002 -> 99001 demoted to cf
    db.save_goodreads_config(cookie_header="sid=valid", user_id="42", session_valid=True)
    asyncio.run(sync_discovery_signals(db, FakeGR([
        {"goodreads_book_id": "99002", "title": "Still On WTR", "author": "Auth 2"},
    ]), fetch_remote=True))
    tbr_ids_after = {c["id"] for c in list_book_candidates(db, source="tbr")}
    assert c2["id"] in tbr_ids_after
    assert c1["id"] not in tbr_ids_after

    # User empties entire remote Goodreads WTR shelf -> 99002 also demoted to cf
    asyncio.run(sync_discovery_signals(db, FakeGR([]), fetch_remote=True))
    assert list_book_candidates(db, source="tbr") == []


# ---------------------------------------------------------------------
# 10. Round 6 Regression Tests
# ---------------------------------------------------------------------


def test_taste_synthesis_preserves_mid_flight_confirm_and_shares_lock(tmp_path, monkeypatch):
    """Mid-flight confirm/delete during LLM call must not be overwritten, router shares taste_recompute_lock, and cancelling discovery job clears _custom_runners."""
    from ordpresse.services.book_jobs import BookJobQueueService
    from ordpresse.services.discovery.store import save_taste_summary
    from ordpresse.services.discovery.taste import taste_recompute_lock
    from ordpresse.web.routers import discovery as disc_router

    assert disc_router._taste_recompute_lock is taste_recompute_lock

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="sk-test")
    upsert_signal(db, signal_key="gr:1", title="Fav 1", author="A", signal_type="favorite", weight=2.0, rating=5)
    upsert_signal(db, signal_key="gr:2", title="Like 1", author="B", signal_type="like", weight=1.0, rating=4)
    save_taste_summary(
        db,
        core_summary="Initial",
        hypotheses=[{"id": "h1", "statement": "Elsker første-principper", "polarity": "like", "status": "inferred"}],
        time_decay_enabled=False,
        signals_count_at_gen=2,
    )

    async def mid_flight_llm(system_prompt, user_prompt, **kwargs):
        if "kondenseret bogprofil" in system_prompt:
            return {
                "primary_driver": "ideas_craft", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Nøgtern", "primary_themes": ["håndværk", "historie"],
                "strengths": ["dybde"], "common_criticisms": ["langsom"], "summary_of_appeal": "Fin.",
            }
        # Simulate user confirming h1 while the LLM call is in flight
        apply_hypothesis_action(db, hypothesis_id="h1", action="confirm")
        return {
            "core_summary": "Opdateret profil",
            "hypotheses": [
                {"id": "h1", "statement": "Elsker første-principper", "polarity": "like", "status": "inferred"},
                {"id": "h2", "statement": "Foretrækker klar prosa", "polarity": "like", "status": "inferred"},
            ],
        }

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res = asyncio.run(
        synthesize_taste_summary(db, cfg, force_full=True, pre_profile=False, transport=transport, llm_caller=mid_flight_llm)
    )
    assert res["status"] == "completed"
    hyps = {h["id"]: h for h in get_taste_summary(db)["hypotheses"]}
    assert hyps["h1"]["status"] == "confirmed"

    # Cancelling a queued discovery job must pop its runner closure from _custom_runners
    svc = BookJobQueueService(mirror_prober=None, laundry_service=None, fxl_converter=None)

    async def _check_cancel():
        gate = asyncio.Event()

        async def blocker(job):
            await gate.wait()
            return {"ok": True}

        async def queued_runner(job):
            return {"ok": True}

        svc.enqueue_discovery("disc:1", "Running", blocker)
        await asyncio.sleep(0)
        j2 = svc.enqueue_discovery("disc:2", "Queued", queued_runner)
        assert j2.id in svc._custom_runners
        assert svc.remove_or_cancel_job(j2.id) is True
        assert j2.id not in svc._custom_runners
        gate.set()
        await svc.wait_until_idle(timeout=2.0)

    asyncio.run(_check_cancel())


def test_hardcover_primary_library_sync_and_stale_tbr_demotion(tmp_path, monkeypatch):
    """Hardcover me { user_books } maps status_id 1/2/3/5 + half-star ratings and demotes stale HC TBR."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, hardcover_api_token="hc_test_token_123")

    # Seed a stale Hardcover-only TBR book that should be demoted when omitted from remote library
    stale = upsert_book_candidate(
        db,
        {"hardcover_id": "999", "title": "Old TBR Book", "author": "Old Author", "source": "tbr"},
    )
    assert stale["source"] == "tbr"

    def hc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert request.headers["Authorization"] == "Bearer hc_test_token_123"
        assert "MeUserBooks" in body["query"]
        return httpx.Response(
            200,
            json={
                "data": {
                    "me": [
                        {
                            "id": 7,
                            "username": "walnut",
                            "user_books": [
                                {
                                    "id": 1,
                                    "status_id": 1,
                                    "rating": None,
                                    "review_raw": None,
                                    "updated_at": "2026-12-01T10:00:00Z",
                                    "last_read_date": None,
                                    "book": {
                                        "id": 101,
                                        "title": "Want Book",
                                        "pages": 320,
                                        "release_year": 2024,
                                        "cached_contributors": [{"author": {"name": "Author A"}}],
                                        "cached_tags": {"Mood": ["reflective"], "Genre": ["history"]},
                                        "image": {"url": "https://assets.hardcover.app/101.jpg"},
                                        "default_physical_edition": {"isbn_13": "9781234567897"},
                                    },
                                },
                                {
                                    "id": 2,
                                    "status_id": 2,
                                    "rating": None,
                                    "review_raw": None,
                                    "updated_at": "2026-12-10T10:00:00Z",
                                    "last_read_date": None,
                                    "book": {
                                        "id": 102,
                                        "title": "Reading Now",
                                        "pages": 250,
                                        "release_year": 2022,
                                        "cached_contributors": [{"name": "Author B"}],
                                        "cached_tags": [],
                                        "image": None,
                                        "default_physical_edition": None,
                                    },
                                },
                                {
                                    "id": 3,
                                    "status_id": 3,
                                    "rating": 4.5,
                                    "review_raw": "Brilliant craft!",
                                    "updated_at": "2026-11-10T10:00:00Z",
                                    "last_read_date": "2026-11-09",
                                    "book": {
                                        "id": 103,
                                        "title": "Loved Book",
                                        "pages": 410,
                                        "release_year": 2019,
                                        "cached_contributors": [{"author": {"name": "Author C"}}],
                                        "cached_tags": {"Mood": ["tense"]},
                                        "image": None,
                                        "default_physical_edition": None,
                                    },
                                },
                                {
                                    "id": 4,
                                    "status_id": 3,
                                    "rating": 2.0,
                                    "review_raw": "Too melodramatic",
                                    "updated_at": "2026-10-01T10:00:00Z",
                                    "last_read_date": "2026-10-01",
                                    "book": {
                                        "id": 104,
                                        "title": "Disliked Book",
                                        "pages": 300,
                                        "release_year": 2020,
                                        "cached_contributors": [{"author": {"name": "Author D"}}],
                                        "cached_tags": [],
                                        "image": None,
                                        "default_physical_edition": None,
                                    },
                                },
                                {
                                    "id": 5,
                                    "status_id": 5,
                                    "rating": None,
                                    "review_raw": "Dropped early",
                                    "updated_at": "2026-09-01T10:00:00Z",
                                    "last_read_date": None,
                                    "book": {
                                        "id": 105,
                                        "title": "Stopped Book",
                                        "pages": 500,
                                        "release_year": 2021,
                                        "cached_contributors": [{"author": {"name": "Author E"}}],
                                        "cached_tags": [],
                                        "image": None,
                                        "default_physical_edition": None,
                                    },
                                },
                                {
                                    "id": 6,
                                    "status_id": 3,
                                    "rating": None,
                                    "review_raw": None,
                                    "updated_at": "2026-08-01T10:00:00Z",
                                    "last_read_date": "2026-08-01",
                                    "book": {
                                        "id": 106,
                                        "title": "Unrated Read",
                                        "pages": 210,
                                        "release_year": 2018,
                                        "cached_contributors": [{"author": {"name": "Author F"}}],
                                        "cached_tags": [],
                                        "image": None,
                                        "default_physical_edition": None,
                                    },
                                },
                            ],
                        }
                    ]
                }
            },
        )

    transport = httpx.MockTransport(hc_handler)
    res = asyncio.run(sync_discovery_signals(db, None, fetch_remote=True, hardcover_transport=transport))
    assert res["status"] == "ok"
    assert res["hardcover_username"] == "walnut"
    assert res["rated_synced"] == 2
    assert res["dnf_synced"] == 1
    assert res["tbr_synced"] == 1
    assert res["read_excluded_synced"] == 2
    assert res["counts"]["favorite"] == 1
    assert res["counts"]["dislike"] == 1
    assert res["counts"]["dnf"] == 1

    sigs = {s["signal_key"]: s for s in list_signals(db, limit=50)}
    assert sigs["hc:103"]["signal_type"] == "favorite"
    assert sigs["hc:104"]["signal_type"] == "dislike"
    assert sigs["hc:105"]["signal_type"] == "dnf"
    assert sigs["hc:102"]["signal_type"] == "reading"
    assert sigs["hc:106"]["signal_type"] == "read"

    cands = {c["hardcover_id"]: c for c in list_book_candidates(db, limit=50)}
    assert cands["101"]["source"] == "tbr"
    assert cands["999"]["source"] == "cf"  # demoted


def test_hardcover_wtr_mutation_primary_with_goodreads_failing(tmp_path, monkeypatch):
    """Hardcover WTR mutation succeeds even when Goodreads returns HTTP 202 anti-bot."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, hardcover_api_token="hc_tok_xyz")
    db.save_goodreads_config(enabled=True, cookie_header="session_id=abc", user_id="42", session_valid=True)

    cand = upsert_book_candidate(
        db,
        {"title": "Project Hail Mary", "author": "Andy Weir", "hardcover_id": "555", "source": "cf"},
    )

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None, timeout=None):
            assert "AddHardcoverWtr" in json["query"]
            assert json["variables"]["bookId"] == 555
            return httpx.Response(200, json={"data": {"insert_user_book": {"id": 88, "error": None}}})

    import ordpresse.web.routers.discovery as disc_router

    from ordpresse.services.goodreads_sync import GoodreadsSyncService

    monkeypatch.setattr(disc_router.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(
        GoodreadsSyncService,
        "add_to_want_to_read",
        AsyncMock(side_effect=RuntimeError("Goodreads HTTP 202")),
    )

    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))
    resp = client.post(f"/api/discovery/candidates/{cand['id']}/want-to-read")
    assert resp.status_code == 200
    data = resp.json()
    assert data["remote_synced"] is True
    assert data["hardcover_synced"] is True
    assert data["goodreads_synced"] is False
    assert "Hardcover" in data["detail"]

    refreshed = list_book_candidates(db, source="tbr")
    assert any(c["id"] == cand["id"] for c in refreshed)


def test_goodreads_http_202_preserves_wtr_cache_and_warns(tmp_path, monkeypatch):
    """Goodreads HTTP 202 WAF challenge must preserve local WTR cache and report goodreads_warning."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    db.save_goodreads_config(enabled=True, cookie_header="session_id=abc", user_id="182948353", session_valid=True)
    db.replace_goodreads_want_to_read([
        {
            "goodreads_book_id": "12345",
            "title": "Preserved Book",
            "author": "Safe Author",
            "isbn13": "9780000000001",
            "num_pages": 250,
            "pub_year": "2020",
        }
    ])

    assert is_bot_challenge_response(202, "") is True
    assert is_bot_challenge_response(200, "In order to continue, we need to verify that you're not a robot.") is True
    assert is_bot_challenge_response(200, "<html><title>My Books</title></html>") is False

    gr_transport = httpx.MockTransport(
        lambda req: httpx.Response(202, text="<html>JavaScript is disabled. verify that you're not a robot.</html>")
    )
    gr_svc = GoodreadsSyncService(db, transport=gr_transport)
    res = asyncio.run(sync_discovery_signals(db, gr_svc, fetch_remote=True))
    assert "anti-bot" in res["goodreads_warning"].lower()
    assert res["tbr_synced"] == 1
    assert len(db.list_goodreads_want_to_read()) == 1


def test_import_goodreads_csv_function_and_endpoint(tmp_path, monkeypatch):
    """Goodreads CSV import handles Excel-escaped ISBN13, ratings, 3-star nuance, read exclusions, and WTR."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    csv_data = (
        "\ufeffBook Id,Title,Author,ISBN,ISBN13,My Rating,Number of Pages,Year Published,Original Publication Year,Date Read,Date Added,Exclusive Shelf,My Review\n"
        '1001,Udvandrerne,Vilhelm Moberg,"=""8700000001""","=""9788700000001""",5,480,1950,1949,2026/01/15,2025/12/01,read,Storslået\n'
        '1002,Mellem Bog,Anna Eksempel,,,3,310,2020,2020,2026/02/10,2026/01/20,read,God start men tynd slutning\n'
        '1003,Ingen Rating,Læst Forfatter,,,0,220,2018,2018,2025/05/01,2025/04/01,read,\n'
        '1004,Ønsket Bog,Fremtid Forfatter,"=""0123456789""","=""9780123456789""",0,360,2025,2025,,2026/03/01,to-read,\n'
        '1005,Dårlig Bog,Svag Forfatter,,,2,290,2021,2021,2026/04/01,2026/03/15,read,Alt for meget melodrama\n'
    )

    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))

    bad_resp = client.post(
        "/api/discovery/import-goodreads-csv",
        files={"file": ("wrong.csv", b"foo,bar\n1,2\n", "text/csv")},
    )
    assert bad_resp.status_code == 400

    resp = client.post(
        "/api/discovery/import-goodreads-csv",
        files={"file": ("goodreads_library_export.csv", csv_data.encode("utf-8"), "text/csv")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["rows_parsed"] == 5
    assert data["rated_synced"] == 3  # 5★, 3★ w/ review, 2★
    assert data["read_excluded"] == 1
    assert data["tbr_synced"] == 1
    assert data["counts"]["favorite"] == 1
    assert data["counts"]["neutral"] == 1
    assert data["counts"]["dislike"] == 1

    wtr = db.list_goodreads_want_to_read()
    assert len(wtr) == 1
    assert wtr[0]["goodreads_book_id"] == "1004"
    assert wtr[0]["isbn13"] == "9780123456789"
    assert wtr[0]["num_pages"] == 360

    cands = {c["goodreads_id"]: c for c in list_book_candidates(db, limit=20)}
    assert cands["1001"]["isbn13"] == "9788700000001"
    assert cands["1004"]["source"] == "tbr"

    # Re-importing same CSV should be idempotent
    second = import_goodreads_csv(db, csv_data)
    assert second["new_signals"] == 0
    assert second["counts"]["favorite"] == 1


def test_cross_source_dedup_goodreads_csv_and_hardcover(tmp_path, monkeypatch):
    """Same book across Goodreads CSV and Hardcover creates only 1 signal; moving to read cleans WTR cache."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, hardcover_api_token="hc_dedup_tok")

    csv_v1 = (
        "Book Id,Title,Author,ISBN,ISBN13,My Rating,Number of Pages,Year Published,Original Publication Year,Date Read,Date Added,Exclusive Shelf,My Review\n"
        '1001,Udvandrerne,Vilhelm Moberg,,,5,480,1950,1949,2026/01/15,2025/12/01,read,Fantastisk\n'
        '1004,Ønsket Bog,Fremtid Forfatter,,,0,360,2025,2025,,2026/03/01,to-read,\n'
    )
    import_goodreads_csv(db, csv_v1)
    assert len(db.list_goodreads_want_to_read()) == 1

    # Sync same book ("Udvandrerne" / "Vilhelm Moberg") from Hardcover with its own hc_id=777
    hc_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "data": {
                    "me": [
                        {
                            "id": 1,
                            "username": "walnut",
                            "user_books": [
                                {
                                    "id": 10,
                                    "status_id": 3,
                                    "rating": 5.0,
                                    "review_raw": "Stadig fantastisk",
                                    "updated_at": "2026-12-20T10:00:00Z",
                                    "last_read_date": "2026-01-15",
                                    "book": {
                                        "id": 777,
                                        "title": "Udvandrerne",
                                        "pages": 480,
                                        "release_year": 1949,
                                        "cached_contributors": [{"author": {"name": "Vilhelm Moberg"}}],
                                        "cached_tags": [],
                                        "image": None,
                                        "default_physical_edition": None,
                                    },
                                }
                            ],
                        }
                    ]
                }
            },
        )
    )
    res = asyncio.run(sync_discovery_signals(db, None, fetch_remote=True, hardcover_transport=hc_transport))
    assert res["counts"]["favorite"] == 1
    assert len([s for s in list_signals(db, limit=50) if s["signal_type"] == "favorite"]) == 1

    # Re-import CSV where 1004 moved from to-read -> read
    csv_v2 = (
        "Book Id,Title,Author,ISBN,ISBN13,My Rating,Number of Pages,Year Published,Original Publication Year,Date Read,Date Added,Exclusive Shelf,My Review\n"
        '1004,Ønsket Bog,Fremtid Forfatter,,,4,360,2025,2025,2026/05/01,2026/03/01,read,God\n'
    )
    import_goodreads_csv(db, csv_v2)
    assert db.list_goodreads_want_to_read() == []


def test_llm_429_fast_fail_no_retry(tmp_path, monkeypatch):
    """HTTP 429 must immediately raise LLMRateLimitError without retrying."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, text='{"error":{"code":429,"message":"Quota exceeded"}}')

    cfg = {
        "llm_api_base_url": "https://api.example.com/v1",
        "llm_api_key": "test-key",
        "llm_model": "gemini-flash-latest",
    }
    with pytest.raises(LLMRateLimitError):
        asyncio.run(
            call_json_llm(
                cfg,
                system_prompt="Return JSON",
                user_prompt="Hello",
                retries=3,
                transport=httpx.MockTransport(handler),
            )
        )
    assert calls["n"] == 1


def test_batch_book_profiling_uses_single_llm_call(tmp_path, monkeypatch):
    """_profile_batch_in_one_call profiles 3 books in 1 LLM call and saves all 3 profiles."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    c1 = upsert_book_candidate(db, {"title": "Book One", "author": "Author 1", "source": "cf"})
    c2 = upsert_book_candidate(db, {"title": "Book Two", "author": "Author 2", "source": "cf"})
    c3 = upsert_book_candidate(db, {"title": "Book Three", "author": "Author 3", "source": "cf"})
    calls = {"n": 0}

    async def fake_batch_llm(system_prompt, user_prompt, **kwargs):
        calls["n"] += 1
        return {
            "profiles": [
                {
                    "index": i,
                    "primary_driver": "ideas_craft",
                    "realism_level": "grounded_historical",
                    "pacing": "steady",
                    "prose_style": f"Stil {i}",
                    "primary_themes": ["historie", "håndværk"],
                    "strengths": ["stærk"],
                    "common_criticisms": ["langsom"],
                    "summary_of_appeal": f"God bog {i}",
                }
                for i in (1, 2, 3)
            ]
        }

    batch_items = [(c1, {}, {}), (c2, {}, {}), (c3, {}, {})]
    out = asyncio.run(
        _profile_batch_in_one_call(db, batch_items, {"llm_api_key": "k"}, llm_caller=fake_batch_llm)
    )
    assert calls["n"] == 1
    assert len(out) == 3
    assert all(item["profile"] and item["profile"]["primary_driver"] == "ideas_craft" for item in out)


def test_sync_signals_queues_taste_and_patch_uses_single_llm_call(tmp_path, monkeypatch):
    """sync-signals returns immediately with taste_queued=True; PATCH taste-summary uses 1 LLM call."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    book_job_queue._jobs.clear()
    save_discovery_config(db, llm_api_key="test-key", llm_model="gemini-3.5-flash-lite")

    for idx in range(3):
        cand = upsert_book_candidate(db, {"title": f"Fav {idx}", "author": f"Auth {idx}", "source": "signal"})
        upsert_signal(
            db,
            signal_key=f"hc:{900 + idx}",
            title=f"Fav {idx}",
            author=f"Auth {idx}",
            signal_type="favorite",
            weight=2.0,
            rating=5,
            source="hardcover_read",
            candidate_id=cand["id"],
        )

    import ordpresse.services.discovery.taste as taste_mod

    llm_calls = {"n": 0}

    async def fake_synth_llm(cfg, **kwargs):
        llm_calls["n"] += 1
        return {
            "core_summary": "Kan lide grundige historiske romaner med håndværksfokus.",
            "hypotheses": [{"statement": "Foretrækker faglig dybde", "polarity": "like"}],
        }

    monkeypatch.setattr(taste_mod, "call_json_llm", fake_synth_llm)

    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))

    # 1. sync-signals returns immediately with taste_queued=True
    sync_resp = client.post("/api/discovery/sync-signals?fetch_remote=false")
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["taste_queued"] is True
    assert sync_data["job"] is not None

    # Wait for queued taste job to finish
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if client.get("/api/discovery/jobs").json()["active_count"] == 0:
            break
        time.sleep(0.05)

    # 2. Explicit full recompute via PATCH uses ONLY 1 LLM call (no pre-profiling loop!)
    llm_calls["n"] = 0
    patch_resp = client.patch("/api/discovery/taste-summary", json={"recompute": True})
    assert patch_resp.status_code == 200
    assert llm_calls["n"] == 1
    assert patch_resp.json()["recompute_result"]["status"] == "completed"


def test_rate_limit_propagates_cleanly_in_rerank_and_hunts(tmp_path, monkeypatch):
    """LLMRateLimitError must fail fast (no retry, no next batch) in rerank_batches_blind, pipeline, and hunts."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = {"llm_api_key": "k", "llm_api_base_url": "https://api.example.com/v1", "llm_model": "m"}
    c1 = upsert_book_candidate(db, {"title": "A", "author": "Auth A", "source": "tbr"})
    c2 = upsert_book_candidate(db, {"title": "B", "author": "Auth B", "source": "tbr"})

    calls = {"n": 0}

    async def always_429(**kwargs):
        calls["n"] += 1
        raise LLMRateLimitError("HTTP 429 quota exceeded")

    # 1. rerank_batches_blind must re-raise on very first call (not retry or continue to batch 2)
    with pytest.raises(LLMRateLimitError):
        asyncio.run(rerank_batches_blind({"core_summary": "x", "hypotheses": []}, [[c1], [c2]], cfg, llm_caller=always_429))
    assert calls["n"] == 1

    # 2. run_discovery_pipeline returns status='rate_limited' immediately (production batch HTTP path)
    calls["n"] = 0

    def http_429_handler(request: httpx.Request) -> httpx.Response:
        if "chat/completions" in str(request.url):
            calls["n"] += 1
            return httpx.Response(429, text='{"error":{"code":429,"message":"Quota exceeded"}}')
        return httpx.Response(404)

    transport_429 = httpx.MockTransport(http_429_handler)
    pipe_res = asyncio.run(run_discovery_pipeline(db, feed_type="tbr", cfg=cfg, transport=transport_429))
    assert pipe_res["status"] == "rate_limited"
    assert calls["n"] == 1

    # 3. run_book_hunt returns status='rate_limited' cleanly (production batch HTTP path)
    hunt = create_hunt(db, name="Test Jagt", description="Historisk håndværk")
    calls["n"] = 0
    hunt_res = asyncio.run(run_book_hunt(db, hunt["id"], cfg=cfg, transport=transport_429))
    assert hunt_res["status"] == "rate_limited"
    assert calls["n"] == 1


def test_single_book_profile_candidates_preserves_gathered_context(tmp_path, monkeypatch):
    """Single-book path with llm_caller=None must keep freshly gathered blurb/raw_context."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    cand = upsert_book_candidate(db, {"title": "Solo Book", "author": "Solo Author", "source": "tbr"})

    async def fake_gather(c, cfg, **kwargs):
        return ({"description": "A rich craft novel about shipbuilding."}, {"pages": 420})

    def fake_llm_http(request: httpx.Request) -> httpx.Response:
        if "chat/completions" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps({
                                    "profiles": [{
                                        "index": 1,
                                        "primary_driver": "ideas_craft",
                                        "realism_level": "grounded_historical",
                                        "pacing": "steady",
                                        "prose_style": "Nøgtern",
                                        "primary_themes": ["skibsbygning", "historie"],
                                        "strengths": ["detaljeret"],
                                        "common_criticisms": ["langsom"],
                                        "summary_of_appeal": "Fin bog.",
                                    }]
                                })
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404)

    import ordpresse.services.discovery.enrichment as enrich_mod

    monkeypatch.setattr(enrich_mod, "gather_book_raw_context", fake_gather)
    cfg = {"llm_api_key": "k", "llm_api_base_url": "https://api.example.com/v1", "llm_model": "m"}
    out = asyncio.run(
        profile_candidates_concurrently(db, [cand], cfg, transport=httpx.MockTransport(fake_llm_http))
    )
    assert len(out) == 1
    assert out[0]["raw_context"]["description"] == "A rich craft novel about shipbuilding."
    assert out[0]["pages"] == 420
    assert out[0]["profile"]["primary_driver"] == "ideas_craft"


def test_hardcover_author_prefers_author_and_status_transitions_and_tbr_demotion(tmp_path, monkeypatch):
    """_extract_hardcover_author skips Translator; reading->read/favorite transitions & TBR demotion work."""
    assert (
        _extract_hardcover_author([
            {"author": {"name": "Mirjana Cvekić"}, "contribution": "Translator"},
            {"author": {"name": "Noah Gordon"}, "contribution": "Author"},
        ])
        == "Noah Gordon"
    )

    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, hardcover_api_token="hc_tok_trans")

    # Seed a TBR book that also carries a legacy CSV goodreads_id
    upsert_book_candidate(
        db,
        {"goodreads_id": "8888", "hardcover_id": "201", "title": "Removed From HC", "author": "Auth X", "source": "tbr"},
    )
    # Seed reading -> read and reading -> favorite transitions
    for hid, title in (("202", "Reading To Read"), ("203", "Reading To Fav")):
        c = upsert_book_candidate(db, {"hardcover_id": hid, "title": title, "author": "Auth", "source": "signal"})
        upsert_signal(
            db,
            signal_key=f"hc:{hid}",
            title=title,
            author="Auth",
            signal_type="reading",
            weight=0.0,
            source="hardcover_reading",
            candidate_id=c["id"],
        )

    hc_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "data": {
                    "me": [{
                        "id": 1,
                        "username": "walnut",
                        "user_books": [
                            {
                                "id": 2, "status_id": 3, "rating": None, "review_raw": None,
                                "updated_at": "2026-12-29T09:00:00Z", "last_read_date": "2026-12-29",
                                "book": {"id": 202, "title": "Reading To Read", "cached_contributors": [{"author": {"name": "Auth"}, "contribution": "Author"}], "cached_tags": []},
                            },
                            {
                                "id": 3, "status_id": 3, "rating": 5.0, "review_raw": "Super",
                                "updated_at": "2026-12-29T09:00:00Z", "last_read_date": "2026-12-29",
                                "book": {"id": 203, "title": "Reading To Fav", "cached_contributors": [{"author": {"name": "Auth"}, "contribution": "Author"}], "cached_tags": []},
                            },
                        ],
                    }]
                }
            },
        )
    )
    res = asyncio.run(sync_discovery_signals(db, None, fetch_remote=True, hardcover_transport=hc_transport))
    assert res["new_signals"] == 1  # reading -> favorite counted as new taste signal
    sigs = {s["signal_key"]: s for s in list_signals(db, limit=20)}
    assert sigs["hc:202"]["signal_type"] == "read"
    assert sigs["hc:203"]["signal_type"] == "favorite"
    cands = {c["hardcover_id"]: c for c in list_book_candidates(db, limit=20)}
    assert cands["201"]["source"] == "cf"  # demoted even with legacy goodreads_id when GR WTR wasn't refreshed


def test_calibration_generate_returns_429_on_rate_limit(tmp_path, monkeypatch):
    """POST /api/discovery/calibration/generate must return HTTP 429 (not 502) on LLMRateLimitError."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, llm_api_key="k", llm_model="gemini-3.5-flash-lite")

    import ordpresse.web.routers.discovery as disc_router

    monkeypatch.setattr(
        disc_router,
        "generate_calibration_questions",
        AsyncMock(side_effect=LLMRateLimitError("Quota exceeded")),
    )
    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))
    resp = client.post("/api/discovery/calibration/generate")
    assert resp.status_code == 429
    assert "429" in resp.json()["detail"]


def test_auto_fetch_config_defaults_and_patch_roundtrip(tmp_path, monkeypatch):
    """Auto-fetch defaults to OFF with score 85 / max 2 / epub / all 3 feeds and persists via PATCH."""
    db = _make_isolated_db(tmp_path, monkeypatch)
    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))

    r_get = client.get("/api/discovery/config")
    assert r_get.status_code == 200
    cfg = r_get.json()
    assert cfg["auto_fetch_enabled"] is False
    assert cfg["auto_fetch_min_score"] == 85.0
    assert cfg["auto_fetch_max_per_run"] == 2
    assert cfg["auto_fetch_feeds"] == ["for_you", "tbr", "hunt"]
    assert cfg["auto_fetch_format"] == "epub"

    r_patch = client.patch(
        "/api/discovery/config",
        json={
            "auto_fetch_enabled": True,
            "auto_fetch_min_score": 88,
            "auto_fetch_max_per_run": 3,
            "auto_fetch_feeds": ["for_you", "hunt"],
            "auto_fetch_format": "epub_or_pdf",
        },
    )
    assert r_patch.status_code == 200
    updated = r_patch.json()
    assert updated["auto_fetch_enabled"] is True
    assert updated["auto_fetch_min_score"] == 88.0
    assert updated["auto_fetch_max_per_run"] == 3
    assert updated["auto_fetch_feeds"] == ["for_you", "hunt"]
    assert updated["auto_fetch_format"] == "epub_or_pdf"


def test_pick_best_search_match_strict_guards():
    """Verify strict title/author/language/format/summary-noise guards in pick_best_search_match."""
    from ordpresse.services.discovery.autofetch import pick_best_search_match

    cand = {"title": "Project Hail Mary", "author": "Andy Weir", "language": "en"}
    results = [
        {
            "md5": "11111111111111111111111111111111",
            "title": "Summary of Project Hail Mary by Andy Weir",
            "author": "QuickReads",
            "format": "epub",
            "language": "en",
            "source": "libgen",
        },
        {
            "md5": "22222222222222222222222222222222",
            "title": "Project Hail Mary",
            "author": "Andy Weir",
            "format": "pdf",
            "language": "en",
            "source": "libgen",
        },
        {
            "md5": "33333333333333333333333333333333",
            "title": "Project Hail Mary",
            "author": "Andy Weir",
            "format": "epub",
            "language": "de",
            "source": "libgen",
        },
        {
            "md5": "44444444444444444444444444444444",
            "title": "Project Hail Mary",
            "author": "Different Person",
            "format": "epub",
            "language": "en",
            "source": "libgen",
        },
        {
            "md5": "55555555555555555555555555555555",
            "title": "Project Hail Mary",
            "author": "Andy Weir",
            "format": "epub",
            "language": "en",
            "source": "annas",
        },
    ]

    match = pick_best_search_match(cand, results, allowed_formats=["epub"])
    assert match is not None
    assert match["md5"] == "55555555555555555555555555555555"
    assert match["format"] == "epub"

    # Rejects PDF when epub-only
    assert pick_best_search_match(cand, [results[1]], allowed_formats=["epub"]) is None
    # Accepts PDF when epub_or_pdf
    pdf_match = pick_best_search_match(cand, [results[1]], allowed_formats=["epub", "pdf"])
    assert pdf_match is not None and pdf_match["format"] == "pdf"
    # Rejects noise / wrong language / wrong author
    assert pick_best_search_match(cand, [results[0], results[2], results[3]], allowed_formats=["epub", "pdf"]) is None


def test_run_auto_fetch_respects_gates_dedup_cooldown_and_history_endpoints(tmp_path, monkeypatch):
    """Auto-fetch respects enabled/feeds/min_score/max_per_run, skips archive & metadata-only, caches not_found cooldown, and works for hunts."""
    from ordpresse.services.discovery.autofetch import run_auto_fetch_for_feed
    from ordpresse.services.discovery.store import (
        create_hunt,
        get_hunt_feed,
        get_recommendation_feed,
        replace_or_upsert_recommendations,
        upsert_hunt_match,
    )

    db = _make_isolated_db(tmp_path, monkeypatch)

    c_top = upsert_book_candidate(db, {"title": "Top Match", "author": "Jane Doe", "language": "en", "source": "cf"})
    c_miss = upsert_book_candidate(db, {"title": "Rare Obscure Book", "author": "Unknown Pen", "language": "en", "source": "cf"})
    c_second = upsert_book_candidate(db, {"title": "Second Match", "author": "John Roe", "language": "en", "source": "cf"})
    c_low = upsert_book_candidate(db, {"title": "Low Score Book", "author": "Bob Smith", "language": "en", "source": "cf"})
    c_meta = upsert_book_candidate(db, {"title": "Meta Only Book", "author": "Alice Kay", "language": "en", "source": "cf"})
    c_arch = upsert_book_candidate(db, {"title": "Already Owned", "author": "Own Author", "language": "en", "source": "cf"})
    db.save_downloaded_book(
        md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        title="Already Owned",
        author="Own Author",
        filename="Already Owned - Own Author.epub",
        size_bytes=1234,
        format="epub",
    )

    replace_or_upsert_recommendations(
        db,
        "for_you",
        [
            {"candidate_id": c_top["id"], "rerank_score": 94, "match_reason": "Perfekt match"},
            {"candidate_id": c_miss["id"], "rerank_score": 92, "match_reason": "Ikke på spejl"},
            {"candidate_id": c_second["id"], "rerank_score": 90, "match_reason": "Også stærkt match"},
            {"candidate_id": c_arch["id"], "rerank_score": 95, "match_reason": "Allerede i arkiv"},
            {"candidate_id": c_meta["id"], "rerank_score": 99, "match_reason": "Metadata-forslag uden LLM"},
            {"candidate_id": c_low["id"], "rerank_score": 80, "match_reason": "Under grænsen"},
        ],
    )

    searched: list[str] = []
    enqueued: list[dict[str, str]] = []

    async def fake_search(query, category="all_books", languages=None, formats=None):
        searched.append(query)
        if "Rare Obscure Book" in query:
            return {"results": []}
        md5 = "11111111111111111111111111111111" if "Top Match" in query else "22222222222222222222222222222222"
        return {
            "results": [
                {
                    "md5": md5,
                    "title": query.replace(" Jane Doe", "").replace(" John Roe", ""),
                    "author": "Jane Doe" if "Jane Doe" in query else "John Roe",
                    "format": "epub",
                    "language": "en",
                    "source": "libgen",
                }
            ]
        }

    def fake_enqueue(md5, title="", author="", target_format="epub"):
        enqueued.append({"md5": md5, "title": title, "author": author, "format": target_format})
        return {"id": f"job-{len(enqueued)}"}

    # Disabled by default -> no searches or downloads
    res_off = asyncio.run(
        run_auto_fetch_for_feed(db, feed_type="for_you", search_fn=fake_search, enqueue_fn=fake_enqueue)
    )
    assert res_off["enabled"] is False
    assert res_off["checked"] == 0
    assert searched == []

    # Enable with max_per_run=2, min_score=85, feeds=["for_you", "hunt"]
    save_discovery_config(
        db,
        auto_fetch_enabled=True,
        auto_fetch_min_score=85.0,
        auto_fetch_max_per_run=2,
        auto_fetch_feeds=["for_you", "hunt"],
        auto_fetch_format="epub",
    )

    # Excluded feed ("tbr") does nothing
    res_tbr = asyncio.run(
        run_auto_fetch_for_feed(db, feed_type="tbr", search_fn=fake_search, enqueue_fn=fake_enqueue)
    )
    assert res_tbr["checked"] == 0

    res_on = asyncio.run(
        run_auto_fetch_for_feed(db, feed_type="for_you", search_fn=fake_search, enqueue_fn=fake_enqueue)
    )
    assert res_on["checked"] == 3  # c_top (queued), c_miss (not_found), c_second (queued)
    assert res_on["queued"] == 2
    assert res_on["not_found"] == 1
    assert [e["title"] for e in enqueued] == ["Top Match", "Second Match"]

    # Rare Obscure Book MUST stay visible in feed with auto_fetch_status == 'not_found'
    feed_after = {it["title"]: it for it in get_recommendation_feed(db, "for_you")}
    assert "Rare Obscure Book" in feed_after
    assert feed_after["Rare Obscure Book"]["auto_fetch_status"] == "not_found"
    assert feed_after["Top Match"]["auto_fetch_status"] == "queued"

    # Second run respects queued dedup & 14-day not_found cooldown
    searched.clear()
    res_again = asyncio.run(
        run_auto_fetch_for_feed(db, feed_type="for_you", search_fn=fake_search, enqueue_fn=fake_enqueue)
    )
    assert res_again["checked"] == 0
    assert searched == []

    # History endpoints: GET lists attempts, DELETE clears only not_found/error while keeping actively queued jobs
    import ordpresse.web.routers.discovery as disc_router

    from ordpresse.services.book_jobs import BookJobQueueService

    monkeypatch.setattr(
        BookJobQueueService,
        "list_jobs",
        lambda self, limit=50: [
            {"id": "job-1", "job_type": "download", "status": "running", "md5": "11111111111111111111111111111111"},
            {"id": "job-2", "job_type": "download", "status": "queued", "md5": "22222222222222222222222222222222"},
        ],
    )
    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))
    r_hist = client.get("/api/discovery/auto-fetch/history")
    assert r_hist.status_code == 200
    assert len(r_hist.json()["items"]) == 3
    r_del = client.delete("/api/discovery/auto-fetch/history")
    assert r_del.status_code == 200
    assert r_del.json()["cleared"] == 1
    assert len(client.get("/api/discovery/auto-fetch/history").json()["items"]) == 2

    # Hunt feed auto-fetch works too
    hunt = create_hunt(db, name="Test Hunt", description="Science craft", languages=["en"])
    c_hunt = upsert_book_candidate(db, {"title": "Hunt Winner", "author": "Jane Doe", "language": "en", "source": "hunt"})
    upsert_hunt_match(
        db,
        hunt_id=hunt["id"],
        candidate_id=c_hunt["id"],
        concept_score=90,
        taste_score=90,
        reasoning="Great",
        evidence_summary="Matches",
        taste_match_reason="Love it",
    )
    res_hunt = asyncio.run(
        run_auto_fetch_for_feed(db, feed_type="hunt", hunt_id=hunt["id"], search_fn=fake_search, enqueue_fn=fake_enqueue)
    )
    assert res_hunt["queued"] == 1
    hunt_items = get_hunt_feed(db, hunt["id"])
    assert hunt_items[0]["auto_fetch_status"] == "queued"


def test_archive_duplicate_guards_across_editions_formats_active_jobs_and_no_false_positives(tmp_path, monkeypatch):
    """Archive check skips edition/format/subtitle/Last-First variants, post-search MD5 matches, and active jobs without blocking sequels."""
    from ordpresse.services.discovery.autofetch import run_auto_fetch_for_feed
    from ordpresse.services.discovery.store import get_recommendation_feed, replace_or_upsert_recommendations

    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(
        db,
        auto_fetch_enabled=True,
        auto_fetch_min_score=85.0,
        auto_fetch_max_per_run=5,
        auto_fetch_feeds=["for_you"],
        auto_fetch_format="epub",
    )

    # Archive already has PDF edition with subtitle + "Last, First" author
    db.save_downloaded_book(
        md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        title="Project Hail Mary: A Novel (1st Edition)",
        author="Weir, Andy",
        filename="Project Hail Mary - Andy Weir.pdf",
        size_bytes=2000,
        format="pdf",
    )
    # Archive already has book 1 ("Dune") and "Mistborn 1"
    db.save_downloaded_book(
        md5="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        title="Dune",
        author="Frank Herbert",
        filename="Dune - Frank Herbert.epub",
        size_bytes=2000,
        format="epub",
    )
    db.save_downloaded_book(
        md5="cccccccccccccccccccccccccccccccc",
        title="Mistborn 1",
        author="Brandon Sanderson",
        filename="Mistborn 1 - Brandon Sanderson.epub",
        size_bytes=2000,
        format="epub",
    )
    # MD5-only collision book (different title in archive)
    db.save_downloaded_book(
        md5="dddddddddddddddddddddddddddddddd",
        title="Completely Different Archive Title",
        author="Someone Else",
        filename="other.epub",
        size_bytes=2000,
        format="epub",
    )

    c_hail = upsert_book_candidate(db, {"title": "Project Hail Mary", "author": "Andy Weir", "language": "en", "source": "cf"})
    c_dune2 = upsert_book_candidate(db, {"title": "Dune Messiah", "author": "Frank Herbert", "language": "en", "source": "cf"})
    c_mist2 = upsert_book_candidate(db, {"title": "Mistborn 2", "author": "Brandon Sanderson", "language": "en", "source": "cf"})
    c_md5dup = upsert_book_candidate(db, {"title": "Unique Candidate", "author": "New Author", "language": "en", "source": "cf"})
    c_active = upsert_book_candidate(db, {"title": "In Flight Book", "author": "Flight Author", "language": "en", "source": "cf"})

    replace_or_upsert_recommendations(
        db,
        "for_you",
        [
            {"candidate_id": c_hail["id"], "rerank_score": 96, "match_reason": "Match"},
            {"candidate_id": c_dune2["id"], "rerank_score": 95, "match_reason": "Match"},
            {"candidate_id": c_mist2["id"], "rerank_score": 94, "match_reason": "Match"},
            {"candidate_id": c_md5dup["id"], "rerank_score": 93, "match_reason": "Match"},
            {"candidate_id": c_active["id"], "rerank_score": 92, "match_reason": "Match"},
        ],
    )

    # get_recommendation_feed MUST mark edition/subtitle/PDF variant as in_archive=True, sequels as False
    feed_map = {it["title"]: it for it in get_recommendation_feed(db, "for_you")}
    assert feed_map["Project Hail Mary"]["in_archive"] is True
    assert feed_map["Dune Messiah"]["in_archive"] is False
    assert feed_map["Mistborn 2"]["in_archive"] is False

    searched: list[str] = []
    enqueued: list[str] = []

    async def fake_search(query, category="all_books", languages=None, formats=None):
        searched.append(query)
        if "Dune Messiah" in query:
            return {"results": [{"md5": "22222222222222222222222222222222", "title": "Dune Messiah", "author": "Frank Herbert", "format": "epub", "language": "en", "source": "libgen"}]}
        if "Mistborn 2" in query:
            return {"results": [{"md5": "33333333333333333333333333333333", "title": "Mistborn 2", "author": "Brandon Sanderson", "format": "epub", "language": "en", "source": "libgen"}]}
        if "Unique Candidate" in query:
            # Post-search MD5 collides with archived book!
            return {"results": [{"md5": "dddddddddddddddddddddddddddddddd", "title": "Unique Candidate", "author": "New Author", "format": "epub", "language": "en", "source": "libgen"}]}
        return {"results": []}

    def fake_enqueue(md5, title="", author="", target_format="epub"):
        enqueued.append(title)
        return {"id": f"job-{len(enqueued)}"}

    active_jobs = [
        {
            "job_type": "download",
            "status": "running",
            "md5": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
            "title": "In Flight Book",
            "author": "Flight Author",
            "target_format": "epub",
        }
    ]

    res = asyncio.run(
        run_auto_fetch_for_feed(
            db,
            feed_type="for_you",
            search_fn=fake_search,
            enqueue_fn=fake_enqueue,
            active_jobs=active_jobs,
        )
    )
    # Project Hail Mary & In Flight Book skipped BEFORE search
    assert not any("Project Hail Mary" in q for q in searched)
    assert not any("In Flight Book" in q for q in searched)
    # Unique Candidate blocked AFTER search via MD5 match
    assert enqueued == ["Dune Messiah", "Mistborn 2"]
    assert res["queued"] == 2
    assert res["skipped_in_archive"] == 3


def test_autofetch_review_fixes_series_roman_author_orphaned_jobs_offline_and_manual_run(tmp_path, monkeypatch):
    """Regression tests for all adversarial review findings on Auto-hent."""
    from ordpresse.services.discovery.autofetch import pick_best_search_match, run_auto_fetch_for_feed
    from ordpresse.services.discovery.store import (
        build_archive_index,
        clear_auto_fetch_not_found,
        find_archive_book_match,
        get_recommendation_feed,
        record_auto_fetch_attempt,
        replace_or_upsert_recommendations,
        titles_represent_same_work,
    )

    # 1. pick_best_search_match rejects Dune sequels, box sets, Roman numeral mismatches, and same-surname wrong author
    dune = {"title": "Dune", "author": "Frank Herbert", "language": "en"}
    bad_dune_results = [
        {"md5": "1" * 32, "title": "Dune Messiah", "author": "Frank Herbert", "format": "epub", "language": "en", "source": "libgen"},
        {"md5": "2" * 32, "title": "Dune 6-Book Box Set", "author": "Frank Herbert", "format": "epub", "language": "en", "source": "libgen"},
        {"md5": "3" * 32, "title": "Children of Dune", "author": "Frank Herbert", "format": "epub", "language": "en", "source": "libgen"},
    ]
    assert pick_best_search_match(dune, bad_dune_results, allowed_formats=["epub"]) is None

    found1 = {"title": "Foundation I", "author": "Isaac Asimov", "language": "en"}
    found2 = [{"md5": "4" * 32, "title": "Foundation II", "author": "Isaac Asimov", "format": "epub", "language": "en", "source": "libgen"}]
    assert pick_best_search_match(found1, found2, allowed_formats=["epub"]) is None

    bs = {"title": "Mistborn", "author": "Brandon Sanderson", "language": "en"}
    wrong_author = [{"md5": "5" * 32, "title": "Mistborn", "author": "John Sanderson", "format": "epub", "language": "en", "source": "libgen"}]
    assert pick_best_search_match(bs, wrong_author, allowed_formats=["epub"]) is None

    # 2. Subtitle series & Roman numerals & same-surname in archive matching
    assert titles_represent_same_work("Star Wars: Thrawn", "Star Wars: Heir to the Empire") is False
    assert titles_represent_same_work("Foundation I", "Foundation II") is False
    assert titles_represent_same_work("Project Hail Mary: A Novel", "Project Hail Mary") is True

    db = _make_isolated_db(tmp_path, monkeypatch)
    db.save_downloaded_book(
        md5="f" * 32,
        title="Star Wars: Thrawn",
        author="Timothy Zahn",
        filename="thrawn.epub",
        size_bytes=1234,
        format="epub",
    )
    db.save_downloaded_book(
        md5="e" * 32,
        title="Different OPF Title",
        author="Some Translator",
        filename="opf.epub",
        size_bytes=1234,
        format="epub",
    )
    arch_idx = build_archive_index(db)
    assert find_archive_book_match(arch_idx, title="Star Wars: Heir to the Empire", author="Timothy Zahn") is None
    assert find_archive_book_match(arch_idx, title="Star Wars: Thrawn", author="Timothy Zahn") is not None

    # 3. Orphaned 'queued' row reconciles to 'failed' (not stuck forever) & OPF mismatch still resolves in_archive via af['md5']
    c_orphan = upsert_book_candidate(db, {"title": "Orphaned Download", "author": "Orphan Author", "language": "en", "source": "cf"})
    c_opf = upsert_book_candidate(db, {"title": "Original English Title", "author": "Orig Author", "language": "en", "source": "cf"})
    c_offline = upsert_book_candidate(db, {"title": "Mirror Down Book", "author": "Down Author", "language": "en", "source": "cf"})
    replace_or_upsert_recommendations(
        db,
        "for_you",
        [
            {"candidate_id": c_orphan["id"], "rerank_score": 95, "match_reason": "Match"},
            {"candidate_id": c_opf["id"], "rerank_score": 94, "match_reason": "Match"},
            {"candidate_id": c_offline["id"], "rerank_score": 93, "match_reason": "Match"},
        ],
    )
    record_auto_fetch_attempt(
        db,
        candidate_id=c_orphan["id"],
        normalized_key=c_orphan["normalized_key"],
        feed_source="for_you",
        score=95,
        status="queued",
        md5="9" * 32,
        job_id="gone-job-1",
    )
    record_auto_fetch_attempt(
        db,
        candidate_id=c_opf["id"],
        normalized_key=c_opf["normalized_key"],
        feed_source="for_you",
        score=94,
        status="queued",
        md5="e" * 32,
        job_id="done-opf-job",
    )

    feed = {it["title"]: it for it in get_recommendation_feed(db, "for_you", active_jobs=[])}
    assert feed["Orphaned Download"]["auto_fetch_status"] == "failed"
    assert feed["Original English Title"]["in_archive"] is True
    assert feed["Original English Title"]["auto_fetch_status"] == "downloaded"

    # clear_auto_fetch_not_found clears orphaned 'queued' row too
    cleared = clear_auto_fetch_not_found(db, active_jobs=[])
    assert cleared == 1

    # 4. Offline mirrors store status='error' (short cooldown), NOT 14-day 'not_found'
    save_discovery_config(
        db,
        auto_fetch_enabled=True,
        auto_fetch_min_score=85.0,
        auto_fetch_max_per_run=1,
        auto_fetch_feeds=["for_you"],
        auto_fetch_format="epub",
    )

    async def offline_search(query, category="all_books", languages=None, formats=None):
        return {"results": [], "source_status": {"libgen": "offline", "annas": "ddg"}}

    res_off = asyncio.run(
        run_auto_fetch_for_feed(
            db,
            feed_type="for_you",
            search_fn=offline_search,
            enqueue_fn=lambda **kw: {"id": "never"},
            active_jobs=[],
        )
    )
    assert res_off["not_found"] == 0
    feed2 = {it["title"]: it for it in get_recommendation_feed(db, "for_you", active_jobs=[])}
    assert feed2["Mirror Down Book"]["auto_fetch_status"] == "error"

    # 5. Manual run endpoint (0 LLM calls) respects global max_per_run=1
    import ordpresse.web.routers.discovery as disc_router

    c_m1 = upsert_book_candidate(db, {"title": "Manual One", "author": "Author M", "language": "en", "source": "cf"})
    c_m2 = upsert_book_candidate(db, {"title": "Manual Two", "author": "Author M", "language": "en", "source": "cf"})
    replace_or_upsert_recommendations(
        db,
        "for_you",
        [
            {"candidate_id": c_m1["id"], "rerank_score": 99, "match_reason": "Match"},
            {"candidate_id": c_m2["id"], "rerank_score": 98, "match_reason": "Match"},
        ],
    )
    enq_titles: list[str] = []

    from ordpresse.services.book_jobs import BookJobQueueService
    from ordpresse.services.mirror_prober import MirrorProberService

    async def ok_search(self, query, category="all_books", languages=None, formats=None):
        t = "Manual One" if "Manual One" in query else "Manual Two"
        m = "a" * 32 if t == "Manual One" else "b" * 32
        return {"results": [{"md5": m, "title": t, "author": "Author M", "format": "epub", "language": "en", "source": "libgen"}], "source_status": {"libgen": "ok"}}

    monkeypatch.setattr(MirrorProberService, "search_books", ok_search)
    monkeypatch.setattr(BookJobQueueService, "enqueue_download", lambda self, **kw: (enq_titles.append(kw["title"]), {"id": f"j-{len(enq_titles)}"})[1])
    monkeypatch.setattr(BookJobQueueService, "list_jobs", lambda self, limit=50: [])

    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))
    r_run = client.post("/api/discovery/auto-fetch/run?sync=true")
    assert r_run.status_code == 200
    assert r_run.json()["result"]["auto_fetch"]["queued"] == 1
    assert enq_titles == ["Manual One"]


def test_autofetch_round2_history_reconciliation_year_subtitle_author_and_global_caps(tmp_path, monkeypatch):
    """Round 2 adversarial fixes: history reconciliation, year subtitles, 1984 ordinal, strict 3-token author, cross-candidate downloaded dedup, and global check cap."""
    from ordpresse.services.discovery.autofetch import run_auto_fetch_across_feeds, run_auto_fetch_for_feed
    from ordpresse.services.discovery.store import (
        _author_tokens_match,
        _extract_title_ordinals,
        create_hunt,
        list_auto_fetch_history,
        record_auto_fetch_attempt,
        replace_or_upsert_recommendations,
        titles_represent_same_work,
        upsert_hunt_match,
    )

    # 1. Year subtitles & '1984' ordinal preservation
    assert titles_represent_same_work("The Martian", "The Martian - 2014") is True
    assert titles_represent_same_work("Project Hail Mary", "Project Hail Mary: 1st Edition") is True
    assert _extract_title_ordinals("1984") == [1984]
    assert _extract_title_ordinals("Animal Farm 1945") == []

    # 2. Strict 3-token author matching prevents wrong surname even with 2 shared given names
    assert _author_tokens_match("John Robert Smith", "John Robert Jones") is False
    assert _author_tokens_match("Weir, Andy", "Andy Weir") is True
    assert _author_tokens_match("A. Weir", "Andy Weir") is True

    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(
        db,
        auto_fetch_enabled=True,
        auto_fetch_min_score=85.0,
        auto_fetch_max_per_run=1,
        auto_fetch_feeds=["for_you", "hunt"],
        auto_fetch_format="epub",
    )

    # 3. list_auto_fetch_history reconciles queued -> downloaded (via md5) and queued -> failed (orphan)
    db.save_downloaded_book(
        md5="1" * 32,
        title="Archived Under OPF",
        author="OPF Author",
        filename="opf.epub",
        size_bytes=1234,
        format="epub",
    )
    c_done = upsert_book_candidate(db, {"title": "Fetched Earlier", "author": "Author Done", "language": "en", "source": "cf"})
    c_gone = upsert_book_candidate(db, {"title": "Gone Job", "author": "Author Gone", "language": "en", "source": "cf"})
    record_auto_fetch_attempt(db, candidate_id=c_done["id"], normalized_key=c_done["normalized_key"], feed_source="for_you", score=95, status="queued", md5="1" * 32, job_id="j-done")
    record_auto_fetch_attempt(db, candidate_id=c_gone["id"], normalized_key=c_gone["normalized_key"], feed_source="for_you", score=94, status="queued", md5="2" * 32, job_id="j-gone")

    hist = {it["title"]: it for it in list_auto_fetch_history(db, active_jobs=[])}
    assert hist["Fetched Earlier"]["status"] == "downloaded"
    assert hist["Gone Job"]["status"] == "failed"

    # 4. Cross-candidate downloaded dedup (same normalized_key, different candidate_id, file deleted from archive)
    c_dup_a = upsert_book_candidate(db, {"goodreads_id": "1001", "title": "Deleted After Fetch", "author": "Dedup Author", "language": "en", "source": "cf"})
    c_dup_b = upsert_book_candidate(db, {"goodreads_id": "1002", "title": "Deleted After Fetch", "author": "Dedup Author", "language": "en", "source": "hunt"})
    if c_dup_a["id"] == c_dup_b["id"]:
        # Force a distinct candidate row with the same normalized_key to simulate legacy duplicate rows
        with db._write_lock, db.cache_conn:
            cur = db.cache_conn.execute(
                "INSERT INTO book_candidates (goodreads_id, normalized_key, title, author, language, source) VALUES (?, ?, ?, ?, ?, ?)",
                ("1002", c_dup_a["normalized_key"], "Deleted After Fetch", "Dedup Author", "en", "hunt"),
            )
            c_dup_b = {"id": int(cur.lastrowid), "normalized_key": c_dup_a["normalized_key"]}
    assert c_dup_a["id"] != c_dup_b["id"]
    record_auto_fetch_attempt(db, candidate_id=c_dup_a["id"], normalized_key=c_dup_a["normalized_key"], feed_source="for_you", score=96, status="downloaded", md5="3" * 32, job_id="j-old")
    hunt = create_hunt(db, name="Dup Hunt", description="Test", languages=["en"])
    upsert_hunt_match(db, hunt_id=hunt["id"], candidate_id=c_dup_b["id"], concept_score=95, taste_score=95, reasoning="ok", evidence_summary="ok", taste_match_reason="ok")

    searched: list[str] = []

    async def miss_search(query, category="all_books", languages=None, formats=None):
        searched.append(query)
        return {"results": [], "source_status": {"libgen": "ok"}}

    res_dup = asyncio.run(
        run_auto_fetch_for_feed(db, feed_type="hunt", hunt_id=hunt["id"], search_fn=miss_search, enqueue_fn=lambda **kw: {"id": "never"}, active_jobs=[])
    )
    assert res_dup["checked"] == 0
    assert searched == []

    # 5. Global max_checks cap across multiple feeds/hunts (max_per_run=1 -> max_checks=8)
    for i in range(12):
        c = upsert_book_candidate(db, {"title": f"Rare Miss {i}", "author": f"Author {i}", "language": "en", "source": "cf"})
        replace_or_upsert_recommendations(db, "for_you", [{"candidate_id": c["id"], "rerank_score": 90 + (i % 5), "match_reason": "Match"}], replace=False)

    res_cap = asyncio.run(
        run_auto_fetch_across_feeds(
            db,
            targets=[("for_you", None), ("hunt", hunt["id"])],
            search_fn=miss_search,
            enqueue_fn=lambda **kw: {"id": "never"},
            active_jobs=[],
        )
    )
    assert res_cap["checked"] == 8


def test_autofetch_round3_paren_volumes_and_cross_feed_active_jobs(tmp_path, monkeypatch):
    """Round 3 adversarial fixes: parenthetical volume guards and cross-feed active_jobs propagation."""
    from ordpresse.services.discovery.autofetch import pick_best_search_match, run_auto_fetch_across_feeds
    from ordpresse.services.discovery.store import (
        create_hunt,
        replace_or_upsert_recommendations,
        titles_represent_same_work,
        upsert_hunt_match,
    )

    # 1. Parenthetical volume/part markers prevent false matches; edition/year parentheticals still match
    assert titles_represent_same_work("Mistborn", "Mistborn (Book 2)") is False
    assert titles_represent_same_work("Dune", "Dune (Vol. 2)") is False
    assert titles_represent_same_work("Foundation", "Foundation (Part II)") is False
    assert titles_represent_same_work("Project Hail Mary", "Project Hail Mary (1st Edition)") is True
    assert titles_represent_same_work("The Martian", "The Martian (2014)") is True

    cand_mist = {"title": "Mistborn", "author": "Brandon Sanderson", "language": "en"}
    vol2 = [{"md5": "7" * 32, "title": "Mistborn (Book 2)", "author": "Brandon Sanderson", "format": "epub", "language": "en", "source": "libgen"}]
    assert pick_best_search_match(cand_mist, vol2, allowed_formats=["epub"]) is None

    # 2. Cross-feed active_jobs propagation prevents re-searching/double-enqueueing same work in Feed 2
    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(
        db,
        auto_fetch_enabled=True,
        auto_fetch_min_score=85.0,
        auto_fetch_max_per_run=3,
        auto_fetch_feeds=["for_you", "hunt"],
        auto_fetch_format="epub",
    )
    c1 = upsert_book_candidate(db, {"goodreads_id": "2001", "title": "Shared Hit", "author": "Shared Author", "language": "en", "source": "cf"})
    with db._write_lock, db.cache_conn:
        cur = db.cache_conn.execute(
            "INSERT INTO book_candidates (goodreads_id, normalized_key, title, author, language, source) VALUES (?, ?, ?, ?, ?, ?)",
            ("2002", c1["normalized_key"], "Shared Hit", "Shared Author", "en", "hunt"),
        )
        c2_id = int(cur.lastrowid)

    replace_or_upsert_recommendations(db, "for_you", [{"candidate_id": c1["id"], "rerank_score": 96, "match_reason": "Match"}])
    hunt = create_hunt(db, name="Shared Hunt", description="Test", languages=["en"])
    upsert_hunt_match(db, hunt_id=hunt["id"], candidate_id=c2_id, concept_score=95, taste_score=95, reasoning="ok", evidence_summary="ok", taste_match_reason="ok")

    searched: list[str] = []
    enqueued: list[str] = []

    async def ok_search(query, category="all_books", languages=None, formats=None):
        searched.append(query)
        return {"results": [{"md5": "8" * 32, "title": "Shared Hit", "author": "Shared Author", "format": "epub", "language": "en", "source": "libgen"}], "source_status": {"libgen": "ok"}}

    def ok_enqueue(md5, title="", author="", target_format="epub"):
        enqueued.append(title)
        return {"id": f"job-{len(enqueued)}"}

    res = asyncio.run(
        run_auto_fetch_across_feeds(
            db,
            targets=[("for_you", None), ("hunt", hunt["id"])],
            search_fn=ok_search,
            enqueue_fn=ok_enqueue,
            active_jobs=[],
        )
    )
    assert len(searched) == 1
    assert enqueued == ["Shared Hit"]
    assert res["queued"] == 1


def test_openlibrary_language_picker_and_candidate_lang_self_heal(tmp_path, monkeypatch):
    """_pick_openlibrary_language prefers da/en over arbitrary 3-letter codes; upsert self-heals poisoned rows."""
    from ordpresse.services.discovery.enrichment import _pick_openlibrary_language

    assert _pick_openlibrary_language(["chi", "eng", "dan"], title="Fall of Giants") == "en"
    assert _pick_openlibrary_language(["chi", "eng", "dan"], title="Æbleskiver i julen") == "da"
    assert _pick_openlibrary_language(["dan", "eng"], title="Historien om det store hus") == "da"
    assert _pick_openlibrary_language(["tur", "eng"], title="Notre Dame de Paris") == "en"
    assert _pick_openlibrary_language(["pol", "ger"], title="Der Prozess") == "de"
    assert _pick_openlibrary_language(["jpn", "kor"], title="Unknown") == "jpn"
    assert _pick_openlibrary_language([], title="Empty") == ""

    db = _make_isolated_db(tmp_path, monkeypatch)
    # Poisoned 3-letter code gets healed to 'en'
    c1 = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL1W", "title": "Fall of Giants", "author": "Ken Follett", "language": "chi", "source": "cf"},
    )
    assert c1["language"] == "chi"
    healed = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL1W", "title": "Fall of Giants", "author": "Ken Follett", "language": "en", "source": "cf"},
    )
    assert healed["id"] == c1["id"]
    assert healed["language"] == "en"

    # Valid 2-letter code like 'fr' must NOT be overwritten
    c2 = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL2W", "title": "Hernani", "author": "Victor Hugo", "language": "fr", "source": "cf"},
    )
    kept = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL2W", "title": "Hernani", "author": "Victor Hugo", "language": "en", "source": "cf"},
    )
    assert kept["id"] == c2["id"]
    assert kept["language"] == "fr"

    # update_candidate_context_and_profile also self-heals >2-char codes while preserving valid 2-letter codes
    from ordpresse.services.discovery.store import update_candidate_context_and_profile

    c3 = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL3W", "title": "Notre Dame", "author": "Victor Hugo", "language": "tur", "source": "cf"},
    )
    u3 = update_candidate_context_and_profile(db, c3["id"], extra_meta={"language": "en"})
    assert u3 is not None and u3["language"] == "en"

    c4 = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL4W", "title": "Der Prozess", "author": "Franz Kafka", "language": "de", "source": "cf"},
    )
    u4 = update_candidate_context_and_profile(db, c4["id"], extra_meta={"language": "en"})
    assert u4 is not None and u4["language"] == "de"


def test_llm_seed_partial_json_salvage_and_concurrent_verification(tmp_path, monkeypatch):
    """Truncated JSON proposals from LLM are salvaged and verified concurrently against OpenLibrary."""
    from ordpresse.services.discovery.llm_client import JSONParseError

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")

    truncated_raw = (
        '{"proposals": ['
        '{"title": "Salvaged One", "author": "Alpha Auth", "language": "en"}, '
        '{"title": "Salvaged Two", "author": "Beta Auth", "language": "da"}, '
        '{"title": "Salvaged Three", "author": "Gamma Auth", "language": "en"}, '
        '{"title": "Half Cut", "aut'
    )

    async def truncated_llm(system_prompt, user_prompt, **kwargs):
        raise JSONParseError("truncated", raw_content=truncated_raw)

    ol_map = {
        "Salvaged One": ("/works/OL101W", "Alpha Auth", ["eng"]),
        "Salvaged Two": ("/works/OL102W", "Beta Auth", ["dan"]),
        "Salvaged Three": ("/works/OL103W", "Gamma Auth", ["tur", "eng"]),
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if "openlibrary.org/search.json" in str(req.url):
            title = req.url.params.get("title", "")
            hit = ol_map.get(title)
            if hit:
                key, author, langs = hit
                return httpx.Response(200, json={
                    "docs": [{"key": key, "title": title, "author_name": [author], "language": langs}]
                })
            return httpx.Response(200, json={"docs": []})
        return httpx.Response(404)

    verified, rejected = asyncio.run(
        generate_llm_seed_candidates(
            {"core_summary": "test", "hypotheses": []},
            ["Read A", "Read A", "Read B"],
            cfg,
            transport=httpx.MockTransport(handler),
            llm_caller=truncated_llm,
        )
    )
    assert rejected == 0
    assert [v["title"] for v in verified] == ["Salvaged One", "Salvaged Two", "Salvaged Three"]
    assert verified[2]["language"] == "en"


def test_for_you_gathers_diverse_authors_hardcover_promotes_overflow_seeds_and_accumulates(tmp_path, monkeypatch):
    """CF spans unique authors + Hardcover, enforces per-author cap, promotes overflow seeds, and accumulates across runs."""
    from ordpresse.services.discovery.store import save_taste_summary, upsert_signal

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key", hardcover_api_token="hc-tok-123")
    save_taste_summary(
        db,
        core_summary="Historiske murstensromaner med håndværk og samfundsdrama.",
        hypotheses=[{"id": "h1", "statement": "Elsker dyb research", "polarity": "like", "status": "confirmed"}],
        time_decay_enabled=False,
        signals_count_at_gen=4,
    )

    # 6 signals across 4 unique authors (including duplicate author Ken Follett without goodreads_id)
    for title, author, gid in [
        ("Pillars", "Ken Follett", ""),
        ("World Without End", "Ken Follett", ""),
        ("Column of Fire", "Ken Follett", ""),
        ("Les Miserables", "Victor Hugo", ""),
        ("The Physician", "Noah Gordon", ""),
        ("The Women", "Kristin Hannah", ""),
    ]:
        upsert_signal(
            db,
            signal_key=f"s:{title}",
            goodreads_id=gid,
            title=title,
            author=author,
            signal_type="favorite",
            weight=2.0,
            rating=5,
            source="hardcover_read",
        )

    hc_queries: list[str] = []
    seed_calls: list[list[str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "api.hardcover.app/v1/graphql" in url:
            body = json.loads(req.content.decode("utf-8"))
            q = (body.get("variables") or {}).get("q", "")
            hc_queries.append(q)
            if q == "Ken Follett":
                hits = [
                    {"document": {"id": 1000 + i, "title": f"Follett Book {i}", "author_names": ["Ken Follett"], "pages": 600}}
                    for i in range(1, 5)
                ]
                return httpx.Response(200, json={"data": {"search": {"results": {"hits": hits}}}})
            return httpx.Response(200, json={"data": {"search": {"results": {"hits": []}}}})
        if "openlibrary.org/search.json" in url:
            title_param = req.url.params.get("title", "")
            author_param = req.url.params.get("author", "")
            if title_param:
                slug = title_param.replace(" ", "")
                return httpx.Response(200, json={
                    "docs": [{
                        "key": f"/works/OL_{slug}",
                        "title": title_param,
                        "author_name": [author_param],
                        "language": ["tur", "eng"],
                    }]
                })
            # Author search
            q = req.url.params.get("author") or req.url.params.get("q", "")
            slug_a = q.replace(" ", "")
            return httpx.Response(200, json={
                "docs": [{
                    "key": f"/works/OL_CF_{slug_a}",
                    "title": f"{q} Classic",
                    "author_name": [q],
                    "language": ["pol", "eng"],
                }]
            })
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    call_no = {"n": 0}

    async def fake_llm(system_prompt, user_prompt, **kwargs):
        if "bogprofil" in system_prompt:
            data = json.loads(user_prompt)
            if isinstance(data.get("books"), list):
                return {
                    "profiles": [
                        {
                            "index": b["index"],
                            "primary_driver": "plot",
                            "realism_level": "grounded_historical",
                            "pacing": "steady",
                            "prose_style": "Klar",
                            "primary_themes": ["historie", "samfund"],
                            "strengths": ["stærk"],
                            "common_criticisms": ["lang"],
                            "summary_of_appeal": "Fin bog.",
                        }
                        for b in data["books"]
                    ]
                }
            return {
                "primary_driver": "plot", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Klar", "primary_themes": ["historie", "samfund"],
                "strengths": ["stærk"], "common_criticisms": ["lang"], "summary_of_appeal": "Fin bog.",
            }
        if "forfatterprofil" in system_prompt:
            return {
                "writing_style": "Klar", "typical_themes": ["historie"],
                "research_depth": "high", "melodrama_risk": "low", "short_summary": "Solid.",
            }
        if "Foreslå" in system_prompt:
            call_no["n"] += 1
            payload = json.loads(user_prompt)
            seed_calls.append(payload.get("exclude_titles") or [])
            if call_no["n"] == 1:
                # 25 proposals (> WILDCARD_TARGET=9) -> overflow fills safe_pool to 21 + 9 wildcards = 30!
                return {
                    "proposals": [
                        {"title": f"Seed Wave1 {i}", "author": f"Seed Auth {i}", "language": "en"}
                        for i in range(1, 26)
                    ]
                }
            return {
                "proposals": [
                    {"title": f"Seed Wave2 {i}", "author": f"Seed2 Auth {i}", "language": "en"}
                    for i in range(1, 11)
                ]
            }
        data = json.loads(user_prompt)
        return {
            "results": [
                {
                    "candidate_index": c["candidate_index"],
                    "reasoning": "God historisk dybde.",
                    "rerank_score": 82,
                    "match_reason": f"Passer godt: {c['title']}.",
                }
                for c in data["candidates"]
            ]
        }

    # Run 1
    r1 = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=fake_llm, seed=1))
    assert r1["status"] == "completed"
    # Unique authors queried on Hardcover (Ken Follett queried only ONCE despite 3 signals!)
    assert hc_queries.count("Ken Follett") == 1
    assert set(["Ken Follett", "Victor Hugo", "Noah Gordon", "Kristin Hannah"]).issubset(set(hc_queries))

    feed1 = get_recommendation_feed(db, "for_you")
    titles1 = {x["title"] for x in feed1}
    # All 4 authors represented + overflow seeds promoted beyond 9
    assert len(titles1) >= 15
    follett_in_run1 = [t for t in titles1 if "Follett" in t]
    assert len(follett_in_run1) <= 2

    # Run 2 accumulates new Wave 2 books without wiping Run 1
    r2 = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=fake_llm, seed=2))
    assert r2["status"] == "completed"
    assert len(seed_calls) >= 2
    # Run 1 ranked titles were excluded from Run 2 LLM seeding prompt
    assert any(t in seed_calls[1] for t in titles1)

    feed2 = get_recommendation_feed(db, "for_you")
    titles2 = {x["title"] for x in feed2}
    assert titles1.issubset(titles2)
    assert len(titles2) > len(titles1)
    assert any(t.startswith("Seed Wave2 ") for t in titles2)


def test_rejected_wildcards_marked_evaluated_and_not_requeued_on_next_run(tmp_path, monkeypatch):
    """Rejected wildcards get raw_context.wildcard_rejected_at and are excluded from future seeding & wildcard pools."""
    from ordpresse.services.discovery.store import get_book_candidate, save_taste_summary

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")
    save_taste_summary(
        db,
        core_summary="Historiske romaner.",
        hypotheses=[{"id": "h1", "statement": "Dyb research", "polarity": "like", "status": "confirmed"}],
        time_decay_enabled=False,
        signals_count_at_gen=2,
    )

    for i in range(1, 5):
        upsert_book_candidate(
            db,
            {"openlibrary_key": f"/works/OL_CF_{i}", "title": f"CF Safe {i}", "author": f"CF Auth {i}", "language": "en", "source": "cf"},
        )
    rej = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL_REJ_1", "title": "Rejected Wild", "author": "Rej Auth", "language": "en", "source": "llm_seed"},
    )

    seen_excl: list[list[str]] = []
    rerank_seen: list[list[str]] = []

    async def fake_llm(system_prompt, user_prompt, **kwargs):
        if "bogprofil" in system_prompt:
            data = json.loads(user_prompt)
            if isinstance(data.get("books"), list):
                return {
                    "profiles": [
                        {
                            "index": b["index"], "primary_driver": "plot", "realism_level": "grounded_historical",
                            "pacing": "steady", "prose_style": "Klar", "primary_themes": ["historie", "samfund"],
                            "strengths": ["god"], "common_criticisms": ["lang"], "summary_of_appeal": "Fin.",
                        }
                        for b in data["books"]
                    ]
                }
            return {
                "primary_driver": "plot", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Klar", "primary_themes": ["historie", "samfund"],
                "strengths": ["god"], "common_criticisms": ["lang"], "summary_of_appeal": "Fin.",
            }
        if "forfatterprofil" in system_prompt:
            return {
                "writing_style": "Klar", "typical_themes": ["historie"],
                "research_depth": "high", "melodrama_risk": "low", "short_summary": "Solid.",
            }
        if "Foreslå" in system_prompt:
            seen_excl.append(json.loads(user_prompt).get("exclude_titles") or [])
            return {"proposals": []}
        data = json.loads(user_prompt)
        rerank_seen.append([c["title"] for c in data["candidates"]])
        score_map = {"Rejected Wild": 65, "Fresh Wild": 92}
        return {
            "results": [
                {
                    "candidate_index": c["candidate_index"],
                    "reasoning": "Evalueret.",
                    "rerank_score": score_map.get(c["title"], 80),
                    "match_reason": f"Match: {c['title']}.",
                }
                for c in data["candidates"]
            ]
        }

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    r1 = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=fake_llm, seed=1))
    assert r1["status"] == "completed"
    assert r1["wildcards_rescued"] == 0
    feed1_titles = {x["title"] for x in get_recommendation_feed(db, "for_you")}
    assert "Rejected Wild" not in feed1_titles

    rej_after = get_book_candidate(db, rej["id"])
    assert rej_after is not None and rej_after["raw_context"].get("wildcard_rejected_at")

    # Add a fresh wildcard and run again
    upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL_FRESH_1", "title": "Fresh Wild", "author": "Fresh Auth", "language": "en", "source": "llm_seed"},
    )
    rerank_seen.clear()
    seen_excl.clear()

    r2 = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=fake_llm, seed=2))
    assert r2["status"] == "completed"
    assert r2["wildcards_rescued"] == 1
    assert any("Rejected Wild" in ex for ex in seen_excl)
    assert rerank_seen == [["Fresh Wild"]]
    feed2_titles = {x["title"] for x in get_recommendation_feed(db, "for_you")}
    assert "Fresh Wild" in feed2_titles
    assert "Rejected Wild" not in feed2_titles


def test_gemini_endpoint_sets_low_reasoning_effort():
    """Google Gemini OpenAI-compatible endpoint receives reasoning_effort='low'; other endpoints do not."""
    seen_payloads: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_payloads.append((str(req.url), json.loads(req.content.decode("utf-8"))))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]},
        )

    transport = httpx.MockTransport(handler)
    res_g = asyncio.run(
        call_json_llm(
            {
                "llm_api_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "llm_api_key": "k-gem",
                "llm_model": "gemini-flash-latest",
            },
            system_prompt="Return JSON.",
            user_prompt="ping",
            transport=transport,
        )
    )
    assert res_g == {"ok": True}
    assert seen_payloads[-1][1].get("reasoning_effort") == "low"

    res_o = asyncio.run(
        call_json_llm(
            {
                "llm_api_base_url": "https://api.openai.com/v1",
                "llm_api_key": "k-oai",
                "llm_model": "gpt-4o-mini",
            },
            system_prompt="Return JSON.",
            user_prompt="ping",
            transport=transport,
        )
    )
    assert res_o == {"ok": True}
    assert "reasoning_effort" not in seen_payloads[-1][1]


def test_openlibrary_and_hardcover_author_filter_blocks_junk_and_wrong_authors():
    """Author-scoped CF searches reject wrong authors, non-Latin titles, bracketed collections, and junk langs."""
    from ordpresse.services.discovery.enrichment import fetch_hardcover_search, fetch_openlibrary_search

    ol_queries: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "openlibrary.org/search.json" in url:
            ol_queries.append(dict(req.url.params))
            return httpx.Response(
                200,
                json={
                    "docs": [
                        {"key": "/works/OL1", "title": "[Chinese Children's Literature Collection, 1949-1996]", "author_name": [""], "language": ["chi"]},
                        {"key": "/works/OL2", "title": "Huang Zunxian yu Riben you ren bi tan yi gao", "author_name": ["Huang, Zunxian"], "language": ["chi"]},
                        {"key": "/works/OL3", "title": "民國珍稀短刊斷刊", "author_name": ["Hai Yo Huang"], "language": ["chi"]},
                        {"key": "/works/OL4", "title": "Wrong Author Book", "author_name": ["Someone Else"], "language": ["eng"]},
                        {"key": "/works/OL5", "title": "Clean Python Guide", "author_name": ["Hai Yo Huang"], "language": ["eng"]},
                    ]
                },
            )
        if "api.hardcover.app/v1/graphql" in url:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "search": {
                            "results": {
                                "hits": [
                                    {"document": {"id": 1, "title": "The Pillars of the Earth", "author_names": ["Ken Follett"]}},
                                    {"document": {"id": 2, "title": "Unrelated Book", "author_names": ["Jane Doe"]}},
                                    {"document": {"id": 3, "title": "中文书名", "author_names": ["Ken Follett"]}},
                                    {"document": {"id": 4, "title": "[Follett Anthology]", "author_names": ["Ken Follett"]}},
                                ]
                            }
                        }
                    }
                },
            )
        return httpx.Response(404)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ol = await fetch_openlibrary_search(client, "Hai Yo Huang", author="Hai Yo Huang", limit=6)
            hc = await fetch_hardcover_search(client, "hc-tok", "Ken Follett", author="Ken Follett", limit=6)
            return ol, hc

    ol_hits, hc_hits = asyncio.run(_run())
    assert ol_queries and ol_queries[0].get("author") == "Hai Yo Huang" and "q" not in ol_queries[0]
    assert [h["title"] for h in ol_hits] == ["Clean Python Guide"]
    assert [h["title"] for h in hc_hits] == ["The Pillars of the Earth"]


def test_feed_deduplicates_editions_by_hardcover_id_and_bilingual_title_and_excludes_read_variants(tmp_path, monkeypatch):
    """Feed collapses duplicate editions (same hardcover_id / bilingual title) preferring en/da and excludes read variants."""
    from ordpresse.services.discovery.store import get_discovery_config, replace_or_upsert_recommendations, upsert_signal

    db = _make_isolated_db(tmp_path, monkeypatch)

    # Read signal with series suffix "(Kingsbridge, #1)"
    upsert_signal(
        db,
        signal_key="s:pillars",
        goodreads_id="5043",
        title="The Pillars of the Earth (Kingsbridge, #1)",
        author="Ken Follett",
        signal_type="favorite",
        weight=2.0,
        rating=5,
        source="goodreads_csv",
    )
    # Candidate matching read signal via canonical work key (no goodreads_id!)
    c_read_dup = upsert_book_candidate(
        db,
        {"hardcover_id": "999", "title": "Pillars of the Earth", "author": "Ken Follett", "language": "en", "source": "cf"},
    )
    # Two SEPARATE legacy rows sharing hardcover_id=806232 and bilingual title (like live DB)
    with db._write_lock:
        with db.cache_conn:
            cur1 = db.cache_conn.execute(
                "INSERT INTO book_candidates (hardcover_id, openlibrary_key, normalized_key, title, author, language, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("806232", "", "cathedral of the sea::ildefonso falcones", "Cathedral of the sea", "Ildefonso Falcones", "", "cf"),
            )
            c_cat_blank = {"id": int(cur1.lastrowid)}
            cur2 = db.cache_conn.execute(
                "INSERT INTO book_candidates (hardcover_id, openlibrary_key, normalized_key, title, author, language, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("806232", "/works/OL9107104W", "la catedral del mar the cathedral of the sea::ildefonso falcones de sierra", "La Catedral del mar / The Cathedral of the Sea", "Ildefonso Falcones de Sierra", "en", "cf"),
            )
            c_cat_en = {"id": int(cur2.lastrowid)}
    # Distinct book with same author (different canonical title & id, English edition)
    c_other = upsert_book_candidate(
        db,
        {"hardcover_id": "1102866", "title": "The Barefoot Queen", "author": "Ildefonso Falcones", "language": "en", "source": "cf"},
    )

    replace_or_upsert_recommendations(
        db,
        "for_you",
        [
            {"candidate_id": c_read_dup["id"], "rerank_score": 99, "match_reason": "Already read"},
            {"candidate_id": c_cat_blank["id"], "rerank_score": 96, "match_reason": "Blank lang"},
            {"candidate_id": c_cat_en["id"], "rerank_score": 96, "match_reason": "English lang"},
            {"candidate_id": c_other["id"], "rerank_score": 91, "match_reason": "Distinct"},
        ],
    )

    feed = get_recommendation_feed(db, "for_you")
    ids = [x["id"] for x in feed]
    assert c_read_dup["id"] not in ids
    assert c_cat_en["id"] in ids
    assert c_cat_blank["id"] not in ids
    assert c_other["id"] in ids
    assert len(feed) == 2


def test_reranker_excludes_already_read_translations_and_low_score_junk(tmp_path, monkeypatch):
    """already_read_or_duplicate=True and rerank_score < 55 are excluded from for_you, marked, and skipped on rerun."""
    from ordpresse.services.discovery.store import get_book_candidate, save_taste_summary, upsert_signal

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")
    save_taste_summary(
        db,
        core_summary="Historiske romaner.",
        hypotheses=[{"id": "h1", "statement": "Dyb research", "polarity": "like", "status": "confirmed"}],
        time_decay_enabled=False,
        signals_count_at_gen=2,
    )
    upsert_signal(
        db,
        signal_key="s:havet",
        goodreads_id="9883297",
        title="Havets katedral",
        author="Ildefonso Falcones",
        signal_type="like",
        weight=1.0,
        rating=4,
        source="hardcover_read",
    )

    c_trans = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL_T1", "title": "Cathedral of the Sea", "author": "Ildefonso Falcones", "language": "en", "source": "cf"},
    )
    c_junk = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL_J1", "title": "Mimbo Jimbo", "author": "Jakob Martin Strid", "language": "da", "source": "cf"},
    )
    c_good = upsert_book_candidate(
        db,
        {"openlibrary_key": "/works/OL_G1", "title": "The Good Historical Novel", "author": "Great Author", "language": "en", "source": "cf"},
    )

    saw_already_read: list[str] = []

    async def fake_llm(system_prompt, user_prompt, **kwargs):
        if "bogprofil" in system_prompt:
            data = json.loads(user_prompt)
            if isinstance(data.get("books"), list):
                return {
                    "profiles": [
                        {
                            "index": b["index"], "primary_driver": "plot", "realism_level": "grounded_historical",
                            "pacing": "steady", "prose_style": "Klar", "primary_themes": ["historie", "samfund"],
                            "strengths": ["god"], "common_criticisms": ["lang"], "summary_of_appeal": "Fin.",
                        }
                        for b in data["books"]
                    ]
                }
            return {
                "primary_driver": "plot", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Klar", "primary_themes": ["historie", "samfund"],
                "strengths": ["god"], "common_criticisms": ["lang"], "summary_of_appeal": "Fin.",
            }
        if "Foreslå" in system_prompt:
            return {"proposals": []}
        payload = json.loads(user_prompt)
        saw_already_read.extend(payload.get("already_read_books") or [])
        out = []
        for c in payload["candidates"]:
            if c["title"] == "Cathedral of the Sea":
                out.append({"candidate_index": c["candidate_index"], "reasoning": "Oversættelse af læst bog.", "rerank_score": 85, "match_reason": "Match.", "already_read_or_duplicate": True})
            elif c["title"] == "Mimbo Jimbo":
                out.append({"candidate_index": c["candidate_index"], "reasoning": "Billedbog.", "rerank_score": 12, "match_reason": "Ikke match.", "already_read_or_duplicate": False})
            else:
                out.append({"candidate_index": c["candidate_index"], "reasoning": "Stærk match.", "rerank_score": 88, "match_reason": "Super match.", "already_read_or_duplicate": False})
        return {"results": out}

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=fake_llm, seed=1))
    assert res["status"] == "completed"
    assert any("Havets katedral" in x for x in saw_already_read)

    feed = get_recommendation_feed(db, "for_you")
    assert [x["id"] for x in feed] == [c_good["id"]]

    t_row = get_book_candidate(db, c_trans["id"])
    j_row = get_book_candidate(db, c_junk["id"])
    assert t_row is not None and t_row["raw_context"].get("already_read_excluded_at")
    assert j_row is not None and j_row["raw_context"].get("low_score_excluded_at")







def test_gemini_reasoning_effort_400_falls_back_without_param():
    """If the Gemini model rejects reasoning_effort (HTTP 400), the call is retried without it."""
    payloads: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        payloads.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, text='{"error": "Unsupported parameter: reasoning_effort"}')
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]},
        )

    res = asyncio.run(
        call_json_llm(
            {
                "llm_api_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "llm_api_key": "k-gem",
                "llm_model": "gemini-2.0-flash",
            },
            system_prompt="Return JSON.",
            user_prompt="ping",
            transport=httpx.MockTransport(handler),
        )
    )
    assert res == {"ok": True}
    assert len(payloads) == 2
    assert "reasoning_effort" in payloads[0] and "reasoning_effort" not in payloads[1]


def test_for_you_run_purges_existing_low_score_rows(tmp_path, monkeypatch):
    """A completed for_you run removes pre-existing junk (<55) rows but leaves other feeds untouched."""
    from ordpresse.services.discovery.store import get_discovery_config, replace_or_upsert_recommendations, save_taste_summary

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key")
    save_taste_summary(
        db,
        core_summary="Historiske romaner.",
        hypotheses=[{"id": "h1", "statement": "Dyb research", "polarity": "like", "status": "confirmed"}],
        time_decay_enabled=False,
        signals_count_at_gen=2,
    )
    junk = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_JUNK", "title": "Old Junk", "author": "Junk Auth", "language": "en", "source": "cf"}
    )
    tbr_low = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_TBRLOW", "title": "Low TBR", "author": "Tbr Auth", "language": "en", "source": "tbr"}
    )
    good = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_GOOD", "title": "New Good Book", "author": "Good Auth", "language": "en", "source": "cf"}
    )
    replace_or_upsert_recommendations(db, "for_you", [{"candidate_id": junk["id"], "rerank_score": 12, "match_reason": "Junk"}])
    replace_or_upsert_recommendations(db, "tbr", [{"candidate_id": tbr_low["id"], "rerank_score": 12, "match_reason": "Low"}])

    async def fake_llm(system_prompt, user_prompt, **kwargs):
        if "bogprofil" in system_prompt:
            data = json.loads(user_prompt)
            prof = {
                "primary_driver": "plot", "realism_level": "grounded_historical", "pacing": "steady",
                "prose_style": "Klar", "primary_themes": ["historie", "samfund"],
                "strengths": ["god"], "common_criticisms": ["lang"], "summary_of_appeal": "Fin.",
            }
            if isinstance(data.get("books"), list):
                return {"profiles": [{"index": b["index"], **prof} for b in data["books"]]}
            return prof
        if "Foreslå" in system_prompt:
            return {"proposals": []}
        payload = json.loads(user_prompt)
        return {
            "results": [
                {"candidate_index": c["candidate_index"], "reasoning": "Godt.", "rerank_score": 85, "match_reason": "Match."}
                for c in payload["candidates"]
            ]
        }

    transport = httpx.MockTransport(lambda req: httpx.Response(404))
    res = asyncio.run(run_discovery_pipeline(db, feed_type="for_you", cfg=cfg, transport=transport, llm_caller=fake_llm, seed=1))
    assert res["status"] == "completed"

    for_you_ids = {x["id"] for x in get_recommendation_feed(db, "for_you")}
    assert junk["id"] not in for_you_ids
    assert good["id"] in for_you_ids
    tbr_rows = db.cache_conn.execute("SELECT candidate_id FROM book_recommendations WHERE feed_type = 'tbr'").fetchall()
    assert {int(r[0]) for r in tbr_rows} == {tbr_low["id"]}


def test_preferred_languages_config_and_feed_filtering(tmp_path, monkeypatch):
    """Default preferred_languages is ['da', 'en'] and filters explicit & title-hinted foreign editions out of for_you."""
    from ordpresse.services.discovery.store import get_discovery_config, replace_or_upsert_recommendations

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = get_discovery_config(db, include_secrets=False)
    assert cfg["preferred_languages"] == ["da", "en"]

    keep_titles = [
        ("Fall of Giants", "Ken Follett", "en"),
        ("Fiskerne", "Hans Kirk", "en"),
        ("Moby Dick", "Herman Melville", "en"),
        ("The Bridge on the Drina", "Ivo Andrić", "en"),
        ("Dune", "Frank Herbert", ""),
        ("Æbleskiver i julen", "Børge Hansen", "da"),
    ]
    drop_titles = [
        ("Los herederos de la tierra", "Ildefonso Falcones", ""),
        ("En el amor y en la guerra", "Ildefonso Falcones", ""),
        ("La reina descalza", "Ildefonso Falcones", "es"),
        ("Cinq semaines en ballon", "Jules Verne", "en"),
        ("De la terre à la lune", "Jules Verne", "en"),
        ("Voyage au Centre de la Terre", "Jules Verne", "en"),
        ("Min svenska historia", "Vilhelm Moberg", "en"),
    ]

    rows = []
    keep_ids: set[int] = set()
    for i, (t, a, l) in enumerate(keep_titles):
        c = upsert_book_candidate(db, {"openlibrary_key": f"/works/OL_KP_{i}", "title": t, "author": a, "language": l, "source": "cf"})
        keep_ids.add(c["id"])
        rows.append({"candidate_id": c["id"], "rerank_score": 85, "match_reason": "Keep"})
    es_ids: set[int] = set()
    for i, (t, a, l) in enumerate(drop_titles):
        c = upsert_book_candidate(db, {"openlibrary_key": f"/works/OL_DR_{i}", "title": t, "author": a, "language": l, "source": "cf"})
        if "herederos" in t or "amor" in t or l == "es":
            es_ids.add(c["id"])
        rows.append({"candidate_id": c["id"], "rerank_score": 84, "match_reason": "Drop"})

    replace_or_upsert_recommendations(db, "for_you", rows)

    default_feed = get_recommendation_feed(db, "for_you")
    default_ids = {x["id"] for x in default_feed}
    assert default_ids == keep_ids

    # Enable Spanish via PATCH /api/discovery/config -> Spanish editions immediately appear
    with TestClient(app) as client:
        client.cookies.set("ordpresse_session", create_session_token(db))
        r_patch = client.patch("/api/discovery/config", json={"preferred_languages": ["da", "en", "es"]})
        assert r_patch.status_code == 200
        assert r_patch.json()["preferred_languages"] == ["da", "en", "es"]

        r_feed = client.get("/api/discovery/feed?feed=for_you")
        assert r_feed.status_code == 200
        body = r_feed.json()
        assert body["preferred_languages"] == ["da", "en", "es"]
        new_ids = {x["id"] for x in body["items"]}
        assert keep_ids.issubset(new_ids)
        assert es_ids.issubset(new_ids)
        # French and Swedish remain hidden
        titles = {x["title"] for x in body["items"]}
        assert "Cinq semaines en ballon" not in titles
        assert "Min svenska historia" not in titles


def test_openlibrary_language_picker_respects_foreign_title_hints():
    """OpenLibrary picker keeps foreign title language when present instead of stamping 'en'."""
    from ordpresse.services.discovery.enrichment import _pick_openlibrary_language

    assert _pick_openlibrary_language(["fre", "eng"], title="Cinq semaines en ballon") == "fr"
    assert _pick_openlibrary_language(["fre", "eng"], title="De la terre à la lune") == "fr"
    assert _pick_openlibrary_language(["fre", "eng"], title="Voyage au Centre de la Terre") == "fr"
    assert _pick_openlibrary_language(["swe", "eng"], title="Min svenska historia") == "sv"
    assert _pick_openlibrary_language(["spa", "eng"], title="Los herederos de la tierra") == "es"
    assert _pick_openlibrary_language(["chi", "eng", "dan"], title="Fall of Giants") == "en"
    assert _pick_openlibrary_language(["chi", "eng", "dan"], title="Æbleskiver i julen") == "da"


def test_round1_canonical_subtitles_and_title_language_hints(tmp_path, monkeypatch):
    """H1 & H4: distinct subtitles do not collide; generic subtitles still match; DA false positives fixed & EN detected."""
    from ordpresse.services.discovery.store import (
        canonical_work_keys,
        detect_title_language_hint,
        is_candidate_language_allowed,
    )

    # H1: distinct subtitles stay distinct; generic subtitles still collapse
    assert not (canonical_work_keys("Dune: Messiah", "Frank Herbert") & canonical_work_keys("Dune", "Frank Herbert"))
    assert not (
        canonical_work_keys("Kingsbridge: The Evening and the Morning", "Ken Follett")
        & canonical_work_keys("Kingsbridge: The Pillars of the Earth", "Ken Follett")
    )
    assert bool(
        canonical_work_keys("The Pillars of the Earth: A Novel", "Ken Follett")
        & canonical_work_keys("The Pillars of the Earth", "Ken Follett")
    )
    assert bool(
        canonical_work_keys("Fall of Giants: Book One of the Century Trilogy", "Ken Follett")
        & canonical_work_keys("Fall of Giants", "Ken Follett")
    )

    # H4: Danish false positives eliminated; English fallback detects English titles
    assert detect_title_language_hint("Du er min") != "fr"
    assert detect_title_language_hint("Der var mit hjem") != "de"
    assert detect_title_language_hint("To Die For") != "de"
    assert detect_title_language_hint("Der Prozess") == "de"
    assert detect_title_language_hint("Die Verwandlung") == "de"
    assert detect_title_language_hint("Cinq semaines en ballon") == "fr"
    assert detect_title_language_hint("Min svenska historia") == "sv"
    assert detect_title_language_hint("The Pillars of the Earth") == "en"
    assert detect_title_language_hint("Dune") == ""
    assert is_candidate_language_allowed({"title": "The Pillars of the Earth", "language": ""}, {"da"}) is False
    assert is_candidate_language_allowed({"title": "The Pillars of the Earth", "language": ""}, {"da", "en"}) is True


def test_round1_hunts_inherit_langs_dedupe_exclude_and_salvage(tmp_path, monkeypatch):
    """H2: create_hunt inherits preferred_languages; hunt feed & match_count use full exclusion + dedup + lang filter; _gather salvages JSON."""
    from ordpresse.services.discovery.hunts import _gather_hunt_candidates
    from ordpresse.services.discovery.llm_client import JSONParseError
    from ordpresse.services.discovery.store import (
        create_hunt,
        get_hunt,
        get_hunt_feed,
        save_discovery_config,
        upsert_hunt_match,
        upsert_signal,
    )

    db = _make_isolated_db(tmp_path, monkeypatch)
    cfg = save_discovery_config(db, llm_api_key="test-key", preferred_languages=["da", "de"])

    # Hunt created without explicit languages inherits ['da', 'de']
    hunt = create_hunt(db, name="Tysk Historie", description="Historisk håndværk")
    assert hunt["languages"] == ["da", "de"]

    # Read book matched only via hardcover_id
    read_cand = upsert_book_candidate(
        db, {"hardcover_id": "hc-read-1", "title": "Already Read HC", "author": "Read Auth", "language": "de", "source": "signal"}
    )
    upsert_signal(
        db,
        signal_key="s:read1",
        title="Already Read HC",
        author="Read Auth",
        signal_type="favorite",
        weight=2.0,
        rating=5,
        source="hardcover_read",
        candidate_id=read_cand["id"],
    )
    # Candidate with same hardcover_id (different title) must be excluded from hunt
    c_excl_hc = upsert_book_candidate(
        db, {"hardcover_id": "hc-read-1", "title": "Translated HC Edition", "author": "Read Auth", "language": "da", "source": "hunt"}
    )
    # Duplicate editions of the same work -> only 1 kept
    with db._write_lock, db.cache_conn:
        cur1 = db.cache_conn.execute(
            "INSERT INTO book_candidates (hardcover_id, normalized_key, title, author, language, source) VALUES (?, ?, ?, ?, ?, ?)",
            ("hc-dup-1", "werk a::max muster", "Werk A", "Max Muster", "de", "hunt"),
        )
        c_dup_de = int(cur1.lastrowid)
        cur2 = db.cache_conn.execute(
            "INSERT INTO book_candidates (hardcover_id, normalized_key, title, author, language, source) VALUES (?, ?, ?, ?, ?, ?)",
            ("hc-dup-1", "werk a::max muster alt", "Werk A Alt", "Max Muster", "da", "hunt"),
        )
        c_dup_da = int(cur2.lastrowid)
    # Foreign (Spanish) title must be filtered out
    c_es = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_ES_H1", "title": "Los herederos de la tierra", "author": "Ildefonso Falcones", "language": "", "source": "hunt"}
    )

    for cid in (c_excl_hc["id"], c_dup_de, c_dup_da, c_es["id"]):
        upsert_hunt_match(
            db,
            hunt_id=hunt["id"],
            candidate_id=cid,
            concept_score=85,
            taste_score=85,
            evidence_summary="Godt match",
            taste_match_reason="Passer godt",
        )

    feed = get_hunt_feed(db, hunt["id"])
    hunt_refreshed = get_hunt(db, hunt["id"])
    assert len(feed) == 1
    assert feed[0]["id"] == c_dup_da  # 'da' ranked ahead of 'de' per hunt["languages"]
    assert hunt_refreshed is not None and hunt_refreshed["match_count"] == len(feed)

    # _gather_hunt_candidates salvages truncated JSON and skips foreign-language verified hits
    async def fake_hunt_llm(system_prompt, user_prompt, **kwargs):
        if "søgetermer" in system_prompt:
            return {"queries": []}
        raise JSONParseError(
            "truncated",
            raw_content='{"proposals": [{"title": "Das Buch der Welt", "author": "Hans Weber", "language": "de"}, {"title": "Cinq semaines en ballon", "author": "Jules Verne", "language": "fr"}, {"title": "Cut',
        )

    def ol_handler(req: httpx.Request) -> httpx.Response:
        if "openlibrary.org/search.json" in str(req.url):
            t = req.url.params.get("title", "")
            if t == "Das Buch der Welt":
                return httpx.Response(200, json={"docs": [{"key": "/works/OL_DE_1", "title": t, "author_name": ["Hans Weber"], "language": ["ger"]}]})
            if t == "Cinq semaines en ballon":
                return httpx.Response(200, json={"docs": [{"key": "/works/OL_FR_1", "title": t, "author_name": ["Jules Verne"], "language": ["fre"]}]})
        return httpx.Response(200, json={"docs": []})

    gathered, rejected = asyncio.run(
        _gather_hunt_candidates(
            db,
            hunt,
            cfg,
            transport=httpx.MockTransport(ol_handler),
            llm_caller=fake_hunt_llm,
        )
    )
    assert rejected == 1  # French book rejected
    assert any(c["title"] == "Das Buch der Welt" for c in gathered)
    assert not any(c["title"] == "Cinq semaines en ballon" for c in gathered)


def test_round1_lang_expand_clears_low_score_and_self_heal_and_strict_config_api(tmp_path, monkeypatch):
    """H3, M1, M2: expanding preferred_languages clears low_score_excluded_at; _pick_openlibrary_language honors prefs; API rejects invalid langs; self-heal works for all supported langs."""
    from ordpresse.services.discovery.enrichment import _pick_openlibrary_language
    from ordpresse.services.discovery.store import get_book_candidate, save_discovery_config, update_candidate_context_and_profile

    assert _pick_openlibrary_language(["ger", "dan"], title="1984", preferred_languages=["da"]) == "da"
    assert _pick_openlibrary_language(["pol", "ger"], title="1984", preferred_languages=["de"]) == "de"
    assert _pick_openlibrary_language(["chi", "eng", "dan"], title="Fall of Giants", preferred_languages=["da", "en"]) == "en"

    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, preferred_languages=["da", "en"])

    # M2: self-heal >2-char code into 'de' (not just 'da'/'en')
    c_de = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_HEAL_DE", "title": "Der Prozess", "author": "Franz Kafka", "language": "tur", "source": "cf"}
    )
    healed = update_candidate_context_and_profile(
        db,
        c_de["id"],
        raw_context={"low_score_excluded_at": "2026-12-01T00:00:00+00:00", "keep_me": True},
        extra_meta={"language": "de"},
    )
    assert healed is not None and healed["language"] == "de"
    assert healed["raw_context"].get("low_score_excluded_at")

    # Seed a Danish junk candidate that MUST stay low_score_excluded when adding 'de'
    c_da_junk = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_DA_JUNK", "title": "Mimbo Jimbo", "author": "Jakob Martin Strid", "language": "da", "source": "cf"}
    )
    update_candidate_context_and_profile(
        db,
        c_da_junk["id"],
        raw_context={"low_score_excluded_at": "2026-12-01T00:00:00+00:00"},
    )

    # H3 / R3-M2: expanding preferred_languages with 'de' clears low_score_excluded_at on newly allowed 'de' book only
    save_discovery_config(db, preferred_languages=["da", "en", "de"])
    after = get_book_candidate(db, c_de["id"])
    assert after is not None
    assert "low_score_excluded_at" not in after["raw_context"]
    assert after["raw_context"].get("keep_me") is True
    after_junk = get_book_candidate(db, c_da_junk["id"])
    assert after_junk is not None
    assert after_junk["raw_context"].get("low_score_excluded_at")

    # M1: API rejects empty and unsupported preferred_languages with HTTP 400
    with TestClient(app) as client:
        client.cookies.set("ordpresse_session", create_session_token(db))
        assert client.patch("/api/discovery/config", json={"preferred_languages": []}).status_code == 400
        assert client.patch("/api/discovery/config", json={"preferred_languages": ["zz", "invalid"]}).status_code == 400


def test_round1_rerank_prioritizes_same_author_autofetch_meta_and_gemini_400(tmp_path, monkeypatch):
    """M3, M7, M8: same-author read books prioritized past 100 entries; autofetch skips hunt metadata-only; Gemini 400 retry without 'reasoning' word."""
    from ordpresse.services.discovery.autofetch import _is_metadata_only_item
    from ordpresse.services.discovery.hunts import _METADATA_ONLY_TASTE_REASON

    # M7: autofetch recognizes hunts._METADATA_ONLY_TASTE_REASON
    assert _is_metadata_only_item({"taste_match_reason": _METADATA_ONLY_TASTE_REASON}, "hunt") is True
    assert _is_metadata_only_item({"taste_match_reason": "Baseret på metadata (andet)"}, "hunt") is True
    assert _is_metadata_only_item({"taste_match_reason": "Stærk match med din smag."}, "hunt") is False

    # M3: rerank_batches_blind includes same-author read book even when it sits past index 100
    db = _make_isolated_db(tmp_path, monkeypatch)
    cand = upsert_book_candidate(db, {"title": "New Follett Book", "author": "Ken Follett", "language": "en", "source": "cf"})
    read_list = [{"title": f"Filler Read {i}", "author": f"Other Auth {i}"} for i in range(130)]
    read_list.append({"title": "The Pillars of the Earth", "author": "Ken Follett"})

    captured_read: list[str] = []

    async def fake_rerank_llm(system_prompt, user_prompt, **kwargs):
        payload = json.loads(user_prompt)
        captured_read.extend(payload.get("already_read_books") or [])
        return {"results": [{"candidate_index": 1, "reasoning": "Ok", "rerank_score": 80, "match_reason": "Godt"}]}

    asyncio.run(
        rerank_batches_blind(
            {"core_summary": "test", "hypotheses": []},
            [[cand]],
            {"llm_api_key": "k"},
            feed_type="for_you",
            already_read_books=read_list,
            llm_caller=fake_rerank_llm,
        )
    )
    assert any("The Pillars of the Earth" in item for item in captured_read)

    # M8: Gemini HTTP 400 with "Thinking is not supported" (no word 'reasoning') still retries without reasoning_effort
    payloads: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        payloads.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, text='{"error": "Thinking is not supported for this model"}')
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]})

    res = asyncio.run(
        call_json_llm(
            {
                "llm_api_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "llm_api_key": "k-gem",
                "llm_model": "gemini-2.0-flash",
            },
            system_prompt="Return JSON.",
            user_prompt="ping",
            transport=httpx.MockTransport(handler),
        )
    )
    assert res == {"ok": True}
    assert len(payloads) == 2
    assert "reasoning_effort" in payloads[0] and "reasoning_effort" not in payloads[1]


def test_round2_diacritic_english_titles_and_hunt_lang_validation_and_filters(tmp_path, monkeypatch):
    """R2-H1, R2-H2, R2-M1, R2-M3: English titles with diacritics; hunt lang API validation/inherit; OpenLibrary query lang filter; explicit single-language filter."""
    from ordpresse.services.discovery.enrichment import fetch_openlibrary_search
    from ordpresse.services.discovery.store import (
        create_hunt,
        detect_title_language_hint,
        get_hunt_feed,
        get_recommendation_feed,
        replace_or_upsert_recommendations,
        save_discovery_config,
        upsert_hunt_match,
    )

    # R2-H1: English titles containing diacritics stay 'en', native non-EN titles keep their language
    assert detect_title_language_hint("The Philosophy of Søren Kierkegaard") == "en"
    assert detect_title_language_hint("The Façade of Power") == "en"
    assert detect_title_language_hint("The Boy from Curaçao") == "en"
    assert detect_title_language_hint("The Niño Effect") == "en"
    assert detect_title_language_hint("Æbleskiver i julen") == "da"
    assert detect_title_language_hint("Quatrevingt-treize") == "fr"
    assert detect_title_language_hint("El niño de la pijama") == "es"

    # R2-M1: fetch_openlibrary_search without author filters out foreign results when preferred_languages is given
    def ol_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "docs": [
                    {"key": "/works/OL_OK", "title": "The Craft of Timber", "author_name": ["A. Smith"], "language": ["eng"]},
                    {"key": "/works/OL_ES", "title": "Los herederos de la tierra", "author_name": ["I. Falcones"], "language": ["spa"]},
                    {"key": "/works/OL_FR", "title": "Cinq semaines en ballon", "author_name": ["J. Verne"], "language": ["fre", "eng"]},
                ]
            },
        )

    async def _run_ol():
        async with httpx.AsyncClient(transport=httpx.MockTransport(ol_handler)) as client:
            return await fetch_openlibrary_search(client, "craft history", preferred_languages=["da", "en"])

    ol_hits = asyncio.run(_run_ol())
    assert [h["title"] for h in ol_hits] == ["The Craft of Timber"]

    # R2-H2: Hunt POST/PATCH reject unsupported languages with 400; PATCH [] inherits preferred_languages
    db = _make_isolated_db(tmp_path, monkeypatch)
    save_discovery_config(db, preferred_languages=["da", "de"])
    with TestClient(app) as client:
        client.cookies.set("ordpresse_session", create_session_token(db))
        r_bad_create = client.post("/api/discovery/hunts", json={"name": "Bad", "description": "Valid desc", "languages": ["zz"]})
        assert r_bad_create.status_code == 400
        r_ok_create = client.post("/api/discovery/hunts", json={"name": "Good", "description": "Valid desc", "languages": ["en"]})
        assert r_ok_create.status_code == 201
        hid = r_ok_create.json()["id"]
        assert client.patch(f"/api/discovery/hunts/{hid}", json={"languages": ["zz"]}).status_code == 400
        r_inherit = client.patch(f"/api/discovery/hunts/{hid}", json={"languages": []})
        assert r_inherit.status_code == 200
        assert r_inherit.json()["languages"] == ["da", "de"]

    # R2-M3: explicit single-language filter rejects mis-tagged foreign title and includes untagged title-hinted book
    save_discovery_config(db, preferred_languages=["da", "en"])
    c_fr_mislabeled = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_FR_MIS", "title": "Cinq semaines en ballon", "author": "Jules Verne", "language": "en", "source": "cf"}
    )
    c_da_untagged = upsert_book_candidate(
        db, {"hardcover_id": "hc-da-u1", "title": "Jordens søjler", "author": "Ken Follett", "language": "", "source": "cf"}
    )
    c_en_clean = upsert_book_candidate(
        db, {"openlibrary_key": "/works/OL_EN_CLN", "title": "Fall of Giants", "author": "Ken Follett", "language": "en", "source": "cf"}
    )
    replace_or_upsert_recommendations(
        db,
        "for_you",
        [
            {"candidate_id": c_fr_mislabeled["id"], "rerank_score": 90, "match_reason": "Mislabeled"},
            {"candidate_id": c_da_untagged["id"], "rerank_score": 88, "match_reason": "Untagged DA"},
            {"candidate_id": c_en_clean["id"], "rerank_score": 86, "match_reason": "Clean EN"},
        ],
    )
    assert [x["id"] for x in get_recommendation_feed(db, "for_you", language="en")] == [c_en_clean["id"]]
    assert [x["id"] for x in get_recommendation_feed(db, "for_you", language="da")] == [c_da_untagged["id"]]

    hunt_m3 = create_hunt(db, name="Filter Hunt", description="Test", languages=["da", "en"])
    for cid in (c_fr_mislabeled["id"], c_da_untagged["id"], c_en_clean["id"]):
        upsert_hunt_match(
            db,
            hunt_id=hunt_m3["id"],
            candidate_id=cid,
            concept_score=85,
            taste_score=85,
            evidence_summary="ok",
            taste_match_reason="ok",
        )
    assert [x["id"] for x in get_hunt_feed(db, hunt_m3["id"], language="en")] == [c_en_clean["id"]]
    assert [x["id"] for x in get_hunt_feed(db, hunt_m3["id"], language="da")] == [c_da_untagged["id"]]


# ---------------------------------------------------------------------
# Goodreads Star Ratings (DB migration, CSV/WTR hydration, Enrichment & API)
# ---------------------------------------------------------------------


def test_goodreads_ratings_migration_csv_wtr_and_feeds(tmp_path, monkeypatch):
    import sqlite3
    from ordpresse.services.discovery.store import replace_or_upsert_recommendations, upsert_hunt_match

    # 1. Pre-existing legacy schema migrates cleanly on Database init
    legacy_cache = tmp_path / "legacy_cache.sqlite3"
    legacy_datasets = tmp_path / "legacy_datasets.sqlite3"
    conn = sqlite3.connect(str(legacy_cache))
    conn.executescript(
        """
        CREATE TABLE goodreads_want_to_read (
            goodreads_book_id TEXT PRIMARY KEY,
            work_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            author TEXT NOT NULL DEFAULT '',
            norm_key TEXT NOT NULL DEFAULT '',
            isbn13 TEXT NOT NULL DEFAULT '',
            isbn10 TEXT NOT NULL DEFAULT '',
            num_pages INTEGER NOT NULL DEFAULT 0,
            pub_year TEXT NOT NULL DEFAULT '',
            edition_format TEXT NOT NULL DEFAULT '',
            cover_url TEXT NOT NULL DEFAULT '',
            ratings_count INTEGER NOT NULL DEFAULT 0,
            review_id TEXT NOT NULL DEFAULT '',
            fetched_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE book_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goodreads_id TEXT UNIQUE,
            hardcover_id TEXT NOT NULL DEFAULT '',
            openlibrary_key TEXT NOT NULL DEFAULT '',
            isbn13 TEXT NOT NULL DEFAULT '',
            normalized_key TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            author TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT '',
            pages INTEGER NOT NULL DEFAULT 0,
            pub_year INTEGER,
            cover_url TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'cf',
            raw_context_json TEXT NOT NULL DEFAULT '{}',
            profile_json TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(ordpresse_config, "DATASETS_DB_PATH", legacy_datasets)
    monkeypatch.setattr(ordpresse_config, "CACHE_DB_PATH", legacy_cache)
    with Database(datasets_path=legacy_datasets, cache_path=legacy_cache) as mig_db:
        wtr_cols = {r[1] for r in mig_db.cache_conn.execute("PRAGMA table_info(goodreads_want_to_read)").fetchall()}
        cand_cols = {r[1] for r in mig_db.cache_conn.execute("PRAGMA table_info(book_candidates)").fetchall()}
        assert "avg_rating" in wtr_cols
        assert {"goodreads_rating", "goodreads_ratings_count", "goodreads_rating_checked_at"}.issubset(cand_cols)

    # 2. CSV import persists Average Rating to book_candidates + goodreads_want_to_read
    db = _make_isolated_db(tmp_path, monkeypatch)
    csv_text = (
        "Book Id,Title,Author,ISBN,ISBN13,My Rating,Average Rating,Number of Pages,Original Publication Year,Exclusive Shelf,My Review\n"
        '12345,"Project Hail Mary","Andy Weir","=""0593135202""","=""9780593135204""",0,4.51,496,2021,to-read,""\n'
        '67890,"The Martian","Andy Weir","","",5,4.42,384,2014,read,"Great"\n'
    )
    csv_res = import_goodreads_csv(db, csv_text)
    assert csv_res["status"] == "ok"
    wtr_rows = db.list_goodreads_want_to_read()
    assert wtr_rows[0]["avg_rating"] == 4.51

    tbr_cands = [c for c in list_book_candidates(db, source="tbr") if c["goodreads_id"] == "12345"]
    assert len(tbr_cands) == 1
    assert tbr_cands[0]["goodreads_rating"] == 4.51

    # 3. Feed zero-HTTP hydration from WTR index (for_you, tbr, hunt)
    db.replace_goodreads_want_to_read([{
        "goodreads_book_id": "99001",
        "title": "Dune",
        "author": "Frank Herbert",
        "isbn13": "9780441172719",
        "num_pages": 688,
        "ratings_count": 1500000,
        "avg_rating": 4.27,
    }])
    dune_cand = upsert_book_candidate(db, {
        "title": "Dune",
        "author": "Frank Herbert",
        "language": "en",
        "source": "cf",
    })
    replace_or_upsert_recommendations(db, "for_you", [
        {"candidate_id": dune_cand["id"], "rerank_score": 92, "match_reason": "Klassiker"},
    ])
    replace_or_upsert_recommendations(db, "tbr", [
        {"candidate_id": tbr_cands[0]["id"], "rerank_score": 90, "match_reason": "TBR top"},
    ])
    hunt = create_hunt(db, name="Sci-Fi", description="Hard sci-fi", languages=["en"])
    upsert_hunt_match(db, hunt_id=hunt["id"], candidate_id=dune_cand["id"], concept_score=90, taste_score=90)

    fy_items = get_recommendation_feed(db, "for_you")
    assert fy_items[0]["goodreads_rating"] == 4.27
    assert fy_items[0]["goodreads_ratings_count"] == 1500000
    assert fy_items[0]["goodreads_url"] == "https://www.goodreads.com/book/show/99001"
    assert fy_items[0]["goodreads_rating_checked"] is True

    tbr_items = get_recommendation_feed(db, "tbr")
    assert tbr_items[0]["goodreads_rating"] == 4.51
    assert tbr_items[0]["goodreads_url"] == "https://www.goodreads.com/book/show/12345"

    hunt_items = get_hunt_feed(db, hunt["id"])
    assert hunt_items[0]["goodreads_rating"] == 4.27
    assert hunt_items[0]["goodreads_url"] == "https://www.goodreads.com/book/show/99001"


def test_goodreads_rating_enrichment_matching_unique_backoff_and_api(tmp_path, monkeypatch):
    from ordpresse.services.discovery.enrichment import (
        enrich_candidates_goodreads_ratings,
        fetch_goodreads_rating_for_book,
        reset_goodreads_rating_backoff,
    )
    from ordpresse.services.discovery.store import get_book_candidate

    reset_goodreads_rating_backoff()
    db = _make_isolated_db(tmp_path, monkeypatch)

    c_direct = upsert_book_candidate(db, {"goodreads_id": "111222", "title": "Direct Book", "author": "Jane Doe", "source": "cf"})
    c_isbn = upsert_book_candidate(db, {"title": "ISBN Book", "author": "John Roe", "isbn13": "9780306406157", "source": "cf"})
    c_search = upsert_book_candidate(db, {"title": "The Craft", "author": "M. Builder", "source": "tbr"})
    # Candidate that collides on goodreads_id with c_direct -> must still save rating without IntegrityError
    c_dup = upsert_book_candidate(db, {"title": "Direct Book Alt", "author": "Jane Doe", "source": "cf"})
    c_miss = upsert_book_candidate(db, {"title": "Totally Nonexistent XYZ", "author": "Nobody Real", "source": "cf"})

    calls: list[str] = []

    def mock_gr(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "/book/show/111222" in url:
            return httpx.Response(200, text='<script type="application/ld+json">{"@type":"Book","name":"Direct Book","aggregateRating":{"ratingValue":4.12,"ratingCount":3200}}</script>')
        if "/search" in url and "9780306406157" in url:
            return httpx.Response(302, headers={"Location": "https://www.goodreads.com/book/show/333444-isbn-book"})
        if "/book/show/333444" in url:
            return httpx.Response(200, text='<script type="application/ld+json">{"@type":"Book","name":"ISBN Book","isbn":"9780306406157","aggregateRating":{"ratingValue":4.44,"ratingCount":8900}}</script>')
        if "/search" in url and "Craft" in url:
            return httpx.Response(
                200,
                text="""<table class="tableList">
                  <tr><td>
                    <a class="bookTitle" href="/book/show/555666-study-guide">The Craft Study Guide</a>
                    <a class="authorName">M. Builder</a>
                    <span class="minirating">1.50 avg rating — 50 ratings</span>
                  </td></tr>
                  <tr><td>
                    <a class="bookTitle" href="/book/show/555667-wrong-author">The Craft</a>
                    <a class="authorName">Other Person</a>
                    <span class="minirating">4.99 avg rating — 900000 ratings</span>
                  </td></tr>
                  <tr><td>
                    <a class="bookTitle" href="/book/show/555668-the-craft">The Craft</a>
                    <a class="authorName">M. Builder</a>
                    <span class="minirating">4.36 avg rating — 12,340 ratings</span>
                  </td></tr>
                </table>""",
            )
        if "/search" in url and "Direct+Book+Alt" in url:
            return httpx.Response(
                200,
                text="""<table class="tableList">
                  <tr><td>
                    <a class="bookTitle" href="/book/show/111222-direct">Direct Book Alt</a>
                    <a class="authorName">Jane Doe</a>
                    <span class="minirating">4.12 avg rating — 3,200 ratings</span>
                  </td></tr>
                </table>""",
            )
        if "/search" in url and "Nonexistent" in url:
            return httpx.Response(200, text='<table class="tableList"></table>')
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_gr)
    res = asyncio.run(enrich_candidates_goodreads_ratings(
        db,
        [c_direct["id"], c_isbn["id"], c_search["id"], c_dup["id"], c_miss["id"]],
        transport=transport,
    ))
    assert res["rate_limited"] is False
    assert res["fetched"] == 4
    assert res["ratings"][str(c_direct["id"])]["goodreads_rating"] == 4.12
    assert res["ratings"][str(c_isbn["id"])]["goodreads_rating"] == 4.44
    assert res["ratings"][str(c_search["id"])]["goodreads_rating"] == 4.36
    assert res["ratings"][str(c_search["id"])]["goodreads_ratings_count"] == 12340
    # UNIQUE collision handled safely: rating saved, goodreads_id NOT stolen
    assert res["ratings"][str(c_dup["id"])]["goodreads_rating"] == 4.12
    assert get_book_candidate(db, c_dup["id"])["goodreads_id"] == ""
    # Genuine miss is negatively cached
    assert res["ratings"][str(c_miss["id"])]["goodreads_rating"] is None
    assert res["ratings"][str(c_miss["id"])]["goodreads_rating_checked"] is True

    # Re-running within 7-day TTL makes ZERO HTTP calls
    calls.clear()
    res_cached = asyncio.run(enrich_candidates_goodreads_ratings(
        db,
        [c_direct["id"], c_miss["id"]],
        transport=transport,
    ))
    assert calls == []
    assert res_cached["fetched"] == 0
    assert res_cached["ratings"][str(c_direct["id"])]["goodreads_rating"] == 4.12

    # Bot challenge (HTTP 202) triggers rate_limited and does NOT negatively cache
    c_bot = upsert_book_candidate(db, {"goodreads_id": "999888", "title": "Bot Book", "author": "Bot Auth", "source": "cf"})
    bot_res = asyncio.run(enrich_candidates_goodreads_ratings(
        db,
        [c_bot["id"]],
        transport=httpx.MockTransport(lambda req: httpx.Response(202, text="challenge")),
    ))
    assert bot_res["rate_limited"] is True
    assert get_book_candidate(db, c_bot["id"])["goodreads_rating_checked_at"] == ""

    # API endpoint two-zone security & validation
    with TestClient(app) as client:
        assert client.post("/api/discovery/goodreads-ratings", json={"candidate_ids": [1]}, headers={"CF-Connecting-IP": "1.2.3.4"}).status_code == 404
        client.cookies.clear()
        assert client.post("/api/discovery/goodreads-ratings", json={"candidate_ids": [1]}).status_code == 401
        client.cookies.set("ordpresse_session", create_session_token(db))
        assert client.post("/api/discovery/goodreads-ratings", json={"candidate_ids": []}).status_code == 422
        assert client.post("/api/discovery/goodreads-ratings", json={"candidate_ids": [-5]}).status_code == 422
        assert client.post("/api/discovery/goodreads-ratings", json={"candidate_ids": list(range(1, 30))}).status_code == 422
        r_ok = client.post("/api/discovery/goodreads-ratings", json={"candidate_ids": [c_direct["id"]]})
        assert r_ok.status_code == 200
        assert r_ok.json()["ratings"][str(c_direct["id"])]["goodreads_rating"] == 4.12

    # Regression: transient HTTP 500 on fallback title+author search must NOT negatively cache
    c_trans = upsert_book_candidate(db, {"title": "Transient Book", "author": "Retry Author", "isbn13": "9780306406157", "source": "cf"})

    def mock_transient(request: httpx.Request) -> httpx.Response:
        if "9780306406157" in str(request.url):
            return httpx.Response(200, text='<table class="tableList"></table>')
        return httpx.Response(500, text="server error")

    tr_res = asyncio.run(enrich_candidates_goodreads_ratings(
        db, [c_trans["id"]], transport=httpx.MockTransport(mock_transient)
    ))
    assert tr_res["rate_limited"] is False
    assert tr_res["ratings"][str(c_trans["id"])]["goodreads_rating"] is None
    assert tr_res["ratings"][str(c_trans["id"])]["goodreads_rating_checked"] is False
    assert get_book_candidate(db, c_trans["id"])["goodreads_rating_checked_at"] == ""


def test_goodreads_rating_autocomplete_json_matching_and_no_false_backoff(tmp_path, monkeypatch):
    from ordpresse.services.discovery.enrichment import (
        enrich_candidates_goodreads_ratings,
        reset_goodreads_rating_backoff,
    )
    from ordpresse.services.discovery.store import get_book_candidate

    reset_goodreads_rating_backoff()
    db = _make_isolated_db(tmp_path, monkeypatch)

    c_isbn = upsert_book_candidate(db, {"title": "Project Hail Mary", "author": "Andy Weir", "isbn13": "9780593135204", "source": "tbr"})
    c_diac = upsert_book_candidate(db, {"title": "The Bridge on the Drina", "author": "Ivo Andric", "source": "cf"})
    c_series = upsert_book_candidate(db, {"title": "The Armor of Light (Kingsbridge, #4)", "author": "Ken Follett", "goodreads_id": "81067992", "source": "cf"})
    c_suffix = upsert_book_candidate(db, {"title": "The Thousand Autumns of Jacob de Zoet", "author": "David Mitchell", "source": "cf"})
    c_colon = upsert_book_candidate(db, {"title": "The master of Hestviken: The axe, The snake pit, In the wilderness, The son avenger", "author": "Sigrid Undset", "source": "cf"})
    c_miss_ac = upsert_book_candidate(db, {"title": "Unmatched Ghost Book", "author": "Ghost Author", "source": "cf"})
    c_all_202 = upsert_book_candidate(db, {"title": "All Blocked Book", "author": "Blocked Auth", "goodreads_id": "444555", "source": "cf"})

    def mock_ac(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/book/auto_complete" in url:
            q = (request.url.params.get("q") or "").strip()
            if q == "9780593135204":
                return httpx.Response(200, json=[{
                    "bookId": "54493401", "bookTitleBare": "Project Hail Mary", "title": "Project Hail Mary",
                    "avgRating": "4.51", "ratingsCount": 1993525, "numPages": 496, "author": {"name": "Andy Weir"},
                }])
            if q == "The Bridge on the Drina":
                return httpx.Response(200, json=[
                    {"bookId": "9793629", "bookTitleBare": "The Bridge on the Drina by Ivo Andrić Summary Study Guide", "title": "The Bridge on the Drina by Ivo Andrić Summary Study Guide", "avgRating": "4.61", "ratingsCount": 88, "author": {"name": "BookRags"}},
                    {"bookId": "3140", "bookTitleBare": "The Bridge on the Drina", "title": "The Bridge on the Drina", "avgRating": "4.33", "ratingsCount": 27311, "author": {"name": "Ivo Andrić"}},
                ])
            if q == "The Armor of Light":
                return httpx.Response(200, json=[
                    {"bookId": "248163188", "bookTitleBare": "Kingsbridge Series by Ken Follett 5 Books Collection Set", "title": "Kingsbridge Series by Ken Follett 5 Books Collection Set", "avgRating": "4.80", "ratingsCount": 500, "author": {"name": "Ken Follett"}},
                    {"bookId": "81067992", "bookTitleBare": "The Armor of Light", "title": "The Armor of Light (Kingsbridge, #4)", "avgRating": "4.22", "ratingsCount": 67073, "author": {"name": "Ken Follett"}},
                ])
            if q == "The Thousand Autumns of Jacob de Zoet":
                return httpx.Response(200, json=[
                    {"bookId": "24823425", "bookTitleBare": "Summary & Study Guide The Thousand Autumns of Jacob de Zoet by David Mitchell", "title": "Summary & Study Guide The Thousand Autumns of Jacob de Zoet by David Mitchell", "avgRating": "3.58", "ratingsCount": 12, "author": {"name": "BookRags"}},
                    {"bookId": "160000968", "bookTitleBare": "The Thousand Autumns of Jacob de Zoet by David Mitchell (17-Mar-2011) Paperback", "title": "The Thousand Autumns of Jacob de Zoet by David Mitchell (17-Mar-2011) Paperback", "avgRating": "4.03", "ratingsCount": 69373, "author": {"name": "David  Mitchell"}},
                ])
            if q == "The master of Hestviken":
                return httpx.Response(200, json=[{
                    "bookId": "50501", "bookTitleBare": "The Master of Hestviken", "title": "The Master of Hestviken",
                    "avgRating": "4.15", "ratingsCount": 1400, "author": {"name": "Sigrid Undset"},
                }])
            if q.startswith("Unmatched Ghost Book"):
                return httpx.Response(200, json=[])
            if q.startswith("All Blocked Book"):
                return httpx.Response(202, text="")
            return httpx.Response(200, json=[])
        # HTML routes return AWS WAF HTTP 202 (just like production!)
        return httpx.Response(202, text="")

    transport = httpx.MockTransport(mock_ac)
    res = asyncio.run(enrich_candidates_goodreads_ratings(
        db,
        [c_isbn["id"], c_diac["id"], c_series["id"], c_suffix["id"], c_colon["id"], c_miss_ac["id"]],
        transport=transport,
    ))
    assert res["rate_limited"] is False
    assert res["fetched"] == 5
    assert res["ratings"][str(c_isbn["id"])]["goodreads_rating"] == 4.51
    assert res["ratings"][str(c_diac["id"])]["goodreads_rating"] == 4.33
    assert res["ratings"][str(c_diac["id"])]["goodreads_id"] == "3140"
    assert res["ratings"][str(c_series["id"])]["goodreads_rating"] == 4.22
    assert res["ratings"][str(c_series["id"])]["goodreads_id"] == "81067992"
    assert res["ratings"][str(c_suffix["id"])]["goodreads_rating"] == 4.03
    assert res["ratings"][str(c_colon["id"])]["goodreads_rating"] == 4.15
    assert res["ratings"][str(c_miss_ac["id"])]["goodreads_rating"] is None
    assert res["ratings"][str(c_miss_ac["id"])]["goodreads_rating_checked"] is True

    # When auto_complete AND HTML both return HTTP 202, rate_limited IS True and not negatively cached
    res_blk = asyncio.run(enrich_candidates_goodreads_ratings(db, [c_all_202["id"]], transport=transport))
    assert res_blk["rate_limited"] is True
    assert get_book_candidate(db, c_all_202["id"])["goodreads_rating_checked_at"] == ""
