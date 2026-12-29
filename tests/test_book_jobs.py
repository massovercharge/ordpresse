import io
import time
from unittest.mock import AsyncMock, patch
import zipfile

import httpx
from starlette.testclient import TestClient

from ordpresse.db import Database
from ordpresse.services.fxl_converter import FxlConvertResult
from ordpresse.services.opds_service import get_books_dir
from ordpresse.web.app import app
from ordpresse.web.auth import create_session_token
from ordpresse.web.state import book_job_queue


def _make_valid_epub(title: str = "Pippi Langstrømpe", author: str = "Lindgren, Astrid") -> bytes:
    buf = io.BytesIO()
    opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>{title}</dc:title>
    <dc:creator>{author}</dc:creator>
    <dc:language>da</dc:language>
  </metadata>
  <manifest>
    <item id="p1" href="page1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="p1"/>
  </spine>
</package>
"""
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr(
            "OEBPS/page1.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Kapitel 1</title></head><body><p>Villa Villekulla er fyldt med sjove ting.</p></body></html>',
        )
    return buf.getvalue()


class _FakeStreamResponse:
    def __init__(self, payload: bytes, status_code: int = 200) -> None:
        self.status_code = status_code
        self.headers = {"content-length": str(len(payload))}
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_bytes(self, chunk_size: int = 65536):
        yield self._payload


def _wait_jobs_settled(client: TestClient, timeout_s: float = 5.0) -> list[dict]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = client.get("/api/books/jobs")
        assert r.status_code == 200
        payload = r.json()
        if payload["active_count"] == 0:
            return payload["jobs"]
        time.sleep(0.05)
    raise AssertionError("Book background jobs did not settle before timeout")


def test_background_download_job_queue_dedup_and_saves_normalized_book(monkeypatch):
    book_job_queue._jobs.clear()
    db = Database()
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)
    epub_bytes = _make_valid_epub(title="Brødrene Løvehjerte", author="Lindgren, Astrid")
    md5 = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"

    def mock_stream(self, method: str, url: str, **kwargs):
        return _FakeStreamResponse(epub_bytes)

    monkeypatch.setattr(httpx.AsyncClient, "stream", mock_stream)

    with TestClient(app) as client:
        client.cookies.set("ordpresse_session", create_session_token(db))
        with patch.object(
            book_job_queue.mirror_prober,
            "resolve_download_ticket",
            new=AsyncMock(return_value={"status": "ok", "download_url": "https://libgen.li/dl/123"}),
        ):
            r1 = client.post(
                "/api/books/jobs/download",
                json={"md5": md5, "title": "Broedrene_Loevehjerte", "author": "Lindgren_Astrid", "format": "epub"},
            )
            r2 = client.post(
                "/api/books/jobs/download",
                json={"md5": md5, "title": "Broedrene_Loevehjerte", "author": "Lindgren_Astrid", "format": "epub"},
            )
            assert r1.status_code == 202
            # The worker may already have archived the book before the 2nd POST arrives (timing-dependent):
            # either the same queued job is returned (202) or the book already exists (200).
            assert r2.status_code in (200, 202)
            if r2.status_code == 202:
                assert r1.json()["job"]["id"] == r2.json()["job"]["id"]
            else:
                assert r2.json()["status"] == "already_exists"

            jobs = _wait_jobs_settled(client)

        job = next(j for j in jobs if j["id"] == r1.json()["job"]["id"])
        assert job["status"] == "done"
        assert job["progress_pct"] == 100
        saved = db.get_downloaded_book(md5)
        assert saved is not None
        assert saved["title"] == "Brødrene Løvehjerte"
        assert saved["author"] == "Astrid Lindgren"
        assert saved["filename"] == "Brødrene_Løvehjerte_Astrid_Lindgren.epub"
        assert (books_dir / "Brødrene_Løvehjerte_Astrid_Lindgren.epub").is_file()

        # Re-queuing an already-archived book returns already_exists cleanly
        r3 = client.post("/api/books/jobs/download", json={"md5": md5, "title": "Brødrene Løvehjerte", "format": "epub"})
        assert r3.status_code == 200
        assert r3.json()["status"] == "already_exists"


def test_background_convert_job_and_koreader_queue_actions():
    book_job_queue._jobs.clear()
    db = Database()
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)
    src_md5 = "b1b2c3d4e5f6b1b2c3d4e5f6b1b2c3d4"
    epub_bytes = _make_valid_epub(title="Mio, min Mio", author="Astrid Lindgren")
    (books_dir / "Mio_test.epub").write_bytes(epub_bytes)
    db.save_downloaded_book(
        md5=src_md5,
        title="Mio_test",
        author="Lindgren, Astrid",
        filename="Mio_test.epub",
        size_bytes=len(epub_bytes),
        format="epub",
    )

    fake_pdf = b"%PDF-1.4\n%async-converted\n"
    fake_res = FxlConvertResult(
        output_bytes=fake_pdf,
        output_format="pdf",
        page_count=4,
        viewport_width=1000,
        viewport_height=1400,
        processing_ms=50,
    )

    with TestClient(app) as client:
        client.cookies.set("ordpresse_session", create_session_token(db))
        with patch.object(
            book_job_queue.fxl_converter,
            "convert_epub",
            new=AsyncMock(return_value=fake_res),
        ):
            conv_res = client.post(
                f"/api/books/{src_md5}/convert",
                json={"output_format": "pdf", "refetch_source": False, "background": True},
            )
            assert conv_res.status_code == 202
            job_id = conv_res.json()["job"]["id"]
            jobs = _wait_jobs_settled(client)

        done_job = next(j for j in jobs if j["id"] == job_id)
        assert done_job["status"] == "done"
        assert done_job["result_book"]["format"] == "pdf"
        assert done_job["result_book"]["filename"] == "Mio_min_Mio_Astrid_Lindgren.pdf"
        assert (books_dir / "Mio_min_Mio_Astrid_Lindgren.pdf").read_bytes() == fake_pdf

        # KOReader action=annas_queue_download for already-existing vs new MD5
        raw_key, _ = db.create_api_key("KOReader Queue Test")
        hdrs = {"X-API-Key": raw_key}
        k_existing = client.get(
            f"/api/v1/koreader/lookup?action=annas_queue_download&md5={src_md5}",
            headers=hdrs,
        )
        assert k_existing.status_code == 200
        assert k_existing.json()["status"] == "already_exists"

        k_status = client.get(
            "/api/v1/koreader/lookup?action=annas_queue_status",
            headers=hdrs,
        )
        assert k_status.status_code == 200
        assert k_status.json()["status"] == "ok"
        assert any(j["id"] == job_id for j in k_status.json()["jobs"])


def test_background_direct_download_and_convert_to_pdf(monkeypatch):
    import hashlib

    book_job_queue._jobs.clear()
    db = Database()
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)
    epub_bytes = _make_valid_epub(title="Ronja Røverdatter", author="Lindgren, Astrid")
    md5 = "c1c2c3d4e5f6c1c2c3d4e5f6c1c2c3d4"
    fake_pdf = b"%PDF-1.4\n%direct-pdf-payload\n"
    expected_pdf_md5 = hashlib.md5(fake_pdf).hexdigest()
    fake_res = FxlConvertResult(
        output_bytes=fake_pdf,
        output_format="pdf",
        page_count=12,
        viewport_width=1000,
        viewport_height=1333,
        processing_ms=80,
    )

    stream_calls = 0

    def mock_stream(self, method: str, url: str, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        return _FakeStreamResponse(epub_bytes)

    monkeypatch.setattr(httpx.AsyncClient, "stream", mock_stream)

    with TestClient(app) as client:
        client.cookies.set("ordpresse_session", create_session_token(db))
        with (
            patch.object(
                book_job_queue.mirror_prober,
                "resolve_download_ticket",
                new=AsyncMock(return_value={"status": "ok", "download_url": "https://libgen.li/dl/999"}),
            ),
            patch.object(
                book_job_queue.fxl_converter,
                "convert_epub",
                new=AsyncMock(return_value=fake_res),
            ) as mock_conv,
        ):
            r1 = client.post(
                "/api/books/jobs/download",
                json={"md5": md5, "title": "Ronja Røverdatter", "author": "Lindgren, Astrid", "format": "epub", "convert_to": "pdf"},
            )
            assert r1.status_code == 202
            job_data = r1.json()["job"]
            assert job_data["convert_to"] == "pdf"
            jobs = _wait_jobs_settled(client)

            assert mock_conv.await_count == 1
            assert mock_conv.await_args.args[0] == epub_bytes
            assert mock_conv.await_args.kwargs.get("output_format") == "pdf"

        done_job = next(j for j in jobs if j["id"] == job_data["id"])
        assert done_job["status"] == "done"
        assert done_job["result_book"]["format"] == "pdf"
        assert done_job["result_book"]["md5"] == expected_pdf_md5
        assert done_job["result_book"]["page_count"] == 12
        assert stream_calls == 1

        # Source EPUB must not be saved separately; only converted PDF is saved
        assert db.get_downloaded_book(md5) is None
        saved_pdf = db.get_downloaded_book(expected_pdf_md5)
        assert saved_pdf is not None
        assert saved_pdf["format"] == "pdf"
        assert saved_pdf["download_source"] == f"fxl_convert:{md5}"
        assert (books_dir / saved_pdf["filename"]).read_bytes() == fake_pdf

        # Second POST with convert_to="pdf" returns already_exists cleanly
        r_dup = client.post(
            "/api/books/jobs/download",
            json={"md5": md5, "title": "Ronja Røverdatter", "format": "epub", "convert_to": "pdf"},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["status"] == "already_exists"

        # Case 2: Source EPUB already in archive -> queues convert job directly without re-downloading
        archived_md5 = "d1d2d3d4e5f6d1d2d3d4e5f6d1d2d3d4"
        archived_epub = _make_valid_epub(title="Karlsson på taget", author="Lindgren, Astrid")
        (books_dir / "Karlsson_src.epub").write_bytes(archived_epub)
        db.save_downloaded_book(
            md5=archived_md5,
            title="Karlsson på taget",
            author="Astrid Lindgren",
            filename="Karlsson_src.epub",
            size_bytes=len(archived_epub),
            format="epub",
        )
        fake_pdf2 = b"%PDF-1.4\n%from-archive-epub\n"
        fake_res2 = FxlConvertResult(
            output_bytes=fake_pdf2,
            output_format="pdf",
            page_count=8,
            viewport_width=1000,
            viewport_height=1333,
            processing_ms=40,
        )
        with patch.object(
            book_job_queue.fxl_converter,
            "convert_epub",
            new=AsyncMock(return_value=fake_res2),
        ) as mock_conv2:
            r_arch = client.post(
                "/api/books/jobs/download",
                json={"md5": archived_md5, "title": "Karlsson på taget", "format": "epub", "convert_to": "pdf"},
            )
            assert r_arch.status_code == 202
            arch_job = r_arch.json()["job"]
            assert arch_job["job_type"] == "convert"
            jobs2 = _wait_jobs_settled(client)
            assert mock_conv2.await_count == 1
            assert stream_calls == 1  # No extra mirror download!

        done_arch = next(j for j in jobs2 if j["id"] == arch_job["id"])
        assert done_arch["status"] == "done"
        assert done_arch["result_book"]["format"] == "pdf"
