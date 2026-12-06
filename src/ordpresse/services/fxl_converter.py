"""Fixed-Layout (FXL) EPUB detection and on-demand PDF/CBZ rendering via Headless Chromium."""

from __future__ import annotations

import asyncio
import io
import logging
import mimetypes
import os
import posixpath
import re
import shutil
import time
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

logger = logging.getLogger(__name__)

# Guard rails for untrusted EPUB archives
MAX_FXL_ARCHIVE_ENTRIES = 10_000
MAX_FXL_UNCOMPRESSED_BYTES = 250 * 1024 * 1024  # 250 MB

DEFAULT_VIEWPORT_WIDTH = 1000
DEFAULT_VIEWPORT_HEIGHT = 1333

_VIEWPORT_DIM_RE = re.compile(
    r"(?:width\s*=\s*(\d+))|(?:height\s*=\s*(\d+))",
    re.IGNORECASE,
)
_VIEWPORT_META_RE = re.compile(
    r'<meta\b[^>]*\bname\s*=\s*["\']viewport["\'][^>]*>',
    re.IGNORECASE,
)
_CONTENT_ATTR_RE = re.compile(
    r'\bcontent\s*=\s*["\']([^"\']*)["\']',
    re.IGNORECASE,
)

# Bounded mtime/size cache for fast archive listing annotations:
# path_str -> (mtime_ns, size_bytes, is_fxl)
_FXL_FILE_CACHE: Dict[str, Tuple[int, int, bool]] = {}
_FXL_FILE_CACHE_MAX = 512

_MIME_OVERRIDES = {
    ".xhtml": "application/xhtml+xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".ncx": "application/x-dtbncx+xml",
    ".opf": "application/oebps-package+xml",
}


@dataclass
class FxlConvertResult:
    """Result returned after rendering a Fixed-Layout EPUB to PDF or CBZ."""

    output_bytes: bytes
    output_format: str
    page_count: int
    viewport_width: int
    viewport_height: int
    processing_ms: int


def _normalize_zip_member_path(name: str) -> Optional[str]:
    """Validate and normalize an internal EPUB archive path to safe posix form."""
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        return None
    norm = posixpath.normpath(name)
    if norm in ("", ".") or norm.startswith("../") or norm == ".." or norm.startswith("/"):
        return None
    return norm


def _guess_mime(path: str, manifest_mime: str = "") -> str:
    if manifest_mime:
        return manifest_mime
    ext = posixpath.splitext(path.lower())[1]
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def _find_opf_path(zf: zipfile.ZipFile) -> Optional[str]:
    """Locate the OPF package file path inside an open EPUB ZipFile."""
    names = zf.namelist()
    name_map = {n.lower(): n for n in names}

    container_name = name_map.get("meta-inf/container.xml")
    if container_name:
        try:
            container_xml = zf.read(container_name)
            root = ET.fromstring(container_xml)
            for elem in root.iter():
                if elem.tag.split("}")[-1].lower() == "rootfile":
                    full_path = elem.attrib.get("full-path", "").strip()
                    norm = _normalize_zip_member_path(full_path)
                    if norm and norm in names:
                        return norm
                    if norm and norm.lower() in name_map:
                        return name_map[norm.lower()]
        except Exception:
            pass

    for n in names:
        if n.lower().endswith(".opf"):
            return n
    return None


def _is_fixed_layout_opf_bytes(opf_bytes: bytes) -> bool:
    """Inspect OPF package metadata bytes for EPUB 3 / iBooks fixed-layout declarations."""
    try:
        root = ET.fromstring(opf_bytes)
        for elem in root.iter():
            tag = elem.tag.split("}")[-1].lower()
            if tag != "meta":
                continue
            prop = (elem.attrib.get("property") or "").strip().lower()
            if prop == "rendition:layout" and (elem.text or "").strip().lower() == "pre-paginated":
                return True
            meta_name = (elem.attrib.get("name") or "").strip().lower()
            meta_content = (elem.attrib.get("content") or "").strip().lower()
            if meta_name == "fixed-layout" and meta_content == "true":
                return True
        return False
    except Exception:
        text = opf_bytes.decode("utf-8", errors="ignore").lower()
        return (
            ("rendition:layout" in text and "pre-paginated" in text)
            or ("fixed-layout" in text and "true" in text)
        )


def _is_fixed_layout_zip(zf: zipfile.ZipFile) -> bool:
    opf_path = _find_opf_path(zf)
    if not opf_path:
        return False
    try:
        info = zf.getinfo(opf_path)
        if info.file_size > 10 * 1024 * 1024:
            return False
        opf_bytes = zf.read(opf_path)
    except Exception:
        return False
    return _is_fixed_layout_opf_bytes(opf_bytes)


def is_fixed_layout_epub(raw_bytes: bytes) -> bool:
    """Return True if raw EPUB bytes declare pre-paginated / fixed-layout metadata."""
    if not raw_bytes:
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            return _is_fixed_layout_zip(zf)
    except (zipfile.BadZipFile, OSError):
        return False


def is_fixed_layout_epub_file(path: Path | str) -> bool:
    """Check whether an EPUB file on disk is Fixed-Layout, cached by (mtime_ns, size)."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return False

    key = str(p)
    cached = _FXL_FILE_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    result = False
    try:
        with zipfile.ZipFile(p, "r") as zf:
            result = _is_fixed_layout_zip(zf)
    except (zipfile.BadZipFile, OSError):
        result = False

    if len(_FXL_FILE_CACHE) >= _FXL_FILE_CACHE_MAX:
        _FXL_FILE_CACHE.clear()
    _FXL_FILE_CACHE[key] = (st.st_mtime_ns, st.st_size, result)
    return result


def parse_viewport_dimensions(html_bytes: bytes) -> Optional[Tuple[int, int]]:
    """Extract (width, height) from <meta name='viewport' content='width=..., height=...'>."""
    head_snippet = html_bytes[:8192].decode("utf-8", errors="ignore")
    for meta_match in _VIEWPORT_META_RE.finditer(head_snippet):
        content_match = _CONTENT_ATTR_RE.search(meta_match.group(0))
        if not content_match:
            continue
        width: Optional[int] = None
        height: Optional[int] = None
        for dim_match in _VIEWPORT_DIM_RE.finditer(content_match.group(1)):
            if dim_match.group(1):
                width = int(dim_match.group(1))
            elif dim_match.group(2):
                height = int(dim_match.group(2))
        if width and height and 100 <= width <= 10000 and 100 <= height <= 10000:
            return width, height
    return None


def extract_spine_pages(
    raw_bytes: bytes,
) -> Tuple[Dict[str, Tuple[bytes, str]], List[str], Tuple[int, int]]:
    """
    Validate and unpack an EPUB into an in-memory map + ordered spine page paths.

    Returns (files_map, spine_paths, (default_viewport_w, default_viewport_h))
    where files_map maps normalized archive relative path -> (bytes, media_type).
    """
    if not raw_bytes:
        raise ValueError("EPUB-filen er tom.")

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"Ugyldig EPUB-arkiv: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FXL_ARCHIVE_ENTRIES:
            raise ValueError("EPUB-arkivet indeholder for mange filer.")

        total_uncompressed = 0
        raw_files: Dict[str, bytes] = {}
        for info in infos:
            if info.is_dir():
                continue
            norm = _normalize_zip_member_path(info.filename)
            if not norm:
                raise ValueError(f"Ugyldig intern EPUB-sti: {info.filename!r}")
            total_uncompressed += max(0, info.file_size)
            if total_uncompressed > MAX_FXL_UNCOMPRESSED_BYTES:
                raise ValueError("EPUB-arkivets udpakkede størrelse overstiger grænsen (250 MB).")
            data = zf.read(info.filename)
            total_uncompressed += max(0, len(data) - max(0, info.file_size))
            if total_uncompressed > MAX_FXL_UNCOMPRESSED_BYTES:
                raise ValueError("EPUB-arkivets udpakkede størrelse overstiger grænsen (250 MB).")
            raw_files[norm] = data

        opf_path = _find_opf_path(zf)
        if not opf_path or opf_path not in raw_files:
            raise ValueError("Kunne ikke finde OPF-manifestet i EPUB-filen.")

    opf_dir = posixpath.dirname(opf_path)
    try:
        opf_root = ET.fromstring(raw_files[opf_path])
    except Exception as exc:
        raise ValueError(f"Kunne ikke fortolke OPF XML: {exc}") from exc

    manifest: Dict[str, Tuple[str, str]] = {}
    manifest_mimes_by_path: Dict[str, str] = {}
    spine_ids: List[str] = []

    for elem in opf_root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag == "item":
            item_id = (elem.attrib.get("id") or "").strip()
            href = urllib.parse.unquote((elem.attrib.get("href") or "").strip())
            media_type = (elem.attrib.get("media-type") or "").strip()
            if not href:
                continue
            joined = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else posixpath.normpath(href)
            norm_href = _normalize_zip_member_path(joined)
            if not norm_href:
                continue
            if item_id:
                manifest[item_id] = (norm_href, media_type)
            manifest_mimes_by_path[norm_href] = media_type
        elif tag == "itemref":
            idref = (elem.attrib.get("idref") or "").strip()
            if idref:
                spine_ids.append(idref)

    files_map: Dict[str, Tuple[bytes, str]] = {
        path: (data, _guess_mime(path, manifest_mimes_by_path.get(path, "")))
        for path, data in raw_files.items()
    }

    spine_paths: List[str] = []
    for idref in spine_ids:
        entry = manifest.get(idref)
        if not entry:
            continue
        href, _ = entry
        if href in files_map:
            spine_paths.append(href)

    if not spine_paths:
        raise ValueError("EPUB-filen har ingen læsbare sider i spine.")

    default_vw, default_vh = DEFAULT_VIEWPORT_WIDTH, DEFAULT_VIEWPORT_HEIGHT
    for page_path in spine_paths[:5]:
        dims = parse_viewport_dimensions(files_map[page_path][0])
        if dims:
            default_vw, default_vh = dims
            break

    return files_map, spine_paths, (default_vw, default_vh)


def find_chromium_executable() -> Optional[str]:
    """Locate system Chromium binary for Playwright inside Docker or host."""
    env_path = (os.environ.get("CHROMIUM_EXECUTABLE_PATH") or "").strip()
    if env_path and Path(env_path).is_file():
        return env_path

    for candidate in (
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def detect_content_bbox_norm(
    image_bytes: bytes,
    diff_threshold: int = 12,
) -> Optional[Tuple[float, float, float, float]]:
    """
    Detect the normalized content bounding box (x0, y0, x1, y1) in [0.0, 1.0]
    using top-left coordinates from a rendered page screenshot.
    """
    from PIL import Image, ImageChops

    with Image.open(io.BytesIO(image_bytes)) as opened:
        img = opened.convert("RGB")
    w, h = img.size
    if w < 10 or h < 10:
        return None

    corners = [
        img.getpixel((0, 0)),
        img.getpixel((w - 1, 0)),
        img.getpixel((0, h - 1)),
        img.getpixel((w - 1, h - 1)),
    ]
    bg_color = tuple(
        int((sorted_c[1] + sorted_c[2]) // 2)
        for sorted_c in (sorted(c[ch] for c in corners) for ch in range(3))
    )

    bg_img = Image.new("RGB", (w, h), bg_color)
    diff = ImageChops.difference(img, bg_img).convert("L")
    mask = diff.point(lambda v: 255 if v > diff_threshold else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return None

    return (bbox[0] / w, bbox[1] / h, bbox[2] / w, bbox[3] / h)


def compute_unified_crop_boxes(
    page_bboxes: List[Optional[Tuple[float, float, float, float]]],
    page_sizes: List[Tuple[int, int]],
    padding_ratio: float = 0.015,
    full_bleed_margin_threshold: float = 0.02,
    min_trim_savings: float = 0.03,
) -> List[Optional[Tuple[float, float, float, float]]]:
    """
    Compute non-destructive normalized CropBox tuples per page, grouped by page size.

    Full-bleed pages return None (keep full MediaBox). Content and blank pages share
    the union with the size-group's common body frame plus safety padding.
    """

    def _is_full_bleed(bbox: Tuple[float, float, float, float]) -> bool:
        x0, y0, x1, y1 = bbox
        touches_edges = (
            x0 < full_bleed_margin_threshold
            and x1 > 1.0 - full_bleed_margin_threshold
            and y0 < full_bleed_margin_threshold
            and y1 > 1.0 - full_bleed_margin_threshold
        )
        area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        return touches_edges or area >= 0.94

    body_bboxes_by_size: Dict[Tuple[int, int], Optional[Tuple[float, float, float, float]]] = {}
    for bbox, size_key in zip(page_bboxes, page_sizes):
        if bbox is None or _is_full_bleed(bbox):
            continue
        existing = body_bboxes_by_size.get(size_key)
        if existing is None:
            body_bboxes_by_size[size_key] = bbox
        else:
            body_bboxes_by_size[size_key] = (
                min(existing[0], bbox[0]),
                min(existing[1], bbox[1]),
                max(existing[2], bbox[2]),
                max(existing[3], bbox[3]),
            )

    results: List[Optional[Tuple[float, float, float, float]]] = []
    for bbox, size_key in zip(page_bboxes, page_sizes):
        if bbox is not None and _is_full_bleed(bbox):
            results.append(None)
            continue

        body_bbox = body_bboxes_by_size.get(size_key)
        if bbox is None:
            if body_bbox is None:
                results.append(None)
                continue
            ux0, uy0, ux1, uy1 = body_bbox
        elif body_bbox is not None:
            ux0 = min(bbox[0], body_bbox[0])
            uy0 = min(bbox[1], body_bbox[1])
            ux1 = max(bbox[2], body_bbox[2])
            uy1 = max(bbox[3], body_bbox[3])
        else:
            ux0, uy0, ux1, uy1 = bbox

        cx0 = max(0.0, ux0 - padding_ratio)
        cy0 = max(0.0, uy0 - padding_ratio)
        cx1 = min(1.0, ux1 + padding_ratio)
        cy1 = min(1.0, uy1 + padding_ratio)

        if (cx1 - cx0) < 0.15 or (cy1 - cy0) < 0.15:
            results.append(None)
            continue
        if (cx1 - cx0) > 1.0 - min_trim_savings and (cy1 - cy0) > 1.0 - min_trim_savings:
            results.append(None)
            continue

        results.append((cx0, cy0, cx1, cy1))

    return results


def apply_crop_box_to_pdf_page(
    pdf_page,
    norm_crop_box: Tuple[float, float, float, float],
) -> None:
    """Apply a normalized top-left CropBox onto a pypdf PageObject without altering MediaBox."""
    from pypdf.generic import RectangleObject

    mb_left = float(pdf_page.mediabox.left)
    mb_bottom = float(pdf_page.mediabox.bottom)
    mb_width = float(pdf_page.mediabox.width)
    mb_height = float(pdf_page.mediabox.height)

    nx0, ny_top, nx1, ny_bottom = norm_crop_box
    llx = mb_left + nx0 * mb_width
    urx = mb_left + nx1 * mb_width
    lly = mb_bottom + (1.0 - ny_bottom) * mb_height
    ury = mb_bottom + (1.0 - ny_top) * mb_height

    if urx > llx and ury > lly:
        pdf_page.cropbox = RectangleObject((llx, lly, urx, ury))


class FxlConverterService:
    """Renders Fixed-Layout EPUB pages offline via Headless Chromium into PDF or CBZ."""

    def __init__(self) -> None:
        self._lock = asyncio.Semaphore(1)

    async def convert_epub(
        self,
        raw_bytes: bytes,
        output_format: str = "pdf",
        jpeg_quality: int = 88,
        crop_margins: bool = True,
    ) -> FxlConvertResult:
        """Render all spine pages of an FXL EPUB into PDF (selectable text) or CBZ."""
        fmt = (output_format or "pdf").strip().lower()
        if fmt not in ("pdf", "cbz"):
            raise ValueError("Formatet skal være 'pdf' eller 'cbz'.")

        t0 = time.monotonic()
        files_map, spine_paths, (default_vw, default_vh) = extract_spine_pages(raw_bytes)
        lower_map = {k.lower(): k for k in files_map}

        async with self._lock:
            from playwright.async_api import async_playwright

            pdf_writer = None
            pdf_reader_cls = None
            cbz_buf: Optional[io.BytesIO] = None
            cbz_zip: Optional[zipfile.ZipFile] = None

            if fmt == "pdf":
                from pypdf import PdfReader, PdfWriter

                pdf_reader_cls = PdfReader
                pdf_writer = PdfWriter()
            else:
                cbz_buf = io.BytesIO()
                cbz_zip = zipfile.ZipFile(cbz_buf, "w", compression=zipfile.ZIP_STORED)

            executable_path = find_chromium_executable()
            launch_kwargs: Dict[str, object] = {
                "headless": True,
                "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
            }
            if executable_path:
                launch_kwargs["executable_path"] = executable_path

            async with async_playwright() as p:
                browser = await p.chromium.launch(**launch_kwargs)
                try:
                    context = await browser.new_context(
                        viewport={"width": default_vw, "height": default_vh},
                        device_scale_factor=1,
                        java_script_enabled=False,
                    )

                    async def _handle_route(route) -> None:
                        req_url = route.request.url
                        if not req_url.startswith("http://epub.local/"):
                            await route.abort()
                            return
                        parsed = urllib.parse.urlsplit(req_url)
                        rel_path = urllib.parse.unquote(parsed.path).lstrip("/")
                        norm_path = _normalize_zip_member_path(rel_path)
                        if not norm_path:
                            await route.abort()
                            return
                        matched_key = norm_path if norm_path in files_map else lower_map.get(norm_path.lower())
                        if not matched_key:
                            await route.abort()
                            return
                        body, mime = files_map[matched_key]
                        await route.fulfill(status=200, content_type=mime, body=body)

                    await context.route("**/*", _handle_route)
                    page = await context.new_page()

                    current_vw, current_vh = default_vw, default_vh
                    rendered_pages = 0
                    page_bboxes: List[Optional[Tuple[float, float, float, float]]] = []
                    page_sizes: List[Tuple[int, int]] = []

                    for idx, spine_path in enumerate(spine_paths, start=1):
                        dims = parse_viewport_dimensions(files_map[spine_path][0])
                        page_vw, page_vh = dims if dims else (default_vw, default_vh)
                        if (page_vw, page_vh) != (current_vw, current_vh):
                            await page.set_viewport_size({"width": page_vw, "height": page_vh})
                            current_vw, current_vh = page_vw, page_vh

                        target_url = "http://epub.local/" + urllib.parse.quote(spine_path, safe="/-_.~")
                        await page.goto(target_url, wait_until="networkidle", timeout=30000)

                        if fmt == "pdf":
                            assert pdf_writer is not None and pdf_reader_cls is not None
                            chunk = await page.pdf(
                                width=f"{page_vw}px",
                                height=f"{page_vh}px",
                                print_background=True,
                                margin={"top": "0px", "right": "0px", "bottom": "0px", "left": "0px"},
                                prefer_css_page_size=False,
                            )
                            reader = pdf_reader_cls(io.BytesIO(chunk))
                            if len(reader.pages) > 0:
                                # FXL spine items represent one fixed page; take page 0 to prevent
                                # 1px rounding spill from creating blank trailing pages.
                                pdf_writer.add_page(reader.pages[0])
                                rendered_pages += 1
                                if crop_margins:
                                    bbox: Optional[Tuple[float, float, float, float]] = None
                                    try:
                                        shot_bytes = await page.screenshot(type="png", full_page=False)
                                        bbox = detect_content_bbox_norm(shot_bytes)
                                    except Exception as exc:
                                        logger.warning(
                                            "Kunne ikke måle indholdsramme på side %d (%s): %s",
                                            idx,
                                            spine_path,
                                            exc,
                                        )
                                    page_bboxes.append(bbox)
                                    page_sizes.append((page_vw, page_vh))
                        else:
                            assert cbz_zip is not None
                            img_bytes = await page.screenshot(
                                type="jpeg",
                                quality=jpeg_quality,
                                full_page=False,
                            )
                            cbz_zip.writestr(f"{idx:04d}.jpg", img_bytes)
                            rendered_pages += 1

                    await context.close()
                finally:
                    await browser.close()

            if fmt == "pdf":
                assert pdf_writer is not None
                if crop_margins and len(pdf_writer.pages) == len(page_bboxes):
                    crop_boxes = compute_unified_crop_boxes(page_bboxes, page_sizes)
                    for page_idx, (pdf_page, crop_box) in enumerate(zip(pdf_writer.pages, crop_boxes), start=1):
                        if crop_box is None:
                            continue
                        try:
                            apply_crop_box_to_pdf_page(pdf_page, crop_box)
                        except Exception as exc:
                            logger.warning("Kunne ikke anvende CropBox på side %d: %s", page_idx, exc)
                out_buf = io.BytesIO()
                pdf_writer.write(out_buf)
                output_bytes = out_buf.getvalue()
            else:
                assert cbz_zip is not None and cbz_buf is not None
                cbz_zip.close()
                output_bytes = cbz_buf.getvalue()

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return FxlConvertResult(
            output_bytes=output_bytes,
            output_format=fmt,
            page_count=rendered_pages,
            viewport_width=default_vw,
            viewport_height=default_vh,
            processing_ms=elapsed_ms,
        )
