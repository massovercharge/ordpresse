"""Regression tests for Review #3: mirror_prober, book_jobs, and epub_laundry."""

import asyncio
import io
from types import SimpleNamespace
import urllib.parse
import zipfile

from bs4 import BeautifulSoup
import httpx
from PIL import Image
import pytest

from ordpresse.db import Database
from ordpresse.net_security import SSRFError
from ordpresse.services import book_jobs as book_jobs_mod
from ordpresse.services import mirror_prober as mirror_prober_mod
from ordpresse.services.discovery.store import (
    list_auto_fetch_history,
    record_auto_fetch_attempt,
    upsert_book_candidate,
)
from ordpresse.services.epub_laundry import (
    DefaultHistoricalDictionaryService,
    EpubLaundryService,
    LaundryOptions,
    MAX_RAW_EPUB_BYTES,
)
from ordpresse.services.opds_service import get_books_dir


# ---------------------------------------------------------------------
# mirror_prober.py
# ---------------------------------------------------------------------


def test_mirror_prober_fetch_bounded_blocks_ssrf_redirect():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "mirror.example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:18088/api/stats"})
        return httpx.Response(200, text="internal secret")

    prober = mirror_prober_mod.MirrorProberService()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
        ) as client:
            return await prober._extract_libgen_get_url(
                client, "https://mirror.example.com/ads.php?md5=" + ("a" * 32)
            )

    assert asyncio.run(_run()) is None

    async def _run_bounded():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
        ) as client:
            # _fetch_bounded is called via safe_httpx_get / safe_httpx_open_stream
            return await prober._fetch_bounded(client, "https://mirror.example.com/search?q=test")

    # Force mock path without DNS so SSRF redirect check itself runs in sandbox
    orig_get = mirror_prober_mod._REAL_HTTPX_GET
    try:
        mirror_prober_mod._REAL_HTTPX_GET = object()
        with pytest.raises(SSRFError):
            asyncio.run(_run_bounded())
    finally:
        mirror_prober_mod._REAL_HTTPX_GET = orig_get


def test_search_libgen_zero_hits_returns_empty_and_stops_at_first_healthy_mirror(monkeypatch):
    prober = mirror_prober_mod.MirrorProberService(ttl_seconds=3600)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [
                {"url": "https://libgen1.example", "latency_ms": 10, "healthy": True},
                {"url": "https://libgen2.example", "latency_ms": 20, "healthy": True},
                {"url": "https://libgen3.example", "latency_ms": 30, "healthy": True},
            ],
        },
        "flat_mirrors": {
            "libgen": [
                "https://libgen1.example",
                "https://libgen2.example",
                "https://libgen3.example",
            ],
        },
    }
    prober._last_updated = 9999999999
    hosts_called: set[str] = set()

    async def mock_get(self, url: str, **kwargs):
        host = urllib.parse.urlsplit(url).hostname or ""
        hosts_called.add(host)
        return httpx.Response(200, text="<html><body><table id='tablelibgen'></table></body></html>")

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    res = asyncio.run(prober.search_books("meget sjælden dansk bog", sources=["libgen"]))
    assert res["count"] == 0
    assert res["source_status"]["libgen"] == "empty"
    assert hosts_called == {"libgen1.example"}


def test_search_books_does_not_cache_partial_source_failure(monkeypatch):
    prober = mirror_prober_mod.MirrorProberService(ttl_seconds=3600)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {
            "libgen": [{"url": "https://libgen.li", "latency_ms": 10, "healthy": True}],
            "archive": [{"url": "https://archive.org", "latency_ms": 20, "healthy": True}],
        },
        "flat_mirrors": {
            "libgen": ["https://libgen.li"],
            "archive": ["https://archive.org"],
        },
    }
    prober._last_updated = 9999999999
    libgen_online = False

    async def mock_get(self, url: str, **kwargs):
        if "libgen.li" in url:
            if not libgen_online:
                return httpx.Response(503, text="down")
            return httpx.Response(
                200,
                text="""<table id="tablelibgen"><tr>
                  <td><a href="edition.php?id=1">Moby Dick</a></td>
                  <td>Herman Melville</td><td>Pub</td><td>1851</td><td>English</td><td>500</td><td>1 MB</td><td>epub</td>
                  <td><a href="ads.php?md5=11111111111111111111111111111111">get</a></td>
                </tr></table>""",
            )
        if "archive.org" in url:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "docs": [
                            {
                                "identifier": "moby-dick-ia",
                                "title": "Moby Dick",
                                "creator": "Herman Melville",
                                "language": "eng",
                                "format": ["EPUB"],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    first = asyncio.run(prober.search_books("Moby Dick", sources=["libgen", "archive"]))
    assert first["source_status"]["libgen"] == "error"
    assert first["source_status"]["archive"] == "ok"
    assert first["count"] == 1
    assert len(prober._search_cache) == 0

    libgen_online = True
    second = asyncio.run(prober.search_books("Moby Dick", sources=["libgen", "archive"]))
    assert second["source_status"]["libgen"] == "ok"
    assert second["source_status"]["archive"] == "ok"
    assert second["count"] == 2
    assert len(prober._search_cache) == 1


def test_gutenberg_batch_registers_direct_downloads_with_single_db_open(monkeypatch):
    prober = mirror_prober_mod.MirrorProberService(ttl_seconds=3600)
    prober._cache = {
        "status": "ok",
        "updated_at": 9999999999,
        "ttl_seconds": 3600,
        "sources": {"gutenberg": [{"url": "https://gutendex.com", "latency_ms": 10, "healthy": True}]},
        "flat_mirrors": {"gutenberg": ["https://gutendex.com"]},
    }
    prober._last_updated = 9999999999

    items = [
        {
            "id": 100 + i,
            "title": f"Classic Book {i}",
            "authors": [{"name": "Author Name"}],
            "languages": ["en"],
            "formats": {"application/epub+zip": f"https://www.gutenberg.org/ebooks/{100 + i}.epub3.images"},
        }
        for i in range(6)
    ]

    async def mock_get(self, url: str, **kwargs):
        return httpx.Response(200, json={"results": items})

    monkeypatch.setattr(httpx.AsyncClient, "get", mock_get)

    import ordpresse.db as db_mod

    orig_db_cls = db_mod.Database
    db_opens = 0

    class CountingDB(orig_db_cls):
        def __init__(self, *args, **kwargs):
            nonlocal db_opens
            db_opens += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(db_mod, "Database", CountingDB)

    first = asyncio.run(prober.search_books("Classic Book", sources=["gutenberg"]))
    assert first["count"] == 6
    assert db_opens == 1

    # Second search is served from search cache and hits memory LRU: 0 DB opens!
    second = asyncio.run(prober.search_books("Classic Book", sources=["gutenberg"]))
    assert second["count"] == 6
    assert db_opens == 1


# ---------------------------------------------------------------------
# book_jobs.py
# ---------------------------------------------------------------------


def test_cancel_queued_download_updates_auto_fetch_status():
    queue = book_jobs_mod.BookJobQueueService(
        mirror_prober=None, laundry_service=None, fxl_converter=None
    )
    job = book_jobs_mod.BookJob(
        id="afjob1234567",
        job_type="download",
        md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        title="Testbog",
        author="Testforfatter",
        target_format="epub",
        status="queued",
    )
    queue._jobs[job.id] = job
    with Database() as db:
        cand = upsert_book_candidate(db, {"title": "Testbog", "author": "Testforfatter"})
        record_auto_fetch_attempt(
            db,
            candidate_id=int(cand["id"]),
            normalized_key=db.normalize_book_key("Testbog", "Testforfatter"),
            feed_source="for_you",
            score=90.0,
            status="queued",
            job_id=job.id,
        )

    assert queue.remove_or_cancel_job(job.id) is True

    with Database() as db:
        rows = list_auto_fetch_history(db, limit=20)
    match = next(r for r in rows if r.get("job_id") == job.id)
    assert match["status"] == "failed"
    assert "Annulleret" in str(match.get("note") or "")


def test_run_convert_job_refetch_rejects_truncated_pk_zip_without_overwriting():
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)
    md5 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    src_path = books_dir / "valid_original.epub"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
    valid_bytes = buf.getvalue()
    src_path.write_bytes(valid_bytes)

    with Database() as db:
        db.save_downloaded_book(
            md5=md5,
            title="Valid Original",
            author="Tester",
            filename=src_path.name,
            size_bytes=len(valid_bytes),
            format="epub",
        )

    queue = book_jobs_mod.BookJobQueueService(
        mirror_prober=None, laundry_service=None, fxl_converter=None
    )

    async def fake_truncated_stream(*args, **kwargs):
        return b"PK\x03\x04" + b"truncated_garbage" * 200

    queue._stream_download_from_mirror = fake_truncated_stream
    job = book_jobs_mod.BookJob(
        id="convref12345",
        job_type="convert",
        md5=md5,
        title="Valid Original",
        author="Tester",
        target_format="pdf",
        refetch_source=True,
    )

    with pytest.raises(ValueError, match="beskadiget|afbrudt"):
        asyncio.run(queue._run_convert_job(job))

    assert src_path.read_bytes() == valid_bytes


# ---------------------------------------------------------------------
# epub_laundry.py
# ---------------------------------------------------------------------


def test_max_raw_epub_bytes_matches_100mb_upload_limit():
    assert MAX_RAW_EPUB_BYTES == 100 * 1024 * 1024


def test_default_dictionary_service_holds_no_persistent_db():
    svc = DefaultHistoricalDictionaryService()
    assert svc._db is None
    _ = svc.lookup_historical_only("ukendttestordxyz")
    assert svc._db is None


def test_rebuilt_toc_uses_spine_order_and_uri_encodes_danish_filenames():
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
            '<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/opf/2007/opf" version="2.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test</dc:title><dc:language>da</dc:language></metadata>'
            '<manifest>'
            '<item id="c1" href="kap%201%20%C3%B8st.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="kap2.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c10" href="kap10.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest>'
            '<spine><itemref idref="c1"/><itemref idref="c2"/><itemref idref="c10"/></spine></package>',
        )
        # Intentionally write ZIP entries in wrong order (kap10 before kap2)
        for name, heading in (
            ("OEBPS/kap10.xhtml", "Kapitel 10"),
            ("OEBPS/kap2.xhtml", "Kapitel 2"),
            ("OEBPS/kap 1 øst.xhtml", "Kapitel 1"),
        ):
            zf.writestr(
                name,
                f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><h1>{heading}</h1><p>En lang dansk tekst med æøå.</p></body></html>',
            )

    svc = EpubLaundryService(dictionary_service=SimpleNamespace(lookup_historical_only=lambda w: None))
    opts = LaundryOptions(
        rebuild_missing_toc=True,
        run_calibre_polish=False,
        generate_lexical_cache=False,
    )
    res = asyncio.run(svc.process_epub(buf.getvalue(), opts))
    with zipfile.ZipFile(io.BytesIO(res.epub_bytes)) as zf:
        ncx_name = next(n for n in zf.namelist() if n.lower().endswith(".ncx"))
        ncx = BeautifulSoup(zf.read(ncx_name), "lxml-xml")
        labels = [t.get_text(strip=True) for t in ncx.find_all("text") if "Kapitel" in t.get_text()]
        srcs = [str(c.get("src") or "") for c in ncx.find_all("content")]

    assert labels == ["Kapitel 1", "Kapitel 2", "Kapitel 10"]
    assert "kap%201%20%C3%B8st.xhtml" in srcs[0]


def test_ocr_hyphen_healing_strips_single_hyphen_and_leading_whitespace():
    svc = EpubLaundryService(dictionary_service=SimpleNamespace(lookup_historical_only=lambda w: None))
    soup = BeautifulSoup(
        '<div><p>Det var et stykke smukt gammelt hånd-</p><p>\n  værk som alle beundrede i byen.</p></div>',
        "html.parser",
    )
    healed = svc._heal_broken_paragraphs_in_dom(soup)
    assert healed == 1
    assert "håndværk" in soup.find("p").get_text()


def test_jpeg_optimization_respects_exif_orientation():
    # Create a wide landscape image (1400x700) with EXIF Orientation=6 (90° CW -> portrait 700x1400)
    img = Image.new("RGB", (1400, 700), (120, 140, 160))
    exif = Image.Exif()
    exif[274] = 6
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=100, exif=exif.tobytes())
    raw_bytes = buf.getvalue()
    # Pad image comment so it exceeds the 200KB optimization threshold
    if len(raw_bytes) < 250_000:
        img = Image.effect_noise((1400, 700), 80).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=98, exif=exif.tobytes())
        raw_bytes = buf.getvalue()
    assert len(raw_bytes) >= 200_000

    svc = EpubLaundryService(dictionary_service=SimpleNamespace(lookup_historical_only=lambda w: None))
    opt_bytes, was_opt = svc._optimize_image_preserve_format(raw_bytes, "fig1.jpg", is_cover=False)
    assert was_opt is True
    with Image.open(io.BytesIO(opt_bytes)) as out_img:
        assert out_img.height > out_img.width
