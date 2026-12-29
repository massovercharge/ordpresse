"""Pytest configuration and test isolation for Den Danske Ordpresse."""

import os
from pathlib import Path
import pytest
from starlette.testclient import TestClient

import ordpresse.config as cfg
import ordpresse.db as db_mod

_ORIG_DATASETS_DB_PATH = cfg.DATASETS_DB_PATH


def _reset_web_singletons() -> None:
    """Reset shared in-memory web singletons and close cached default DB handles."""
    from ordpresse.web.state import (
        ACTIVE_BUILDS,
        book_job_queue,
        crosspoint_service,
        goodreads_service,
        hardcover_sync_service,
        metadata_enricher,
        mirror_prober,
    )

    for svc in (goodreads_service, crosspoint_service, hardcover_sync_service):
        default_db = getattr(svc, "_default_db", None)
        if default_db is not None:
            try:
                default_db.close()
            except Exception:
                pass
            svc._default_db = None
    goodreads_service.last_shelf_warning = ""
    hardcover_sync_service.reset_cache()

    ACTIVE_BUILDS.clear()
    book_job_queue._jobs.clear()
    book_job_queue._custom_runners.clear()

    mirror_prober._cache = None
    mirror_prober._last_updated = 0.0
    mirror_prober._search_cache.clear()
    mirror_prober._backoff_until.clear()
    mirror_prober._fail_counts.clear()
    mirror_prober._direct_downloads.clear()

    metadata_enricher._gb_rate_limited_until = 0.0

    import ordpresse.web.lookup_service as lookup_service
    from ordpresse.web.app import coordinator

    lookup_service._LAST_EXTERNAL_CALL_TIME = 0.0

    coordinator.missing_by_build.clear()
    coordinator.missing_items_by_build.clear()
    coordinator.build_modes.clear()
    coordinator.skip_remaining_flags.clear()
    coordinator.resolved_words.clear()
    coordinator.resolved_order.clear()
    coordinator.mode_events.clear()
    coordinator.word_resolved_events.clear()
    coordinator._rr_queue.clear()


@pytest.fixture(scope="function", autouse=True)
def isolate_test_data_dir(tmp_path):
    """Redirect mutable test state (cache.sqlite3, books, plugin_cache, output) to a fresh temp directory per test."""
    tmp_data = tmp_path / "ordpresse_test_data"
    for sub in ("output", "books", "books/articles", "plugin_cache"):
        (tmp_data / sub).mkdir(parents=True, exist_ok=True)

    orig_env = os.environ.get("ORDPRESSE_DATA_DIR")
    orig_data_dir = cfg.DATA_DIR
    orig_cache_db = cfg.CACHE_DB_PATH
    orig_datasets_db = cfg.DATASETS_DB_PATH
    orig_output_dir = cfg.OUTPUT_DIR

    # Keep read-only access to existing datasets.sqlite3 if present in workspace data/
    datasets_path = _ORIG_DATASETS_DB_PATH if _ORIG_DATASETS_DB_PATH.exists() else (tmp_data / "datasets.sqlite3")
    cache_path = tmp_data / "cache.sqlite3"
    output_dir = tmp_data / "output"

    os.environ["ORDPRESSE_DATA_DIR"] = str(tmp_data)
    cfg.DATA_DIR = tmp_data
    cfg.CACHE_DB_PATH = cache_path
    cfg.DATASETS_DB_PATH = datasets_path
    cfg.OUTPUT_DIR = output_dir

    # Also update modules that imported CACHE_DB_PATH / OUTPUT_DIR by value
    import ordpresse.web.lookup_service as lookup_service
    import ordpresse.web.routers.build as build_router
    import ordpresse.web.routers.pages as pages_router
    import ordpresse.web.routers.preview as preview_router

    orig_pages_cache = pages_router.CACHE_DB_PATH
    orig_pages_datasets = pages_router.DATASETS_DB_PATH
    orig_build_output = build_router.OUTPUT_DIR
    orig_preview_output = preview_router.OUTPUT_DIR
    orig_lookup_output = lookup_service.OUTPUT_DIR

    pages_router.CACHE_DB_PATH = cache_path
    pages_router.DATASETS_DB_PATH = datasets_path
    build_router.OUTPUT_DIR = output_dir
    preview_router.OUTPUT_DIR = output_dir
    lookup_service.OUTPUT_DIR = output_dir

    db_mod._INITIALIZED_CACHE_PATHS.discard(str(cache_path.resolve()))
    _reset_web_singletons()

    try:
        yield tmp_data
    finally:
        _reset_web_singletons()
        db_mod._INITIALIZED_CACHE_PATHS.discard(str(cache_path.resolve()))
        if orig_env is None:
            os.environ.pop("ORDPRESSE_DATA_DIR", None)
        else:
            os.environ["ORDPRESSE_DATA_DIR"] = orig_env
        cfg.DATA_DIR = orig_data_dir
        cfg.CACHE_DB_PATH = orig_cache_db
        cfg.DATASETS_DB_PATH = orig_datasets_db
        cfg.OUTPUT_DIR = orig_output_dir
        pages_router.CACHE_DB_PATH = orig_pages_cache
        pages_router.DATASETS_DB_PATH = orig_pages_datasets
        build_router.OUTPUT_DIR = orig_build_output
        preview_router.OUTPUT_DIR = orig_preview_output
        lookup_service.OUTPUT_DIR = orig_lookup_output


@pytest.fixture(autouse=True)
def reset_auth_rate_limits():
    """Reset sliding-window auth rate limiters between test functions."""
    from ordpresse.web.auth import reset_rate_limits
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture(autouse=True)
def auto_auth_for_legacy_tests(request, monkeypatch):
    """
    Ensure existing V9 tests (test_api, test_rate_limiter_and_peer, etc.)
    remain green by default by attaching an authenticated LAN session cookie.
    New V10.2 security tests in test_koreader_online are excluded so they test
    unauthenticated requests and login flows authentically.
    """
    if (
        "test_koreader_online" in request.node.nodeid
        or "test_opds_and_books" in request.node.nodeid
        or "test_plugin_store_v2" in request.node.nodeid
        or "test_store_v160" in request.node.nodeid
        or "test_lua_vm_v160" in request.node.nodeid
        or "test_goodreads_and_crosspoint_sync" in request.node.nodeid
        or "test_security_phase1" in request.node.nodeid
        or "test_security_review2" in request.node.nodeid
    ):
        return

    from ordpresse.web.auth import create_session_token

    orig_init = TestClient.__init__

    def patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.cookies.set("ordpresse_session", create_session_token())

    monkeypatch.setattr(TestClient, "__init__", patched_init)


@pytest.fixture
def client():
    """Unauthenticated client for testing endpoints."""
    from ordpresse.web.app import app
    return TestClient(app)


@pytest.fixture
def auth_client():
    """Authenticated client with valid LAN admin session cookie."""
    from ordpresse.web.app import app
    from ordpresse.web.auth import create_session_token
    c = TestClient(app)
    c.cookies.set("ordpresse_session", create_session_token())
    return c

