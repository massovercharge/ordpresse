"""Lyn-Henter (bookmarklet on ordnet.dk) authenticates with a per-build token, not a session cookie."""

import pytest
from starlette.testclient import TestClient

from ordpresse.sources.rate_limiter import coordinator
from ordpresse.web.app import app
from ordpresse.web.state import ACTIVE_BUILDS, BuildJob


@pytest.fixture
def active_build():
    job = BuildJob(build_id="tok_test_build")
    ACTIVE_BUILDS[job.build_id] = job
    coordinator.register_build(job.build_id, ["bræddeskur"], initial_mode="bookmarklet")
    yield job
    coordinator.unregister_build(job.build_id)
    ACTIVE_BUILDS.pop(job.build_id, None)


def _anon_client():
    c = TestClient(app)
    c.cookies.clear()
    return c


def test_worker_token_is_random_per_build():
    a, b = BuildJob(build_id="a"), BuildJob(build_id="b")
    assert a.worker_token and b.worker_token and a.worker_token != b.worker_token


def test_missing_words_requires_valid_token_without_cookie(active_build):
    c = _anon_client()
    url = f"/api/build/{active_build.build_id}/missing-words"
    assert c.get(url).status_code == 401
    assert c.get(url, headers={"X-Ordpresse-Token": "forkert"}).status_code == 401
    ok = c.get(url, headers={"X-Ordpresse-Token": active_build.worker_token})
    assert ok.status_code == 200
    assert "bræddeskur" in ok.json()["words"]


def test_token_only_unlocks_bookmarklet_endpoints(active_build):
    c = _anon_client()
    h = {"X-Ordpresse-Token": active_build.worker_token}
    assert c.get("/api/stats", headers=h).status_code == 401
    assert c.get("/api/v1/keys", headers=h).status_code == 401
    # token of one build must not unlock another build's endpoints
    assert c.get("/api/build/andet_build/missing-words", headers=h).status_code == 401


def test_cache_submit_and_skip_queue_accept_token(active_build):
    c = _anon_client()
    h = {"X-Ordpresse-Token": active_build.worker_token}
    empty = "<html><body>Intet</body></html>"
    body = {"word": "bræddeskur", "html": empty, "build_id": active_build.build_id, "final": False}
    assert c.post("/api/cache/submit", json=body).status_code == 401
    r = c.post("/api/cache/submit", json=body, headers=h)
    assert r.status_code == 200 and r.json()["found"] is False
    assert c.post(f"/api/build/{active_build.build_id}/skip-queue", headers=h).status_code == 200
