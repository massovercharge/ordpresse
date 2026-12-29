"""Background job queue for asynchronous book downloads and FXL conversions."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import io
import logging
import os
from pathlib import Path
import shutil
from typing import Any, Awaitable, Callable, Optional
import uuid
import zipfile

import httpx

from ordpresse.db import Database
from ordpresse.net_security import SSRFError, safe_httpx_open_stream, validate_outbound_url
from ordpresse.services.epub_laundry import LaundryOptions
from ordpresse.services.metadata_enrichment import _get_cover_cache_dir
from ordpresse.services.opds_service import (
    canonical_filename,
    get_books_dir,
    normalize_author_name,
    normalize_book_title,
)

logger = logging.getLogger(__name__)

MAX_BOOK_JOBS = 50
MAX_JOB_DOWNLOAD_BYTES = 100 * 1024 * 1024
ALLOWED_BOOK_FORMATS = {"epub", "pdf", "cbz", "cbr", "mobi", "azw3", "fb2", "djvu", "txt"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f}".replace(".", ",")


def _collision_free_filename(
    db: Database,
    clean_title: str,
    clean_author: str,
    ext: str,
    own_md5: str,
) -> str:
    author_for_fn = "" if clean_author in ("Ukendt", "Ukendt forfatter") else clean_author
    candidate = canonical_filename(clean_title, author_for_fn, ext=ext)
    books_dir = get_books_dir()
    if (books_dir / candidate).exists():
        conflict = any(
            str(b.get("filename") or "") == candidate
            and str(b.get("md5") or "").strip().lower() != own_md5
            for b in db.list_downloaded_books()
        )
        if conflict:
            candidate = f"{Path(candidate).stem}_{own_md5[:8]}.{ext}"
    return candidate


@dataclass
class BookJob:
    """Represents a single queued, running, or completed book download/convert task."""

    id: str
    job_type: str  # "download" | "convert"
    md5: str
    title: str
    author: str
    target_format: str
    convert_to: str = ""
    refetch_source: bool = False
    status: str = "queued"  # "queued" | "running" | "done" | "failed"
    stage: str = "I kø..."
    progress_pct: int = 0
    bytes_downloaded: int = 0
    bytes_total: int = 0
    created_at: str = field(default_factory=_now_iso)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    result_book: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    task_key: str = ""
    result_meta: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "job_type": self.job_type,
            "md5": self.md5,
            "title": self.title,
            "author": self.author,
            "target_format": self.target_format,
            "convert_to": self.convert_to,
            "refetch_source": self.refetch_source,
            "status": self.status,
            "stage": self.stage,
            "progress_pct": self.progress_pct,
            "bytes_downloaded": self.bytes_downloaded,
            "bytes_total": self.bytes_total,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result_book": self.result_book,
            "error": self.error,
            "task_key": self.task_key,
            "result_meta": self.result_meta,
        }


class BookJobQueueService:
    """Sequential asyncio worker processing heavy downloads and FXL conversions in background."""

    def __init__(self, mirror_prober: Any, laundry_service: Any, fxl_converter: Any) -> None:
        self.mirror_prober = mirror_prober
        self.laundry_service = laundry_service
        self.fxl_converter = fxl_converter
        self._jobs: OrderedDict[str, BookJob] = OrderedDict()
        self._custom_runners: dict[str, Callable[[BookJob], Awaitable[dict[str, Any]]]] = {}
        self._queue: Optional[asyncio.Queue[str]] = None
        self._discovery_queue: Optional[asyncio.Queue[str]] = None
        self._worker_loop: Optional[asyncio.AbstractEventLoop] = None
        self._discovery_loop: Optional[asyncio.AbstractEventLoop] = None
        self._worker_task: Optional[asyncio.Task[None]] = None
        self._discovery_worker_task: Optional[asyncio.Task[None]] = None

    def _prune_old_jobs(self) -> None:
        while len(self._jobs) > MAX_BOOK_JOBS:
            evicted = False
            for jid in list(self._jobs.keys()):
                if self._jobs[jid].status in ("done", "failed"):
                    self._jobs.pop(jid, None)
                    evicted = True
                    break
            if not evicted:
                break

    def _ensure_worker(self) -> asyncio.Queue[str]:
        loop = asyncio.get_running_loop()
        if (
            self._queue is None
            or self._worker_loop is not loop
            or self._worker_task is None
            or self._worker_task.done()
        ):
            pending_ids = [
                jid for jid, job in self._jobs.items()
                if job.job_type != "discovery" and job.status in ("queued", "running")
            ]
            self._queue = asyncio.Queue()
            self._worker_loop = loop
            for jid in pending_ids:
                self._jobs[jid].status = "queued"
                self._queue.put_nowait(jid)
            self._worker_task = loop.create_task(self._worker_loop_fn(self._queue))
        return self._queue

    def _ensure_discovery_worker(self) -> asyncio.Queue[str]:
        loop = asyncio.get_running_loop()
        if (
            self._discovery_queue is None
            or self._discovery_loop is not loop
            or self._discovery_worker_task is None
            or self._discovery_worker_task.done()
        ):
            pending_ids = [
                jid for jid, job in self._jobs.items()
                if job.job_type == "discovery" and job.status in ("queued", "running")
            ]
            self._discovery_queue = asyncio.Queue()
            self._discovery_loop = loop
            for jid in pending_ids:
                self._jobs[jid].status = "queued"
                self._discovery_queue.put_nowait(jid)
            self._discovery_worker_task = loop.create_task(self._worker_loop_fn(self._discovery_queue))
        return self._discovery_queue

    async def wait_until_idle(self, timeout: float = 10.0) -> None:
        """Await pending queued jobs across both book and discovery queues."""
        if self._queue is not None:
            await asyncio.wait_for(self._queue.join(), timeout=timeout)
        if self._discovery_queue is not None:
            await asyncio.wait_for(self._discovery_queue.join(), timeout=timeout)

    def enqueue_download(
        self,
        md5: str,
        title: str = "",
        author: str = "",
        target_format: str = "epub",
        convert_to: str = "",
    ) -> BookJob:
        cleaned_md5 = md5.strip().lower()
        fmt = (target_format or "epub").strip().lstrip(".").lower()
        if fmt not in ALLOWED_BOOK_FORMATS:
            fmt = "epub"
        conv = (convert_to or "").strip().lstrip(".").lower()
        if conv and conv not in ("pdf", "cbz"):
            raise ValueError("Konvertering skal være 'pdf' eller 'cbz'.")
        if conv and fmt != "epub":
            raise ValueError("Kun EPUB-bøger kan konverteres direkte.")

        for job in reversed(self._jobs.values()):
            if (
                job.job_type == "download"
                and job.md5 == cleaned_md5
                and job.target_format == fmt
                and job.convert_to == conv
                and job.status in ("queued", "running")
            ):
                return job

        clean_title = normalize_book_title(title) if title and title.strip() else f"Bog {cleaned_md5[:8]}"
        clean_author = normalize_author_name(author) if author and author.strip() else "Ukendt forfatter"

        job = BookJob(
            id=uuid.uuid4().hex[:12],
            job_type="download",
            md5=cleaned_md5,
            title=clean_title,
            author=clean_author,
            target_format=fmt,
            convert_to=conv,
            stage=f"I download + {conv.upper()}-kø..." if conv else "I download-kø...",
        )
        self._jobs[job.id] = job
        self._prune_old_jobs()
        q = self._ensure_worker()
        q.put_nowait(job.id)
        return job

    def enqueue_discovery(
        self,
        task_key: str,
        title: str,
        runner: Callable[[BookJob], Awaitable[dict[str, Any]]],
    ) -> BookJob:
        """Enqueue a background Opdag discovery or hunt task on the existing queue."""
        cleaned_key = (task_key or "").strip()
        for job in reversed(self._jobs.values()):
            if (
                job.job_type == "discovery"
                and cleaned_key
                and job.task_key == cleaned_key
                and job.status in ("queued", "running")
            ):
                return job

        job = BookJob(
            id=uuid.uuid4().hex[:12],
            job_type="discovery",
            md5="",
            title=title.strip() or "Opdag-kørsel",
            author="Ordpresse AI",
            target_format="discovery",
            stage="I Opdag-kø...",
            task_key=cleaned_key,
        )
        self._jobs[job.id] = job
        self._custom_runners[job.id] = runner
        self._prune_old_jobs()
        q = self._ensure_discovery_worker()
        q.put_nowait(job.id)
        return job

    def enqueue_convert(
        self,
        md5: str,
        output_format: str = "pdf",
        refetch_source: bool = False,
        title: str = "",
        author: str = "",
    ) -> BookJob:
        cleaned_md5 = md5.strip().lower()
        fmt = (output_format or "pdf").strip().lower()
        if fmt not in ("pdf", "cbz"):
            raise ValueError("Formatet skal være 'pdf' eller 'cbz'.")

        for job in reversed(self._jobs.values()):
            if (
                job.job_type == "convert"
                and job.md5 == cleaned_md5
                and job.target_format == fmt
                and job.status in ("queued", "running")
            ):
                return job

        clean_title = normalize_book_title(title) if title and title.strip() else f"Bog {cleaned_md5[:8]}"
        clean_author = normalize_author_name(author) if author and author.strip() else "Ukendt forfatter"

        job = BookJob(
            id=uuid.uuid4().hex[:12],
            job_type="convert",
            md5=cleaned_md5,
            title=clean_title,
            author=clean_author,
            target_format=fmt,
            refetch_source=bool(refetch_source),
            stage="I konverteringskø...",
        )
        self._jobs[job.id] = job
        self._prune_old_jobs()
        q = self._ensure_worker()
        q.put_nowait(job.id)
        return job

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        items = [j.to_dict() for j in reversed(self._jobs.values())]
        return items[:limit]

    def active_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status in ("queued", "running"))

    def get_job(self, job_id: str) -> Optional[BookJob]:
        return self._jobs.get(job_id)

    def remove_or_cancel_job(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job:
            return False
        if job.status == "queued":
            job.status = "failed"
            job.stage = "Annulleret"
            job.error = "Annulleret af bruger"
            job.finished_at = _now_iso()
            self._custom_runners.pop(job_id, None)
            self._jobs.pop(job_id, None)
            if job.job_type == "download":
                try:
                    from ordpresse.services.discovery.store import update_auto_fetch_by_job_id

                    with Database() as af_db:
                        update_auto_fetch_by_job_id(
                            af_db, job.id, status="failed", note="Annulleret af bruger"
                        )
                except Exception:
                    pass
            return True
        if job.status in ("done", "failed"):
            self._custom_runners.pop(job_id, None)
            self._jobs.pop(job_id, None)
            return True
        return False

    async def _worker_loop_fn(self, queue: Optional[asyncio.Queue[str]] = None) -> None:
        target_q = queue if queue is not None else self._queue
        assert target_q is not None
        while True:
            job_id = await target_q.get()
            try:
                job = self._jobs.get(job_id)
                if not job or job.status != "queued":
                    continue
                job.status = "running"
                job.started_at = _now_iso()
                job.progress_pct = max(job.progress_pct, 5)
                try:
                    if job.job_type == "download":
                        await self._run_download_job(job)
                        try:
                            from ordpresse.services.discovery.store import update_auto_fetch_by_job_id

                            with Database() as af_db:
                                update_auto_fetch_by_job_id(
                                    af_db, job.id, status="downloaded", note="Gemt i arkivet"
                                )
                        except Exception:
                            pass
                    elif job.job_type == "convert":
                        await self._run_convert_job(job)
                    elif job.job_type == "discovery":
                        runner = self._custom_runners.pop(job.id, None)
                        if runner is None:
                            raise ValueError("Discovery-runner blev ikke fundet.")
                        meta = await runner(job)
                        job.result_meta = meta if isinstance(meta, dict) else {"result": meta}
                        job.progress_pct = 100
                        job.status = "done"
                        if job.stage in ("I kø...", "I Opdag-kø..."):
                            job.stage = "Færdig!"
                        job.finished_at = _now_iso()
                    else:
                        raise ValueError(f"Ukendt jobtype: {job.job_type}")
                except Exception as exc:
                    self._custom_runners.pop(job.id, None)
                    logger.exception(f"Baggrundsjob {job.id} ({job.job_type} {job.md5}) fejlede: {exc}")
                    job.status = "failed"
                    job.error = str(exc)
                    job.stage = f"Fejlede: {exc}"
                    job.finished_at = _now_iso()
                    if job.job_type == "download":
                        try:
                            from ordpresse.services.discovery.store import update_auto_fetch_by_job_id

                            with Database() as af_db:
                                update_auto_fetch_by_job_id(
                                    af_db, job.id, status="failed", note=str(exc)[:240]
                                )
                        except Exception:
                            pass
            finally:
                target_q.task_done()

    async def _stream_download_from_mirror(
        self,
        job: BookJob,
        md5: str,
        *,
        pct_start: int,
        pct_end: int,
        stage_prefix: str,
    ) -> bytes:
        from ordpresse.services.mirror_prober import BROWSER_UA

        job.stage = "Finder hurtigste spejl..."
        job.progress_pct = pct_start
        ticket = await self.mirror_prober.resolve_download_ticket(md5)
        if ticket.get("status") != "ok" or not ticket.get("download_url"):
            raise ValueError(ticket.get("message") or "Kunne ikke finde aktiv download-kilde på spejle.")

        try:
            safe_dl_url = validate_outbound_url(ticket["download_url"], resolve_dns=False)
        except SSRFError as exc:
            raise ValueError("Spejlets download-URL blev afvist af sikkerhedspolitik.") from exc

        chunks: list[bytes] = []
        downloaded = 0
        expected_total = 0

        async with httpx.AsyncClient(
            verify=True,
            headers={"User-Agent": BROWSER_UA},
            follow_redirects=False,
            timeout=httpx.Timeout(connect=20.0, read=90.0, write=30.0, pool=15.0),
        ) as client:
            stream_cm = None
            stream_exc: tuple[Any, Any, Any] = (None, None, None)
            try:
                try:
                    stream_cm, resp = await safe_httpx_open_stream(client, safe_dl_url)
                except SSRFError as exc:
                    raise ValueError("Spejlets download-URL blev afvist af sikkerhedspolitik.") from exc
                if resp.status_code != 200:
                    raise ValueError(f"Spejlet svarede med HTTP {resp.status_code}.")
                raw_cl = str(resp.headers.get("content-length") or "").strip()
                expected_total = int(raw_cl) if raw_cl.isdigit() and int(raw_cl) > 0 else 0
                if expected_total > MAX_JOB_DOWNLOAD_BYTES:
                    raise ValueError("Filen overstiger den maksimale størrelse (100 MB).")
                job.bytes_total = expected_total

                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    downloaded += len(chunk)
                    if downloaded > MAX_JOB_DOWNLOAD_BYTES:
                        raise ValueError("Filen overstiger den maksimale størrelse (100 MB).")
                    chunks.append(chunk)
                    job.bytes_downloaded = downloaded
                    if expected_total > 0:
                        frac = min(1.0, downloaded / expected_total)
                        job.progress_pct = int(pct_start + frac * (pct_end - pct_start))
                        job.stage = f"{stage_prefix} ({_fmt_mb(downloaded)} / {_fmt_mb(expected_total)} MB)..."
                    else:
                        job.progress_pct = min(pct_end, max(pct_start, job.progress_pct))
                        job.stage = f"{stage_prefix} ({_fmt_mb(downloaded)} MB)..."
            except BaseException as exc:
                stream_exc = (type(exc), exc, exc.__traceback__)
                raise
            finally:
                if stream_cm is not None:
                    await stream_cm.__aexit__(*stream_exc)

        data = b"".join(chunks)
        if expected_total > 0 and len(data) < expected_total:
            raise ValueError(f"Afbrudt overførsel ({len(data)} af {expected_total} bytes).")
        if len(data) <= 1000:
            raise ValueError("Downloadet fil var tom eller for lille.")
        return data

    async def _run_download_job(self, job: BookJob) -> None:
        from ordpresse.web.routers.books import extract_epub_cover_bytes, extract_epub_metadata

        books_dir = get_books_dir()
        books_root = books_dir.resolve()
        ext = job.target_format
        conv_fmt = (job.convert_to or "").strip().lower()

        if conv_fmt in ("pdf", "cbz"):
            raw_bytes = await self._stream_download_from_mirror(
                job,
                job.md5,
                pct_start=10,
                pct_end=50,
                stage_prefix="Downloader EPUB",
            )
            if not raw_bytes.startswith(b"PK\x03\x04") or not zipfile.is_zipfile(io.BytesIO(raw_bytes)):
                raise ValueError("Downloadet fil er ikke en gyldig EPUB-arkivfil.")

            final_title = normalize_book_title(job.title)
            final_author = normalize_author_name(job.author)
            opf_title, opf_author = extract_epub_metadata(raw_bytes, fallback_filename=job.title)
            if opf_title != "Ukendt titel":
                final_title = opf_title
            if opf_author != "Ukendt forfatter":
                final_author = opf_author

            job.title = final_title
            job.author = final_author
            job.progress_pct = 55
            job.stage = f"Renderer sider til {conv_fmt.upper()} med Chromium..."

            conv_res = await self.fxl_converter.convert_epub(raw_bytes, output_format=conv_fmt)

            out_md5 = hashlib.md5(conv_res.output_bytes).hexdigest()
            with Database() as db:
                out_fn = _collision_free_filename(db, final_title, final_author, conv_fmt, out_md5)
                out_target = (books_dir / out_fn).resolve()
                if not out_target.is_relative_to(books_root):
                    raise ValueError("Ugyldigt målfilnavn.")

                job.progress_pct = 90
                job.stage = "Gemmer i arkiv og OPDS..."
                tmp_out = books_dir / f".{out_fn}.{uuid.uuid4().hex[:8]}.tmp"
                try:
                    tmp_out.write_bytes(conv_res.output_bytes)
                    os.replace(tmp_out, out_target)
                except Exception:
                    tmp_out.unlink(missing_ok=True)
                    raise

                db.save_downloaded_book(
                    md5=out_md5,
                    title=final_title,
                    author=final_author,
                    filename=out_fn,
                    size_bytes=len(conv_res.output_bytes),
                    format=conv_fmt,
                    download_source=f"fxl_convert:{job.md5}",
                )

            try:
                from ordpresse.web.state import metadata_enricher

                cover_dir = _get_cover_cache_dir()
                dst_cover = cover_dir / f"book_{out_md5}.jpg"
                if not dst_cover.exists():
                    embedded = extract_epub_cover_bytes(raw_bytes)
                    jpeg = metadata_enricher._normalize_cover_to_jpeg(embedded) if embedded else None
                    if jpeg:
                        tmp_cov = cover_dir / f".book_{out_md5}.{uuid.uuid4().hex[:8]}.tmp"
                        try:
                            tmp_cov.write_bytes(jpeg)
                            os.replace(tmp_cov, dst_cover)
                        except Exception:
                            tmp_cov.unlink(missing_ok=True)
                    else:
                        src_cover = cover_dir / f"book_{job.md5}.jpg"
                        if src_cover.is_file():
                            shutil.copy2(src_cover, dst_cover)
            except Exception:
                pass

            job.progress_pct = 100
            job.status = "done"
            job.stage = f"Færdig ({conv_res.page_count} sider {conv_fmt.upper()}) — klar i OPDS!"
            job.finished_at = _now_iso()
            job.result_book = {
                "md5": out_md5,
                "source_md5": job.md5,
                "title": final_title,
                "author": final_author,
                "filename": out_fn,
                "format": conv_fmt,
                "size_bytes": len(conv_res.output_bytes),
                "page_count": conv_res.page_count,
            }
            return

        raw_bytes = await self._stream_download_from_mirror(
            job,
            job.md5,
            pct_start=10,
            pct_end=75,
            stage_prefix="Downloader bog",
        )

        is_archive_fmt = ext in ("epub", "cbz")
        if is_archive_fmt and not raw_bytes.startswith(b"PK\x03\x04"):
            raise ValueError(f"Downloadet fil er ikke en gyldig {ext.upper()}-arkivfil.")

        final_bytes = raw_bytes
        final_title = normalize_book_title(job.title)
        final_author = normalize_author_name(job.author)

        if ext == "epub":
            job.progress_pct = 80
            job.stage = "Vasker og normaliserer EPUB..."
            try:
                wash_res = await self.laundry_service.process_epub(
                    raw_bytes, LaundryOptions(heal_ocr_paragraphs=False)
                )
                final_bytes = wash_res.epub_bytes
            except Exception as exc:
                logger.warning(f"Bogvask i baggrundsjob fejlede for {job.md5}, bruger rå EPUB: {exc}")
                final_bytes = raw_bytes

            opf_title, opf_author = extract_epub_metadata(final_bytes, fallback_filename=job.title)
            if opf_title != "Ukendt titel":
                final_title = opf_title
            if opf_author != "Ukendt forfatter":
                final_author = opf_author

        job.progress_pct = 90
        job.stage = "Gemmer i arkiv og OPDS..."
        with Database() as db:
            final_fn = _collision_free_filename(db, final_title, final_author, ext, job.md5)
            target_path = (books_dir / final_fn).resolve()
            if not target_path.is_relative_to(books_root):
                raise ValueError("Ugyldigt målfilnavn.")

            tmp_path = books_dir / f".{final_fn}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                tmp_path.write_bytes(final_bytes)
                if is_archive_fmt and not zipfile.is_zipfile(tmp_path):
                    raise ValueError(f"Beskadiget {ext.upper()}-ZIP efter behandling.")
                os.replace(tmp_path, target_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            db.save_downloaded_book(
                md5=job.md5,
                title=final_title,
                author=final_author,
                filename=final_fn,
                size_bytes=len(final_bytes),
                format=ext,
            )

        job.title = final_title
        job.author = final_author
        job.progress_pct = 100
        job.status = "done"
        job.stage = "Færdig — klar i OPDS-kataloget!"
        job.finished_at = _now_iso()
        job.result_book = {
            "md5": job.md5,
            "title": final_title,
            "author": final_author,
            "filename": final_fn,
            "format": ext,
            "size_bytes": len(final_bytes),
        }

    async def _run_convert_job(self, job: BookJob) -> None:
        from ordpresse.web.routers.books import extract_epub_metadata

        books_dir = get_books_dir()
        books_root = books_dir.resolve()
        fmt = job.target_format

        with Database() as db:
            book = db.get_downloaded_book(job.md5)
        if not book:
            raise ValueError("Bogen blev ikke fundet i arkivet.")
        if str(book.get("format") or "epub").strip().lower() != "epub":
            raise ValueError("Kun EPUB-bøger kan konverteres.")

        safe_fn = Path(str(book["filename"]).replace("\\", "/")).name
        src_path = (books_dir / safe_fn).resolve()
        if not src_path.is_relative_to(books_root):
            raise ValueError("Ugyldigt filnavn.")

        title = str(book.get("title") or Path(safe_fn).stem).strip() or "Bog"
        author = str(book.get("author") or "Ukendt forfatter").strip() or "Ukendt forfatter"

        if job.refetch_source:
            raw_bytes = await self._stream_download_from_mirror(
                job,
                job.md5,
                pct_start=10,
                pct_end=45,
                stage_prefix="Genhenter rå kilde",
            )
            if not raw_bytes.startswith(b"PK\x03\x04"):
                raise ValueError("Genhentning gav ingen gyldig EPUB-fil.")
            tmp_src = books_dir / f".{safe_fn}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                tmp_src.write_bytes(raw_bytes)
                if not zipfile.is_zipfile(tmp_src):
                    raise ValueError("Genhentning gav en beskadiget eller afbrudt EPUB-fil.")
                os.replace(tmp_src, src_path)
            except Exception:
                tmp_src.unlink(missing_ok=True)
                raise
        else:
            if not src_path.is_file():
                raise ValueError("EPUB-filen mangler på disken.")
            raw_bytes = src_path.read_bytes()

        opf_title, opf_author = extract_epub_metadata(raw_bytes, fallback_filename=safe_fn)
        title = opf_title if opf_title != "Ukendt titel" else normalize_book_title(title)
        author = opf_author if opf_author != "Ukendt forfatter" else normalize_author_name(author)

        if job.refetch_source:
            with Database() as db:
                db.save_downloaded_book(
                    md5=job.md5,
                    title=title,
                    author=author,
                    filename=safe_fn,
                    size_bytes=len(raw_bytes),
                    format="epub",
                    download_source=str(book.get("download_source") or "mirror_refetch"),
                )

        job.title = title
        job.author = author
        job.progress_pct = 55
        job.stage = f"Renderer sider til {fmt.upper()} med Chromium..."

        conv = await self.fxl_converter.convert_epub(raw_bytes, output_format=fmt)

        out_md5 = hashlib.md5(conv.output_bytes).hexdigest()
        with Database() as db:
            out_fn = _collision_free_filename(db, title, author, fmt, out_md5)
            out_target = (books_dir / out_fn).resolve()
            if not out_target.is_relative_to(books_root):
                raise ValueError("Ugyldigt output-filnavn.")

            job.progress_pct = 90
            job.stage = "Gemmer i arkiv og OPDS..."
            tmp_out = books_dir / f".{out_fn}.{uuid.uuid4().hex[:8]}.tmp"
            try:
                tmp_out.write_bytes(conv.output_bytes)
                os.replace(tmp_out, out_target)
            except Exception:
                tmp_out.unlink(missing_ok=True)
                raise

            db.save_downloaded_book(
                md5=out_md5,
                title=title,
                author=author,
                filename=out_fn,
                size_bytes=len(conv.output_bytes),
                format=fmt,
                download_source=f"fxl_convert:{job.md5}",
            )

        try:
            cover_dir = _get_cover_cache_dir()
            src_cover = cover_dir / f"book_{job.md5}.jpg"
            dst_cover = cover_dir / f"book_{out_md5}.jpg"
            if src_cover.is_file() and not dst_cover.exists():
                shutil.copy2(src_cover, dst_cover)
        except Exception:
            pass

        job.progress_pct = 100
        job.status = "done"
        job.stage = f"Færdig ({conv.page_count} sider) — klar i OPDS!"
        job.finished_at = _now_iso()
        job.result_book = {
            "md5": out_md5,
            "title": title,
            "author": author,
            "filename": out_fn,
            "format": fmt,
            "size_bytes": len(conv.output_bytes),
            "page_count": conv.page_count,
            "viewport_width": conv.viewport_width,
            "viewport_height": conv.viewport_height,
            "processing_ms": conv.processing_ms,
            "refetched_source": job.refetch_source,
        }
