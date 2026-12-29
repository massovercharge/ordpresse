"""Regression tests for Review #5 test isolation guarantees."""

from pathlib import Path

import ordpresse.config as cfg
from ordpresse.db import Database
from ordpresse.web import lookup_service
from ordpresse.web.state import book_job_queue, goodreads_service, mirror_prober


def test_lookup_service_output_dir_is_isolated():
    repo_live_output = (Path(__file__).resolve().parent.parent / "data" / "output").resolve()
    assert lookup_service.OUTPUT_DIR.resolve() == cfg.OUTPUT_DIR.resolve()
    assert lookup_service.OUTPUT_DIR.resolve() != repo_live_output


def test_web_singletons_have_no_pinned_methods_in_dict():
    assert "search_books" not in mirror_prober.__dict__
    assert "resolve_download_ticket" not in mirror_prober.__dict__
    assert "enqueue_download" not in book_job_queue.__dict__
    assert "list_jobs" not in book_job_queue.__dict__
    assert "add_to_want_to_read" not in goodreads_service.__dict__
    assert "sync_reading_event" not in goodreads_service.__dict__


def test_per_function_db_isolation_first():
    with Database() as db:
        db.save_downloaded_book(
            md5="f" * 32,
            title="Leaked Between Tests",
            author="Ghost Author",
            filename="leaked.epub",
            size_bytes=123,
            format="epub",
        )
        assert len(db.list_downloaded_books()) == 1


def test_per_function_db_isolation_second():
    with Database() as db:
        assert db.list_downloaded_books() == []
