"""Shared web application state, templates and in-memory build manager."""

import asyncio
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import secrets
import time
from typing import Dict, List, Optional

from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from ordpresse.pipeline import BuildResult
from ordpresse.services.book_jobs import BookJobQueueService
from ordpresse.services.crosspoint_sync import CrossPointSyncService
from ordpresse.services.epub_laundry import EpubLaundryService
from ordpresse.services.fxl_converter import FxlConverterService
from ordpresse.services.goodreads_sync import GoodreadsSyncService
from ordpresse.services.hardcover_sync import HardcoverProgressSyncService
from ordpresse.services.metadata_enrichment import BookMetadataEnricher
from ordpresse.services.mirror_prober import MirrorProberService


def _compute_static_assets_hash() -> str:
    static_dir = Path(__file__).parent / "static"
    h = hashlib.sha256()
    for p in sorted(static_dir.rglob("*")):
        if p.is_file() and p.suffix in (".js", ".css"):
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


STATIC_ASSET_VERSION = _compute_static_assets_hash()

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["static_version"] = STATIC_ASSET_VERSION
mirror_prober = MirrorProberService()
metadata_enricher = BookMetadataEnricher(mirror_prober=mirror_prober)
laundry_service = EpubLaundryService()
fxl_converter = FxlConverterService()
book_job_queue = BookJobQueueService(
    mirror_prober=mirror_prober,
    laundry_service=laundry_service,
    fxl_converter=fxl_converter,
)
goodreads_service = GoodreadsSyncService()
crosspoint_service = CrossPointSyncService()
hardcover_sync_service = HardcoverProgressSyncService()


@dataclass
class BuildJob:
    build_id: str
    status: str = "queued"  # queued, building, done, error, cancelled
    progress: int = 0
    message: str = "Venter i kø..."
    result: Optional[BuildResult] = None
    error: Optional[str] = None
    cancelled: bool = False
    events: asyncio.Queue = field(default_factory=asyncio.Queue)
    worker_token: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    created_at: float = field(default_factory=time.monotonic)
    subscribers: List[asyncio.Queue] = field(default_factory=list)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self.subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        try:
            self.subscribers.remove(q)
        except ValueError:
            pass

    def publish(self, data: str) -> None:
        self.events.put_nowait(data)
        for q in list(self.subscribers):
            q.put_nowait(data)


ACTIVE_BUILDS: Dict[str, BuildJob] = {}


class CacheSubmitPayload(BaseModel):
    word: str = Field(..., min_length=1, max_length=80)
    html: str = Field(..., min_length=1, max_length=500_000)
    build_id: Optional[str] = None
    final: bool = True
    fallback_word: Optional[str] = None


class ProvisionKeyPayload(BaseModel):
    device_name: str = Field(..., min_length=1, max_length=100)
    endpoint_url: Optional[str] = None
    custom_key: Optional[str] = None


class ChangePasswordPayload(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=8, max_length=128)
    confirm_password: str = Field(..., min_length=8, max_length=128)

