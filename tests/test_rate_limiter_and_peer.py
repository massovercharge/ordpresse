"""Unit & integration tests for rate limiter, peer bookmarklet submit, and queue skipping."""

import asyncio
import time
import pytest
from fastapi.testclient import TestClient

from ordpresse.db import Database
from ordpresse.sources.rate_limiter import ScrapeCoordinator, coordinator
from ordpresse.web.app import app


@pytest.mark.anyio
async def test_token_bucket_burst_and_rate_limit():
    """Verify ScrapeCoordinator allows immediate burst up to capacity, then enforces waiting."""
    coord = ScrapeCoordinator()
    coord.burst_capacity = 3
    coord.tokens = 3.0
    coord.refill_interval = 100.0  # Long interval to test depletion

    build_id = "test_burst_b"
    words = ["word1", "word2", "word3", "word4"]
    coord.register_build(build_id, words)

    # 3 tokens available -> first 3 must succeed immediately
    assert await coord.acquire_token_or_peer_resolve(build_id, "word1") is True
    assert await coord.acquire_token_or_peer_resolve(build_id, "word2") is True
    assert await coord.acquire_token_or_peer_resolve(build_id, "word3") is True

    # 4th acquisition: tokens depleted (< 1.0)
    assert coord.tokens < 1.0

    waited = False

    def on_wait(wait_s: float, pending: int):
        nonlocal waited
        waited = True
        assert wait_s > 0
        assert pending >= 1
        # Refill token so test finishes promptly
        coord.tokens = 1.0

    success = await coord.acquire_token_or_peer_resolve(build_id, "word4", on_wait_callback=on_wait)
    assert waited is True
    assert success is True
    coord.unregister_build(build_id)


@pytest.mark.anyio
async def test_peer_cache_submit_wakes_waiting_build():
    """Verify POST /api/cache/submit stores cleaned HTML, updates missing words, and wakes waiting build."""
    client = TestClient(app)
    build_id = "test_peer_b"
    word = "uefterrettelig"

    coordinator.register_build(build_id, [word])
    coordinator.tokens = 0.0
    coordinator.last_refill = time.monotonic()
    coordinator.refill_interval = 1000.0

    sample_ods_html = """
    <div class="artikel">
        <span class="match">uefterrettelig</span>
        <span class="tekstmedium">adj.</span>
        <div class="betydning">
            upålidelig, utilregnelig; som man ikke kan stole paa.
        </div>
    </div>
    """

    start_time = time.monotonic()

    # Start waiting task
    task = asyncio.create_task(
        coordinator.acquire_token_or_peer_resolve(build_id, word)
    )

    # Allow task to enter wait loop
    await asyncio.sleep(0.05)

    # Concurrently submit via API
    resp = client.post(
        "/api/cache/submit",
        json={"word": word, "html": sample_ods_html, "build_id": build_id},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["word"] == word
    assert data["remaining"] == 0

    # Wait for task to wake up
    result = await asyncio.wait_for(task, timeout=0.5)
    elapsed = time.monotonic() - start_time

    # a) Verify definition stored in cache.sqlite3
    db = Database()
    cached = db.get_cached_definition(word)
    assert cached is not None
    assert "upålidelig" in cached["html_content"]

    # b) Verify missing-words drops word
    get_res = client.get(f"/api/build/{build_id}/missing-words")
    assert get_res.status_code == 200
    missing_data = get_res.json()
    assert missing_data["missing_count"] == 0
    assert word not in missing_data["words"]

    # Also test job alias
    job_alias_res = client.get(f"/api/jobs/{build_id}/missing-words")
    assert job_alias_res.status_code == 200
    assert job_alias_res.json()["missing_count"] == 0

    # c) Task woke up quickly and returned False (0 server tokens spent)
    assert elapsed < 0.3
    assert result is False

    coordinator.unregister_build(build_id)


@pytest.mark.anyio
async def test_skip_queue_endpoint():
    """Verify POST /api/build/{build_id}/skip-queue sets flag and immediately releases waiting task."""
    client = TestClient(app)
    build_id = "test_skip_b"
    word = "sjaeldentord"

    coordinator.register_build(build_id, [word])
    coordinator.tokens = 0.0
    coordinator.last_refill = time.monotonic()
    coordinator.refill_interval = 1000.0

    task = asyncio.create_task(
        coordinator.acquire_token_or_peer_resolve(build_id, word)
    )

    await asyncio.sleep(0.05)

    resp = client.post(f"/api/build/{build_id}/skip-queue")
    assert resp.status_code == 200
    assert resp.json()["status"] == "skipping"

    result = await asyncio.wait_for(task, timeout=0.5)
    assert result is False
    assert coordinator.should_skip_remaining(build_id) is True

    coordinator.unregister_build(build_id)


def test_cors_preflight_and_headers():
    """Verify CORS headers are present for ordnet.dk cross-origin requests."""
    client = TestClient(app)
    resp = client.options(
        "/api/cache/submit",
        headers={
            "Origin": "https://ordnet.dk",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "https://ordnet.dk"


@pytest.mark.anyio
async def test_bookmarklet_mode_does_not_consume_tokens():
    """Verify that in bookmarklet mode the server does not consume scrape tokens and waits for peer/mode change."""
    coord = ScrapeCoordinator()
    coord.burst_capacity = 5
    coord.tokens = 5.0
    build_id = "test_bmark_mode_b"
    word = "pauseord"

    coord.register_build(build_id, [word], initial_mode="bookmarklet")

    task = asyncio.create_task(
        coord.acquire_token_or_peer_resolve(build_id, word)
    )

    # Let task run into bookmarklet wait loop
    await asyncio.sleep(0.05)

    # Tokens must remain completely untouched!
    assert coord.tokens == 5.0

    # Switch mode to server
    coord.set_build_mode(build_id, "server")

    # Now task should acquire 1 token and return True
    result = await asyncio.wait_for(task, timeout=0.5)
    assert result is True
    assert coord.tokens == 4.0

    coord.unregister_build(build_id)


def test_start_server_scrape_endpoint():
    """Verify POST /api/build/{build_id}/start-server-scrape switches mode to server."""
    client = TestClient(app)
    build_id = "test_switch_b"
    coordinator.register_build(build_id, ["testord"], initial_mode="bookmarklet")

    resp = client.post(f"/api/build/{build_id}/start-server-scrape")
    assert resp.status_code == 200
    assert resp.json()["status"] == "server_scraping"
    assert coordinator.get_build_mode(build_id) == "server"

    coordinator.unregister_build(build_id)


def test_missing_words_endpoint_with_limit():
    """Verify GET /api/build/{build_id}/missing-words honors limit parameter."""
    client = TestClient(app)
    build_id = "test_limit_b"
    words = [f"word_{i}" for i in range(50)]
    coordinator.register_build(build_id, words)

    resp_all = client.get(f"/api/build/{build_id}/missing-words")
    assert resp_all.status_code == 200
    assert resp_all.json()["missing_count"] == 50
    assert resp_all.json()["total_pending"] == 50

    resp_10 = client.get(f"/api/build/{build_id}/missing-words?limit=10")
    assert resp_10.status_code == 200
    assert resp_10.json()["missing_count"] == 10
    assert resp_10.json()["total_pending"] == 50
    assert len(resp_10.json()["words"]) == 10
    assert resp_10.json()["words"] == words[:10]

    coordinator.unregister_build(build_id)

def test_missing_words_endpoint_top_500():
    """Verify GET /api/build/{build_id}/missing-words correctly returns 500 words when requested."""
    client = TestClient(app)
    build_id = "test_500_build"
    words = [f"testword_{i}" for i in range(750)]
    coordinator.register_build(build_id, words)

    resp = client.get(f"/api/build/{build_id}/missing-words?limit=500")
    assert resp.status_code == 200
    data = resp.json()
    assert data["missing_count"] == 500
    assert data["total_pending"] == 750
    assert len(data["words"]) == 500
    assert data["words"][0] == "testword_0"
    assert data["words"][499] == "testword_499"

    coordinator.unregister_build(build_id)

def test_worker_js_contains_progressive_pacing_and_429_backoff():
    """Verify /static/worker.js contains progressive jitter, pacing and HTTP 429 backoff handling."""
    client = TestClient(app)
    resp = client.get("/static/worker.js")
    assert resp.status_code == 200
    js = resp.text
    # 429 detection and cool-down
    assert "r.status === 429" in js
    assert "20000" in js  # 20 second cool-down
    assert "i--" in js    # retry word
    # Progressive pacing & jitter
    assert "baseDelay" in js
    assert "jitterRange" in js
    assert "progressiveExtra" in js
    assert "skip-queue" in js

def test_index_html_contains_updated_batch_chip_timings():
    """Verify index.html contains updated chip timing estimates and worker.js loader bookmarklet."""
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert "(~40s)" in html
    assert "(~2½m)" in html
    assert "(~7m)" in html
    assert "(~20m)" in html
    # Bookmarklet is a tiny loader of /static/worker.js (wired in /static/js/build.js)
    build_js = client.get("/static/js/build.js")
    assert build_js.status_code == 200
    assert "/static/worker.js" in build_js.text

def test_missing_words_endpoint_all_exceeds_1000():
    """Verify that choosing 'all' (limit=None) returns all words even when exceeding 1000."""
    client = TestClient(app)
    build_id = "test_large_all_build"
    words = [f"word_{i}" for i in range(1600)]
    coordinator.register_build(build_id, words)

    # Test with no limit (Alle)
    resp_all = client.get(f"/api/build/{build_id}/missing-words")
    assert resp_all.status_code == 200
    data_all = resp_all.json()
    assert data_all["missing_count"] == 1600
    assert data_all["total_pending"] == 1600
    assert len(data_all["words"]) == 1600

    # Test with limit=1000
    resp_1000 = client.get(f"/api/build/{build_id}/missing-words?limit=1000")
    assert resp_1000.status_code == 200
    data_1000 = resp_1000.json()
    assert data_1000["missing_count"] == 1000
    assert data_1000["total_pending"] == 1600
    assert len(data_1000["words"]) == 1000

    coordinator.unregister_build(build_id)


def test_save_cached_definition_alias_and_pipeline_server_scrape(tmp_path, monkeypatch):
    """Verify Database.save_cached_definition alias works and pipeline server scrape saves DDO without error."""
    from pathlib import Path
    from ordpresse.pipeline import Pipeline
    from ordpresse.sources.ddo_scraper import DDOScraper

    db_path = tmp_path / "cache.sqlite3"
    db = Database(cache_path=db_path)

    # 1. Direct alias check
    assert hasattr(db, "save_cached_definition")
    db.save_cached_definition(
        word="testord",
        headword="testord",
        html_content="<p>test definition</p>",
        synonyms=["testordet"],
        source="ddo",
    )
    cached = db.get_cached("testord")
    assert cached is not None
    assert cached["headword"] == "testord"
    assert cached["source"] == "ddo"
    assert "testordet" in cached["synonyms"]

    # 2. Pipeline server scrape with DDO mock
    from ordpresse.models import CanonicalEntry
    output_dir = tmp_path / "out"
    pipeline = Pipeline(db=db, output_dir=output_dir, bookname="Test Server Scrape")

    fake_ddo = {
        "headword": "cleare",
        "html_content": "<div class='canonical-entry'><ol><li>at afklare</li></ol></div>",
        "synonyms": ["cleare", "clearede"],
        "definitions": ["at afklare eller gøre klar"],
        "source": "ddo",
    }
    monkeypatch.setattr(DDOScraper, "scrape_ddo", lambda self, w: fake_ddo)
    coordinator.tokens = 10.0
    coordinator.refill_interval = 0.01

    # Inject an empty skeleton into NORDIC_1800S_ENTRIES so cleare is classified as Priority 1 with target="ddo"
    from ordpresse.sources.nordic_1800s import NORDIC_1800S_ENTRIES
    monkeypatch.setitem(
        NORDIC_1800S_ENTRIES,
        "cleare",
        CanonicalEntry(
            headword="cleare",
            pos="vb.",
            inflections={"cleare"},
            summary_hook="",
            modern_senses=[],
            historical_senses=[],
        ),
    )

    res = pipeline.run(
        custom_words=["cleare", "uforløst_testord_123"],
        include_seeds=True,
        full_dictionary=False,
        allow_network=True,
        scrape_mode="server",
    )
    assert res.entry_count >= 1
    cached_cleare = db.get_cached("cleare")
    assert cached_cleare is not None
    assert cached_cleare["headword"] == "cleare"
    assert cached_cleare["source"] == "ddo"
