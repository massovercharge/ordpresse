import asyncio
from collections import OrderedDict
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
from typing import Any
from bs4 import BeautifulSoup
import httpx

from ordpresse.net_security import (
    SSRFError,
    safe_httpx_get,
    safe_httpx_open_stream,
    validate_outbound_url,
)
from ordpresse.services.metadata_enrichment import (
    BookMetadataEnricher,
    extract_isbn_from_text,
    normalize_pages,
)

_REAL_HTTPX_GET = httpx.AsyncClient.get
MAX_SEARCH_CACHE_ENTRIES = 500
MAX_DIRECT_DOWNLOAD_ENTRIES = 2000
MAX_PROBE_BYTES = 65_536
MAX_PAGE_BYTES = 2 * 1024 * 1024

LIBGEN_CANDIDATES = [
    "https://libgen.li",
    "https://libgen.la",
    "https://libgen.bz",
    "https://libgen.vg",
    "https://libgen.gl",
    "https://libgen.gs",
    "https://libgen.is",
    "https://libgen.rs",
]

WELIB_CANDIDATES = [
    "https://welib.org",
    "https://welib.st",
    "https://welib.gl",
]

ANNAS_CANDIDATES = [
    "https://annas-archive.pk",
    "https://annas-archive.gl",
    "https://annas-archive.gd",
    "https://annas-archive.se",
    "https://annas-archive.org",
]

GUTENDEX_CANDIDATES = [
    "https://gutendex.com",
]

ARCHIVE_CANDIDATES = [
    "https://archive.org",
]

SUPPORTED_SOURCES = ("libgen", "welib", "annas", "gutenberg", "archive")
SOURCE_PRIORITY: dict[str, int] = {
    "libgen": 0,
    "welib": 1,
    "annas": 2,
    "gutenberg": 3,
    "archive": 4,
}

PARKING_MARKERS = (
    "this domain may be for sale",
    "sedoparking",
    "parked-content",
    "buy this domain",
    "domain has been seized",
    "this website has been seized",
    "permanently closed",
    "domain suspended",
)

CHALLENGE_MARKERS = (
    "just a moment...",
    "challenges.cloudflare.com",
    "cf-turnstile",
    "hcaptcha",
    "g-recaptcha",
    "verify you are human",
    "ddos-guard/js-challenge",
    "checking your browser",
)

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LIBGEN_LANG_CODES: dict[str, str] = {
    "danish": "dan", "da": "dan", "dan": "dan",
    "english": "eng", "en": "eng", "eng": "eng",
    "norwegian": "nor", "no": "nor", "nb": "nor", "nn": "nor", "nor": "nor",
    "swedish": "swe", "sv": "swe", "swe": "swe",
    "german": "ger", "de": "ger", "deu": "ger", "ger": "ger",
    "french": "fre", "fr": "fre", "fra": "fre", "fre": "fre",
    "spanish": "spa", "sp": "spa", "es": "spa", "spa": "spa",
    "italian": "ita", "it": "ita", "ita": "ita",
    "dutch": "dut", "nl": "dut", "nld": "dut", "dut": "dut",
    "polish": "pol", "pl": "pol", "pol": "pol",
    "russian": "rus", "ru": "rus", "rus": "rus",
    "arabic": "ara", "ar": "ara", "ara": "ara",
    "armenian": "arm", "hy": "arm", "hye": "arm", "arm": "arm",
    "azerbaijani": "aze", "az": "aze", "aze": "aze",
    "bengali": "ben", "bn": "ben", "ben": "ben",
    "chinese": "chi", "traditional chinese": "chi", "zh": "chi", "zho": "chi", "chi": "chi",
    "georgian": "geo", "ka": "geo", "kat": "geo", "geo": "geo",
    "greek": "gre", "el": "gre", "ell": "gre", "gre": "gre",
    "hindi": "hin", "hi": "hin", "hin": "hin",
    "indonesian": "ind", "id": "ind", "ind": "ind",
    "japanese": "jpn", "ja": "jpn", "jpn": "jpn",
    "korean": "kor", "ko": "kor", "kor": "kor",
    "malaysian": "may", "malay": "may", "ms": "may", "msa": "may", "may": "may",
    "pashto": "pus", "ps": "pus", "pus": "pus",
    "portuguese": "por", "pt": "por", "por": "por",
    "serbian": "srp", "sr": "srp", "srp": "srp",
    "telugu": "tel", "te": "tel", "tel": "tel",
    "thai": "tha", "th": "tha", "tha": "tha",
    "turkish": "tur", "tr": "tur", "tur": "tur",
    "ukrainian": "ukr", "uk": "ukr", "ukr": "ukr",
    "urdu": "urd", "ur": "urd", "urd": "urd",
    "vietnamese": "vie", "vi": "vie", "vie": "vie",
}

ISO2_LANG_CODES: dict[str, str] = {
    "danish": "da", "da": "da", "dan": "da",
    "english": "en", "en": "en", "eng": "en",
    "norwegian": "no", "no": "no", "nb": "no", "nn": "no", "nor": "no",
    "swedish": "sv", "sv": "sv", "swe": "sv",
    "german": "de", "de": "de", "deu": "de", "ger": "de",
    "french": "fr", "fr": "fr", "fra": "fr", "fre": "fr",
    "spanish": "es", "sp": "es", "es": "es", "spa": "es",
    "italian": "it", "it": "it", "ita": "it",
    "dutch": "nl", "nl": "nl", "nld": "nl", "dut": "nl",
    "polish": "pl", "pl": "pl", "pol": "pl",
    "russian": "ru", "ru": "ru", "rus": "ru",
    "portuguese": "pt", "pt": "pt", "por": "pt",
    "arabic": "ar", "ar": "ar", "ara": "ar",
    "armenian": "hy", "hy": "hy", "hye": "hy", "arm": "hy",
    "azerbaijani": "az", "az": "az", "aze": "az",
    "bengali": "bn", "bn": "bn", "ben": "bn",
    "chinese": "zh", "traditional chinese": "zh", "zh": "zh", "zho": "zh", "chi": "zh",
    "georgian": "ka", "ka": "ka", "kat": "ka", "geo": "ka",
    "greek": "el", "el": "el", "ell": "el", "gre": "el",
    "hindi": "hi", "hi": "hi", "hin": "hi",
    "indonesian": "id", "id": "id", "ind": "id",
    "japanese": "ja", "ja": "ja", "jpn": "ja",
    "korean": "ko", "ko": "ko", "kor": "ko",
    "malaysian": "ms", "malay": "ms", "ms": "ms", "msa": "ms", "may": "ms",
    "pashto": "ps", "ps": "ps", "pus": "ps",
    "serbian": "sr", "sr": "sr", "srp": "sr",
    "telugu": "te", "te": "te", "tel": "te",
    "thai": "th", "th": "th", "tha": "th",
    "turkish": "tr", "tr": "tr", "tur": "tr",
    "ukrainian": "uk", "uk": "uk", "ukr": "uk",
    "urdu": "ur", "ur": "ur", "urd": "ur",
    "vietnamese": "vi", "vi": "vi", "vie": "vi",
}

LANG_DISPLAY_NAMES: dict[str, str] = {
    "da": "Danish", "dan": "Danish", "danish": "Danish",
    "en": "English", "eng": "English", "english": "English",
    "no": "Norwegian", "nb": "Norwegian", "nn": "Norwegian", "nor": "Norwegian", "norwegian": "Norwegian",
    "sv": "Swedish", "swe": "Swedish", "swedish": "Swedish",
    "de": "German", "deu": "German", "ger": "German", "german": "German",
    "fr": "French", "fra": "French", "fre": "French", "french": "French",
    "es": "Spanish", "sp": "Spanish", "spa": "Spanish", "spanish": "Spanish",
    "it": "Italian", "ita": "Italian", "italian": "Italian",
    "nl": "Dutch", "nld": "Dutch", "dut": "Dutch", "dutch": "Dutch",
    "pl": "Polish", "pol": "Polish", "polish": "Polish",
    "ru": "Russian", "rus": "Russian", "russian": "Russian",
    "pt": "Portuguese", "por": "Portuguese", "portuguese": "Portuguese",
    "ar": "Arabic", "ara": "Arabic", "arabic": "Arabic",
    "hy": "Armenian", "hye": "Armenian", "arm": "Armenian", "armenian": "Armenian",
    "az": "Azerbaijani", "aze": "Azerbaijani", "azerbaijani": "Azerbaijani",
    "bn": "Bengali", "ben": "Bengali", "bengali": "Bengali",
    "zh": "Chinese", "zho": "Chinese", "chi": "Chinese", "chinese": "Chinese", "traditional chinese": "Chinese",
    "ka": "Georgian", "kat": "Georgian", "geo": "Georgian", "georgian": "Georgian",
    "el": "Greek", "ell": "Greek", "gre": "Greek", "greek": "Greek",
    "hi": "Hindi", "hin": "Hindi", "hindi": "Hindi",
    "id": "Indonesian", "ind": "Indonesian", "indonesian": "Indonesian",
    "ja": "Japanese", "jpn": "Japanese", "japanese": "Japanese",
    "ko": "Korean", "kor": "Korean", "korean": "Korean",
    "ms": "Malay", "msa": "Malay", "may": "Malay", "malay": "Malay", "malaysian": "Malay",
    "ps": "Pashto", "pus": "Pashto", "pashto": "Pashto",
    "sr": "Serbian", "srp": "Serbian", "serbian": "Serbian",
    "te": "Telugu", "tel": "Telugu", "telugu": "Telugu",
    "th": "Thai", "tha": "Thai", "thai": "Thai",
    "tr": "Turkish", "tur": "Turkish", "turkish": "Turkish",
    "uk": "Ukrainian", "ukr": "Ukrainian", "ukrainian": "Ukrainian",
    "ur": "Urdu", "urd": "Urdu", "urdu": "Urdu",
    "vi": "Vietnamese", "vie": "Vietnamese", "vietnamese": "Vietnamese",
}

_GUTENBERG_FORMAT_MIMES: dict[str, tuple[str, ...]] = {
    "epub": ("application/epub+zip",),
    "mobi": ("application/x-mobipocket-ebook",),
    "azw3": ("application/x-mobipocket-ebook",),
    "txt": ("text/plain; charset=utf-8", "text/plain; charset=us-ascii", "text/plain"),
}

_ARCHIVE_FORMAT_TERMS: dict[str, str] = {
    "epub": "EPUB",
    "pdf": '"Text PDF"',
    "cbz": '"Comic Book ZIP"',
    "cbr": '"Comic Book RAR"',
    "djvu": "DjVu",
    "txt": "Text",
    "mobi": "Kindle",
}

_ARCHIVE_FORMAT_MATCHERS: dict[str, tuple[str, ...]] = {
    "epub": ("epub",),
    "pdf": ("text pdf", "pdf"),
    "cbz": ("comic book zip", "cbz"),
    "cbr": ("comic book rar", "cbr"),
    "djvu": ("djvu",),
    "txt": ("djvutxt", "text"),
    "mobi": ("kindle", "mobi"),
}

_LIBGEN_ROLE_TAG_RE = re.compile(
    r"\s*\((?:author|auth\.|aut|ill|ccp|edt|trl|ed\.|editor|translator)\)",
    re.IGNORECASE,
)

_BOOK_EXT_PATTERN = r"(epub|azw3|mobi|pdf|cbz|cbr|fb2|djvu)"
_DIRECT_BOOK_EXTS = (".epub", ".pdf", ".mobi", ".azw3", ".cbz", ".cbr", ".fb2", ".djvu")


def _resolve_candidates(env_var: str, defaults: list[str]) -> list[str]:
    """Build deduplicated candidate mirror list with validated env overrides first."""
    raw = os.getenv(env_var, "")
    out: list[str] = []
    seen: set[str] = set()

    if raw.strip():
        for part in raw.split(","):
            candidate = part.strip()
            if not candidate:
                continue
            if "://" not in candidate:
                candidate = f"https://{candidate}"
            candidate = candidate.rstrip("/")
            try:
                validated = validate_outbound_url(candidate, require_https=True, resolve_dns=False).rstrip("/")
            except SSRFError:
                continue
            key = validated.lower()
            if key not in seen:
                seen.add(key)
                out.append(validated)

    for default_url in defaults:
        cleaned = default_url.rstrip("/")
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _clean_libgen_author(raw: str) -> str:
    """Strip Libgen contributor role tags and messy '; ,' separators while preserving 'Last, First'."""
    text = str(raw or "").strip()
    if not text:
        return "Unknown Author"
    text = _LIBGEN_ROLE_TAG_RE.sub("", text)
    text = re.sub(r"\s*;\s*,\s*", "; ", text)
    text = re.sub(r"\s*,\s*;\s*", "; ", text)
    text = re.sub(r"(?:\s*;\s*)+", "; ", text)
    text = re.sub(r"\s+", " ", text).strip(" ;,")
    return text or "Unknown Author"


def _clean_libgen_language(raw: str) -> str:
    """Strip 'Undetermined'/'Unknown' noise from Libgen language strings."""
    text = str(raw or "").strip()
    if not text:
        return ""
    parts: list[str] = []
    seen: set[str] = set()
    for token in re.split(r"[;,]+", text):
        cleaned = re.sub(r"\s+", " ", token).strip()
        if not cleaned or cleaned.lower() in ("undetermined", "unknown", "n/a"):
            continue
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            parts.append(cleaned)
    return ", ".join(parts)


def _normalize_source_language(raw: Any) -> str:
    """Normalize language string or list from external sources into clean display labels."""
    tokens: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if item is not None:
                tokens.append(str(item))
    elif raw is not None:
        tokens.extend(re.split(r"[;,]+", str(raw)))

    parts: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        cleaned = re.sub(r"\s+", " ", tok).strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in ("undetermined", "unknown", "n/a", "und"):
            continue
        display = LANG_DISPLAY_NAMES.get(low, cleaned)
        disp_low = display.lower()
        if disp_low not in seen:
            seen.add(disp_low)
            parts.append(display)
    return ", ".join(parts)


def _has_challenge_or_block(
    status_code: int,
    headers: httpx.Headers,
    cookies: httpx.Cookies,
    body_lower: str,
) -> bool:
    """Detect anti-bot JS challenges, CAPTCHAs, DDoS-Guard, or block responses without bypassing them."""
    server_hdr = str(headers.get("server", "")).lower()
    if "ddos-guard" in server_hdr:
        return True
    if any(k.startswith("__ddg") for k in cookies.keys()):
        return True
    if any(k.lower() == "cf-mitigated" for k in headers.keys()):
        return True
    if any(marker in body_lower for marker in CHALLENGE_MARKERS):
        return True
    if status_code in (401, 403, 429) and any(
        m in body_lower for m in ("cloudflare", "captcha", "access denied", "forbidden", "rate limit", "ddos")
    ):
        return True
    return False


def _deterministic_md5(prefix: str) -> str:
    """Generate a deterministic 32-char lowercase hex MD5 for non-MD5 catalog sources."""
    return hashlib.md5(prefix.encode("utf-8")).hexdigest().lower()


def _unwrap_html_comments_with_md5(page_text: str) -> str:
    """Unwrap HTML comment blocks that contain '/md5/' lazy-rendered cards."""
    if "<!--" not in page_text or "/md5/" not in page_text:
        return page_text

    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1)
        if "/md5/" in inner:
            return inner
        return match.group(0)

    return re.sub(r"<!--(.*?)-->", _repl, page_text, flags=re.S)


def _sanitize_lucene_query(query: str) -> str:
    """Strip Lucene special operators from user queries for Internet Archive search."""
    cleaned = re.sub(r'[":()\[\]{}+\-!^~*?&|/\\]+', " ", query or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_formats(formats: list[str] | None) -> list[str]:
    """Flatten, normalize, and deduplicate requested book format extensions."""
    if not formats:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in formats:
        if not raw:
            continue
        for part in str(raw).split(","):
            fmt = part.strip().lstrip(".").lower()
            if not fmt or fmt == "all" or fmt in seen:
                continue
            seen.add(fmt)
            out.append(fmt)
    return out


def _match_language_filter(
    book_lang: str,
    target_langs: list[str],
    *,
    allow_empty: bool = True,
) -> bool:
    bl = (book_lang or "").strip().lower()
    if not bl:
        return allow_empty

    bl_tokens = [tok.strip() for tok in re.split(r"[,;/]+", bl) if tok.strip()]
    bl_canonical = {
        LANG_DISPLAY_NAMES.get(tok, "").lower()
        for tok in bl_tokens
    } - {""}
    bl_iso2 = {ISO2_LANG_CODES.get(tok, "") for tok in bl_tokens} - {""}
    bl_iso3 = {LIBGEN_LANG_CODES.get(tok, "") for tok in bl_tokens} - {""}

    for tl_raw in target_langs:
        tl = tl_raw.strip().lower()
        if not tl:
            continue
        target_disp = LANG_DISPLAY_NAMES.get(tl, "").lower()
        target_iso2 = ISO2_LANG_CODES.get(tl, "")
        target_iso3 = LIBGEN_LANG_CODES.get(tl, "")
        if target_disp and target_disp in bl_canonical:
            return True
        if target_iso2 and target_iso2 in bl_iso2:
            return True
        if target_iso3 and target_iso3 in bl_iso3:
            return True
        if target_iso3 and target_iso3 in bl:
            return True
        if target_iso2 and any(tok == target_iso2 for tok in bl_tokens):
            return True
        if tl in bl:
            return True
    return False


class MirrorProberService:
    def __init__(self, ttl_seconds: int = 3600, timeout: float = 3.5) -> None:
        self.ttl_seconds = ttl_seconds
        self.timeout = timeout
        self._cache: dict[str, Any] | None = None
        self._last_updated: float = 0.0
        self._lock = asyncio.Lock()
        self._backoff_until: dict[str, float] = {}
        self._fail_counts: dict[str, int] = {}
        self._search_cache: OrderedDict[str, tuple[Any, ...]] = OrderedDict()
        self._direct_downloads: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _register_direct_downloads_batch(
        self,
        items: list[tuple[str, dict[str, Any]]],
        *,
        persist_db: bool = True,
    ) -> None:
        to_persist: list[tuple[str, dict[str, Any]]] = []
        for raw_md5, info in items:
            key = (raw_md5 or "").strip().lower()
            if not key:
                continue
            payload = dict(info)
            existing = self._direct_downloads.get(key)
            while len(self._direct_downloads) >= MAX_DIRECT_DOWNLOAD_ENTRIES:
                self._direct_downloads.popitem(last=False)
            self._direct_downloads[key] = payload
            self._direct_downloads.move_to_end(key)
            if persist_db and existing != payload:
                to_persist.append((key, payload))
        if not to_persist:
            return
        try:
            from ordpresse.db import Database

            with Database() as db:
                for key, payload in to_persist:
                    db.save_direct_download(key, str(payload.get("source") or ""), payload)
        except Exception:
            pass

    def _register_direct_download(self, md5: str, info: dict[str, Any]) -> None:
        self._register_direct_downloads_batch([(md5, info)], persist_db=True)

    async def _fetch_bounded(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        follow_redirects: bool = True,
        max_bytes: int = MAX_PAGE_BYTES,
        truncate_only: bool = False,
    ) -> tuple[int, httpx.Headers, httpx.Cookies, str, str]:
        """Fetch URL text with SSRF per-hop redirect guard and an upper byte bound."""
        if httpx.AsyncClient.get is not _REAL_HTTPX_GET:
            if follow_redirects:
                resp = await safe_httpx_get(client, url, resolve_dns=False)
            else:
                safe_url = validate_outbound_url(url, resolve_dns=False)
                resp = await client.get(safe_url, follow_redirects=False)
            try:
                final_url = str(resp.url)
            except RuntimeError:
                final_url = url
            try:
                cookies = resp.cookies
            except RuntimeError:
                cookies = httpx.Cookies()
            return resp.status_code, resp.headers, cookies, final_url, resp.text[:max_bytes]

        stream_cm = None
        stream_exc: tuple[Any, Any, Any] = (None, None, None)
        try:
            if follow_redirects:
                stream_cm, resp = await safe_httpx_open_stream(client, url)
            else:
                safe_url = await asyncio.to_thread(validate_outbound_url, url, resolve_dns=True)
                stream_cm = client.stream("GET", safe_url)
                resp = await stream_cm.__aenter__()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes(chunk_size=16384):
                remaining = max_bytes - total
                if remaining <= 0:
                    if not truncate_only:
                        raise ValueError(f"Svar fra {url} overstiger {max_bytes} bytes.")
                    break
                if len(chunk) > remaining:
                    if not truncate_only:
                        raise ValueError(f"Svar fra {url} overstiger {max_bytes} bytes.")
                    chunks.append(chunk[:remaining])
                    total += remaining
                    break
                chunks.append(chunk)
                total += len(chunk)
            encoding = resp.encoding or "utf-8"
            text = b"".join(chunks).decode(encoding, errors="replace")
            return resp.status_code, resp.headers, resp.cookies, str(resp.url), text
        except BaseException as exc:
            stream_exc = (type(exc), exc, exc.__traceback__)
            raise
        finally:
            if stream_cm is not None:
                await stream_cm.__aexit__(*stream_exc)

    def _is_parked(self, body_lower: str) -> bool:
        return any(marker in body_lower for marker in PARKING_MARKERS)

    def _record_failure(self, url: str) -> None:
        count = self._fail_counts.get(url, 0) + 1
        self._fail_counts[url] = count
        backoff_seconds = min(900 * (2 ** (count - 1)), 14400)
        self._backoff_until[url] = time.time() + backoff_seconds

    def _record_success(self, url: str) -> None:
        self._fail_counts.pop(url, None)
        self._backoff_until.pop(url, None)

    async def _probe_libgen(self, client: httpx.AsyncClient, base_url: str) -> dict[str, Any] | None:
        if time.time() < self._backoff_until.get(base_url, 0):
            return None
        start = time.perf_counter()
        try:
            status_code, _, _, _, text = await self._fetch_bounded(
                client,
                f"{base_url}/",
                follow_redirects=True,
                max_bytes=MAX_PROBE_BYTES,
                truncate_only=True,
            )
            latency_ms = round((time.perf_counter() - start) * 1000)
            body_lower = text[:8192].lower()
            if status_code == 200 and not self._is_parked(body_lower):
                if any(marker in body_lower for marker in ("libgen", "tablelibgen", "edition.php", "library genesis")):
                    self._record_success(base_url)
                    return {"url": base_url, "latency_ms": latency_ms, "healthy": True}
        except Exception:
            pass
        self._record_failure(base_url)
        return None

    async def _probe_welib(self, client: httpx.AsyncClient, base_url: str) -> dict[str, Any] | None:
        if time.time() < self._backoff_until.get(base_url, 0):
            return None
        start = time.perf_counter()
        try:
            status_code, headers, cookies, _, text = await self._fetch_bounded(
                client,
                base_url,
                follow_redirects=False,
                max_bytes=MAX_PROBE_BYTES,
                truncate_only=True,
            )
            latency_ms = round((time.perf_counter() - start) * 1000)
            body_lower = text[:8192].lower()
            if self._is_parked(body_lower):
                self._record_failure(base_url)
                return None

            is_ddg = _has_challenge_or_block(status_code, headers, cookies, body_lower)

            if status_code == 200 and any(marker in body_lower for marker in ("welib", "/search", "/md5/")):
                self._record_success(base_url)
                return {
                    "url": base_url,
                    "latency_ms": latency_ms,
                    "healthy": True,
                    "ddos_guard": is_ddg,
                }

            if is_ddg and status_code in (200, 302, 403):
                self._record_success(base_url)
                return {
                    "url": base_url,
                    "latency_ms": latency_ms,
                    "healthy": True,
                    "ddos_guard": True,
                }
        except Exception:
            pass
        self._record_failure(base_url)
        return None

    async def _probe_annas(self, client: httpx.AsyncClient, base_url: str) -> dict[str, Any] | None:
        if time.time() < self._backoff_until.get(base_url, 0):
            return None
        start = time.perf_counter()
        try:
            status_code, headers, cookies, _, text = await self._fetch_bounded(
                client,
                base_url,
                follow_redirects=False,
                max_bytes=MAX_PROBE_BYTES,
                truncate_only=True,
            )
            latency_ms = round((time.perf_counter() - start) * 1000)
            body_lower = text[:8192].lower()
            server_hdr = headers.get("server", "").lower()
            is_ddg = "ddos-guard" in server_hdr or any(
                k.startswith("__ddg") for k in cookies.keys()
            )

            if self._is_parked(body_lower):
                self._record_failure(base_url)
                return None

            if status_code == 200 and ("anna" in body_lower or "/search" in body_lower):
                self._record_success(base_url)
                return {
                    "url": base_url,
                    "latency_ms": latency_ms,
                    "healthy": True,
                    "ddos_guard": is_ddg,
                }

            if is_ddg and status_code in (200, 302, 403):
                self._record_success(base_url)
                return {
                    "url": base_url,
                    "latency_ms": latency_ms,
                    "healthy": True,
                    "ddos_guard": True,
                }
        except Exception:
            pass
        self._record_failure(base_url)
        return None

    async def _probe_gutenberg(self, client: httpx.AsyncClient, base_url: str) -> dict[str, Any] | None:
        if time.time() < self._backoff_until.get(base_url, 0):
            return None
        start = time.perf_counter()
        try:
            status_code, _, _, _, text = await self._fetch_bounded(
                client,
                f"{base_url}/books?ids=84",
                follow_redirects=True,
                max_bytes=MAX_PROBE_BYTES,
                truncate_only=True,
            )
            latency_ms = round((time.perf_counter() - start) * 1000)
            body_lower = text[:8192].lower()
            if status_code == 200 and "results" in body_lower and not self._is_parked(body_lower):
                self._record_success(base_url)
                return {"url": base_url, "latency_ms": latency_ms, "healthy": True}
        except Exception:
            pass
        self._record_failure(base_url)
        return None

    async def _probe_archive(self, client: httpx.AsyncClient, base_url: str) -> dict[str, Any] | None:
        if time.time() < self._backoff_until.get(base_url, 0):
            return None
        start = time.perf_counter()
        try:
            status_code, _, _, _, text = await self._fetch_bounded(
                client,
                f"{base_url}/advancedsearch.php?q=identifier:aliceinwonderlan00carr&fl[]=identifier&rows=1&output=json",
                follow_redirects=True,
                max_bytes=MAX_PROBE_BYTES,
                truncate_only=True,
            )
            latency_ms = round((time.perf_counter() - start) * 1000)
            body_lower = text[:8192].lower()
            if status_code == 200 and "response" in body_lower and not self._is_parked(body_lower):
                self._record_success(base_url)
                return {"url": base_url, "latency_ms": latency_ms, "healthy": True}
        except Exception:
            pass
        self._record_failure(base_url)
        return None

    async def get_mirrors(self, force_refresh: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force_refresh and self._cache and (now - self._last_updated) < self.ttl_seconds:
            return self._cache

        async with self._lock:
            if not force_refresh and self._cache and (time.time() - self._last_updated) < self.ttl_seconds:
                return self._cache

            if force_refresh:
                self._backoff_until.clear()
                self._fail_counts.clear()

            libgen_candidates = _resolve_candidates("ORDPRESSE_LIBGEN_MIRRORS", LIBGEN_CANDIDATES)
            welib_candidates = _resolve_candidates("ORDPRESSE_WELIB_MIRRORS", WELIB_CANDIDATES)
            annas_candidates = _resolve_candidates("ORDPRESSE_ANNAS_MIRRORS", ANNAS_CANDIDATES)
            gutenberg_candidates = _resolve_candidates("ORDPRESSE_GUTENDEX_MIRRORS", GUTENDEX_CANDIDATES)
            archive_candidates = _resolve_candidates("ORDPRESSE_ARCHIVE_MIRRORS", ARCHIVE_CANDIDATES)

            async with httpx.AsyncClient(
                timeout=self.timeout,
                headers={"User-Agent": BROWSER_UA},
                verify=True,
                follow_redirects=False,
            ) as client:
                libgen_raw, welib_raw, annas_raw, gutenberg_raw, archive_raw = await asyncio.gather(
                    asyncio.gather(*(self._probe_libgen(client, u) for u in libgen_candidates)),
                    asyncio.gather(*(self._probe_welib(client, u) for u in welib_candidates)),
                    asyncio.gather(*(self._probe_annas(client, u) for u in annas_candidates)),
                    asyncio.gather(*(self._probe_gutenberg(client, u) for u in gutenberg_candidates)),
                    asyncio.gather(*(self._probe_archive(client, u) for u in archive_candidates)),
                )

            libgen_ok = sorted(
                [r for r in libgen_raw if r is not None],
                key=lambda x: x["latency_ms"],
            )
            welib_ok = sorted(
                [r for r in welib_raw if r is not None],
                key=lambda x: (x.get("ddos_guard", False), x["latency_ms"]),
            )
            annas_ok = sorted(
                [r for r in annas_raw if r is not None],
                key=lambda x: (x.get("ddos_guard", False), x["latency_ms"]),
            )
            gutenberg_ok = sorted(
                [r for r in gutenberg_raw if r is not None],
                key=lambda x: x["latency_ms"],
            )
            archive_ok = sorted(
                [r for r in archive_raw if r is not None],
                key=lambda x: x["latency_ms"],
            )

            libgen_sources = (
                libgen_ok
                if libgen_ok
                else [{"url": libgen_candidates[0], "latency_ms": 999, "healthy": False}]
            )
            flat_libgen = [m["url"] for m in libgen_sources]

            annas_sources = (
                annas_ok
                if annas_ok
                else [{"url": annas_candidates[0], "latency_ms": 999, "healthy": False, "ddos_guard": True}]
            )
            flat_annas = [m["url"] for m in annas_sources]

            welib_sources = (
                welib_ok
                if welib_ok
                else [{"url": welib_candidates[0], "latency_ms": 999, "healthy": False}]
            )
            flat_welib = [m["url"] for m in welib_ok]

            gutenberg_sources = (
                gutenberg_ok
                if gutenberg_ok
                else [{"url": gutenberg_candidates[0], "latency_ms": 999, "healthy": False}]
            )
            flat_gutenberg = [m["url"] for m in gutenberg_ok]

            archive_sources = (
                archive_ok
                if archive_ok
                else [{"url": archive_candidates[0], "latency_ms": 999, "healthy": False}]
            )
            flat_archive = [m["url"] for m in archive_ok]

            self._last_updated = time.time()
            self._cache = {
                "status": "ok",
                "updated_at": int(self._last_updated),
                "ttl_seconds": self.ttl_seconds,
                "sources": {
                    "libgen": libgen_sources,
                    "welib": welib_sources,
                    "annas": annas_sources,
                    "gutenberg": gutenberg_sources,
                    "archive": archive_sources,
                },
                "flat_mirrors": {
                    "libgen": flat_libgen,
                    "welib": flat_welib,
                    "annas": flat_annas,
                    "gutenberg": flat_gutenberg,
                    "archive": flat_archive,
                },
            }
            return self._cache

    def _parse_libgen_table(self, page_text: str, base_url: str, results: list[dict[str, Any]]) -> None:
        soup = BeautifulSoup(page_text, "html.parser")
        table = soup.find("table", {"id": "tablelibgen"}) or soup.find("table")
        if not table:
            return
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 8:
                continue
            md5_match = re.search(r"md5=([0-9a-fA-F]{32})", str(tr))
            if not md5_match:
                continue
            md5 = md5_match.group(1).lower()
            if any(r["md5"] == md5 for r in results):
                continue
            title_a = tds[0].find("a", href=re.compile(r"edition\.php"))
            title = title_a.get_text(strip=True) if title_a else tds[0].get_text(strip=True)
            title = re.sub(r"\s+", " ", title).strip()

            series = ""
            series_a = tds[0].find("a", href=re.compile(r"series\.php"))
            if series_a:
                series_base = re.sub(r"\s+", " ", series_a.get_text(" ", strip=True)).strip()
                vol_suffix = ""
                nxt = series_a.next_sibling
                if isinstance(nxt, str):
                    m_vol = re.match(r"^\s*([№#]\s*\d+)", nxt)
                    if m_vol:
                        vol_suffix = " " + re.sub(r"\s+", "", m_vol.group(1))
                series = f"{series_base}{vol_suffix}".strip()

            isbn = extract_isbn_from_text(tds[0].get_text(" ", strip=True))

            raw_author = tds[1].get_text(strip=True) if len(tds) > 1 else "Unknown Author"
            author = _clean_libgen_author(raw_author)

            publisher = tds[2].get_text(strip=True) if len(tds) > 2 else ""
            year = tds[3].get_text(strip=True) if len(tds) > 3 else ""
            raw_lang = tds[4].get_text(strip=True) if len(tds) > 4 else ""
            lang = _clean_libgen_language(raw_lang)
            raw_pages = tds[5].get_text(strip=True) if len(tds) > 5 else ""
            parsed_pages = normalize_pages(raw_pages)
            pages: int | str = parsed_pages if parsed_pages > 0 else ""
            size = tds[6].get_text(strip=True) if len(tds) > 6 else ""
            ext = tds[7].get_text(strip=True).lower() if len(tds) > 7 else "epub"

            results.append({
                "title": title or "Unknown Title",
                "author": author or "Unknown Author",
                "year": year,
                "format": ext,
                "extension": ext,
                "size": size,
                "language": lang,
                "lang": lang,
                "pages": pages,
                "publisher": publisher,
                "series": series,
                "isbn": isbn,
                "md5": md5,
                "source": "libgen",
                "download": "lgli",
                "mirror": base_url,
                "download_page": f"{base_url}/ads.php?md5={md5}",
            })

    def _parse_annas_like_html(
        self,
        page_text: str,
        base_url: str,
        source_name: str,
    ) -> list[dict[str, Any]]:
        """Parse WeLib / Anna's Archive HTML search pages (including commented lazy-rendered cards)."""
        if not page_text:
            return []
        unwrapped = _unwrap_html_comments_with_md5(page_text)
        soup = BeautifulSoup(unwrapped, "html.parser")
        results: list[dict[str, Any]] = []
        seen_md5s: set[str] = set()

        for anchor in soup.find_all("a", href=re.compile(r"/md5/([0-9a-fA-F]{32})")):
            href = str(anchor.get("href") or "")
            m_md5 = re.search(r"/md5/([0-9a-fA-F]{32})", href)
            if not m_md5:
                continue
            md5 = m_md5.group(1).lower()
            if md5 in seen_md5s:
                continue

            card = anchor
            parent = anchor.parent
            if parent is not None and parent.name in ("div", "li", "article", "section"):
                parent_md5s = {
                    m.group(1).lower()
                    for a in parent.find_all("a", href=re.compile(r"/md5/[0-9a-fA-F]{32}"))
                    if (m := re.search(r"/md5/([0-9a-fA-F]{32})", str(a.get("href") or "")))
                }
                if len(parent_md5s) == 1:
                    card = parent

            h3 = card.find("h3") or anchor.find("h3")
            title = ""
            if h3:
                title = re.sub(r"\s+", " ", h3.get_text(" ", strip=True)).strip()
            if not title:
                bold = card.find(["h2", "h4", "strong", "b"]) or anchor.find(["h2", "h4", "strong", "b"])
                if bold:
                    cand = re.sub(r"\s+", " ", bold.get_text(" ", strip=True)).strip()
                    if len(cand) >= 2:
                        title = cand
            if not title:
                anchor_text = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True)).strip()
                if anchor_text and not anchor_text.lower().startswith(("http", "/md5/")):
                    title = anchor_text
            if not title:
                lines = [ln.strip() for ln in card.get_text("\n", strip=True).splitlines() if ln.strip()]
                if lines:
                    title = re.sub(r"\s+", " ", lines[0]).strip()
            if not title:
                continue

            author = ""
            italic_el = (
                card.find(class_=re.compile(r"\bitalic\b"))
                or card.find(["i", "em"])
                or anchor.find(class_=re.compile(r"\bitalic\b"))
            )
            if italic_el:
                author = re.sub(r"\s+", " ", italic_el.get_text(" ", strip=True)).strip()
            if not author:
                lines = [ln.strip() for ln in card.get_text("\n", strip=True).splitlines() if ln.strip()]
                for ln in lines[1:]:
                    if re.search(r"\b\d+(?:\.\d+)?\s*[KMG]B\b", ln, re.I):
                        continue
                    if ln.lower().startswith(("http", "md5", "lgli", "zlib", "ia")):
                        continue
                    if len(ln) >= 2 and ln != title:
                        author = ln
                        break
            author = _clean_libgen_author(author) if author else "Unknown Author"

            plain = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
            plain_lower = plain.lower()
            meta_lower = plain_lower
            if title:
                meta_lower = re.sub(re.escape(title.lower()), " ", plain_lower, count=1)

            ext = "epub"
            m_ext = re.search(rf"(?:\.|,\s*|\s|\[){_BOOK_EXT_PATTERN}(?:\b|\])", meta_lower)
            if not m_ext:
                m_ext = re.search(rf"(?:\.|,\s*|\s|\[){_BOOK_EXT_PATTERN}(?:\b|\])", plain_lower)
            if m_ext:
                ext = m_ext.group(1).lower()

            size = ""
            m_size = re.search(r"(\d+(?:\.\d+)?\s*[KMG]B)", plain, re.I)
            if m_size:
                size = m_size.group(1).upper()

            year = ""
            for m_yr in re.findall(r"\b(\d{4})\b", plain):
                yr_num = int(m_yr)
                if 1450 <= yr_num <= 2100:
                    year = m_yr
                    break

            lang = ""
            m_bracket_lang = re.search(r"\[([a-zA-Z]{2,3})\]", plain)
            if m_bracket_lang:
                cand_lang = m_bracket_lang.group(1).lower()
                if cand_lang in LANG_DISPLAY_NAMES:
                    lang = LANG_DISPLAY_NAMES[cand_lang]
            if not lang:
                for name_key, disp_name in LANG_DISPLAY_NAMES.items():
                    if len(name_key) >= 4 and re.search(rf"\b{re.escape(name_key)}\b", meta_lower):
                        lang = disp_name
                        break

            isbn = extract_isbn_from_text(plain)

            cover = ""
            img = card.find("img", src=True)
            if img:
                src_raw = str(img.get("src") or "").strip()
                if src_raw and not src_raw.startswith("data:"):
                    cover_candidate = urllib.parse.urljoin(base_url.rstrip("/") + "/", src_raw)
                    try:
                        cover = validate_outbound_url(cover_candidate, resolve_dns=False)
                    except SSRFError:
                        cover = ""

            seen_md5s.add(md5)
            item: dict[str, Any] = {
                "title": title,
                "author": author or "Unknown Author",
                "year": year,
                "format": ext,
                "extension": ext,
                "size": size,
                "language": lang,
                "lang": lang,
                "pages": "",
                "publisher": "",
                "series": "",
                "isbn": isbn,
                "md5": md5,
                "source": source_name,
                "download": source_name,
                "mirror": base_url,
                "download_page": f"{base_url.rstrip('/')}/md5/{md5}",
            }
            if cover:
                item["cover"] = cover
            results.append(item)

        return results

    async def _search_libgen(
        self,
        client: httpx.AsyncClient,
        libgen_mirrors: list[str],
        cleaned_query: str,
        cat: str,
        clean_langs: list[str],
        clean_formats: list[str] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        if not libgen_mirrors:
            return True, []

        if cat in ("fiction", "book_fiction", "f"):
            topic_params = ["topics%5B%5D=f"]
        elif cat in ("nonfiction", "book_nonfiction", "non_fiction", "l"):
            topic_params = ["topics%5B%5D=l"]
        elif cat in ("comic", "book_comic", "comics", "c"):
            topic_params = ["topics%5B%5D=c"]
        elif cat in ("magazine", "magazines", "m"):
            topic_params = ["topics%5B%5D=m"]
        elif cat in ("article", "journal_article", "articles", "a"):
            topic_params = ["topics%5B%5D=a"]
        else:
            topic_params = ["topics%5B%5D=f", "topics%5B%5D=l"]

        lang_codes = list(dict.fromkeys(LIBGEN_LANG_CODES[l] for l in clean_langs if l in LIBGEN_LANG_CODES))
        fmts = clean_formats or []
        topics_qs = "&".join(topic_params)

        results: list[dict[str, Any]] = []
        seen_md5s: set[str] = set()
        overall_ok = False

        async def _fetch_one(s_url: str, base_url: str) -> tuple[bool, list[dict[str, Any]]]:
            for attempt in range(2):
                try:
                    status_code, _, _, _, page_text = await self._fetch_bounded(
                        client, s_url, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
                    )
                    if status_code == 200:
                        parsed: list[dict[str, Any]] = []
                        if "<tr" in page_text:
                            self._parse_libgen_table(page_text, base_url, parsed)
                        return True, parsed
                    if status_code not in (429, 500, 502, 503, 504):
                        return False, []
                except Exception:
                    pass
                if attempt == 0:
                    await asyncio.sleep(0.5)
            return False, []

        async def _fetch_and_parse(urls: list[str], base_url: str) -> bool:
            outcomes = await asyncio.gather(
                *(_fetch_one(s_url, base_url) for s_url in urls),
                return_exceptions=True,
            )
            all_ok = True
            for outcome in outcomes:
                if isinstance(outcome, Exception) or not isinstance(outcome, tuple):
                    all_ok = False
                    continue
                ok, parsed = outcome
                if not ok:
                    all_ok = False
                for item in parsed:
                    item_md5 = str(item.get("md5") or "").strip().lower()
                    if item_md5 and item_md5 in seen_md5s:
                        continue
                    if item_md5:
                        seen_md5s.add(item_md5)
                    results.append(item)
            return all_ok

        any_mirror_ok = False
        for base_url in libgen_mirrors:
            mirror_ok = True
            if lang_codes and fmts:
                gmode_exprs = [
                    f"{cleaned_query} lang:{code} ext:{fmt}"
                    for code in lang_codes
                    for fmt in fmts
                ][:6]
                gmode_urls = [
                    f"{base_url}/index.php?req={urllib.parse.quote_plus(expr)}&gmode=on&{topics_qs}&res=100"
                    for expr in gmode_exprs
                ]
                mirror_ok = await _fetch_and_parse(gmode_urls, base_url)
            elif lang_codes:
                gmode_urls = [
                    f"{base_url}/index.php?req={urllib.parse.quote_plus(f'{cleaned_query} lang:{code}')}&gmode=on&{topics_qs}&res=100"
                    for code in lang_codes
                ]
                mirror_ok = await _fetch_and_parse(gmode_urls, base_url)
            elif fmts:
                gmode_urls = [
                    f"{base_url}/index.php?req={urllib.parse.quote_plus(f'{cleaned_query} ext:{fmt}')}&gmode=on&{topics_qs}&res=100"
                    for fmt in fmts[:6]
                ]
                mirror_ok = await _fetch_and_parse(gmode_urls, base_url)

            if not results:
                encoded_q = urllib.parse.quote_plus(cleaned_query)
                primary_urls = [
                    f"{base_url}/index.php?req={encoded_q}&columns[]=t&columns[]=a&{topics_qs}&res=50"
                ]
                mirror_ok = await _fetch_and_parse(primary_urls, base_url)

                if not results:
                    broad_urls = [
                        f"{base_url}/index.php?req={encoded_q}&{topics_qs}&res=50"
                    ]
                    mirror_ok = await _fetch_and_parse(broad_urls, base_url)
            if results:
                return True, results
            if mirror_ok:
                any_mirror_ok = True
                break

        return any_mirror_ok, results

    async def _search_annas_like(
        self,
        client: httpx.AsyncClient,
        mirrors_list: list[str],
        cleaned_query: str,
        cat: str,
        clean_langs: list[str],
        source_name: str,
        clean_formats: list[str] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        if not mirrors_list:
            return True, []

        if cat in ("fiction", "book_fiction", "f"):
            content_qs = "&content=book_fiction"
        elif cat in ("nonfiction", "book_nonfiction", "non_fiction", "l"):
            content_qs = "&content=book_nonfiction"
        elif cat in ("comic", "book_comic", "comics", "c"):
            content_qs = "&content=book_comic"
        elif cat in ("magazine", "magazines", "m"):
            content_qs = "&content=magazine"
        elif cat in ("article", "journal_article", "articles", "a"):
            content_qs = "&content=journal_article"
        else:
            content_qs = ""

        iso2_codes = list(dict.fromkeys(ISO2_LANG_CODES[l] for l in clean_langs if l in ISO2_LANG_CODES))
        lang_qs = "".join(f"&lang={urllib.parse.quote_plus(code)}" for code in iso2_codes)
        ext_qs = "".join(f"&ext={urllib.parse.quote_plus(fmt)}" for fmt in (clean_formats or []))
        encoded_q = urllib.parse.quote_plus(cleaned_query)

        any_clean_response = False
        for base_url in mirrors_list:
            search_url = f"{base_url.rstrip('/')}/search?q={encoded_q}{content_qs}{lang_qs}{ext_qs}"
            try:
                status_code, headers, cookies, _, page_text = await self._fetch_bounded(
                    client, search_url, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
                )
            except Exception:
                continue

            body_lower = page_text[:16384].lower()
            if self._is_parked(body_lower) or _has_challenge_or_block(status_code, headers, cookies, body_lower):
                continue
            if status_code != 200:
                continue

            any_clean_response = True
            hits = self._parse_annas_like_html(page_text, base_url.rstrip("/"), source_name)
            if hits:
                return True, hits

        return any_clean_response, []

    async def _search_gutenberg(
        self,
        client: httpx.AsyncClient,
        mirrors_list: list[str],
        cleaned_query: str,
        cat: str,
        clean_langs: list[str],
        clean_formats: list[str] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        if cat in ("comic", "magazine", "article") or not mirrors_list:
            return True, []

        requested_fmts = clean_formats or []
        if requested_fmts:
            supported_fmts = [f for f in requested_fmts if f in _GUTENBERG_FORMAT_MIMES]
            if not supported_fmts:
                return True, []
        else:
            supported_fmts = ["epub"]

        if not requested_fmts:
            mime_qs = "&mime_type=application%2Fepub"
        elif len(supported_fmts) == 1:
            single_fmt = supported_fmts[0]
            if single_fmt == "epub":
                mime_qs = "&mime_type=application%2Fepub"
            elif single_fmt in ("mobi", "azw3"):
                mime_qs = "&mime_type=application%2Fx-mobipocket-ebook"
            else:
                mime_qs = "&mime_type=text%2Fplain"
        else:
            mime_qs = ""

        iso2_codes = list(dict.fromkeys(ISO2_LANG_CODES[l] for l in clean_langs if l in ISO2_LANG_CODES))
        encoded_q = urllib.parse.quote_plus(cleaned_query)
        lang_qs = f"&languages={','.join(iso2_codes)}" if iso2_codes else ""

        any_ok = False
        for base_url in mirrors_list:
            url = f"{base_url.rstrip('/')}/books?search={encoded_q}{mime_qs}{lang_qs}"
            try:
                status_code, _, _, _, page_text = await self._fetch_bounded(
                    client, url, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
                )
                if status_code != 200:
                    continue
                payload = json.loads(page_text)
            except Exception:
                continue

            any_ok = True
            raw_results = payload.get("results") or []
            if not isinstance(raw_results, list):
                continue

            hits: list[dict[str, Any]] = []
            direct_batch: list[tuple[str, dict[str, Any]]] = []
            for item in raw_results:
                if not isinstance(item, dict):
                    continue
                book_id = item.get("id")
                formats = item.get("formats") or {}
                if book_id is None or not isinstance(formats, dict):
                    continue

                chosen_fmt = ""
                chosen_url = ""
                for fmt_cand in supported_fmts:
                    mime_candidates = _GUTENBERG_FORMAT_MIMES[fmt_cand]
                    for mime_k in mime_candidates:
                        if formats.get(mime_k):
                            chosen_fmt = fmt_cand
                            chosen_url = str(formats[mime_k])
                            break
                    if not chosen_url:
                        base_prefix = mime_candidates[0].split(";", 1)[0].lower()
                        for mime_k, mime_v in formats.items():
                            if str(mime_k).lower().startswith(base_prefix) and mime_v:
                                chosen_fmt = fmt_cand
                                chosen_url = str(mime_v)
                                break
                    if chosen_url:
                        break
                if not chosen_url:
                    continue

                md5 = _deterministic_md5(f"gutenberg:{book_id}:{chosen_fmt}")
                direct_info = {"source": "gutenberg", "url": chosen_url, "mirror": base_url.rstrip("/")}
                direct_batch.append((md5, direct_info))

                authors_list = item.get("authors") or []
                author_names = [
                    str(a.get("name")).strip()
                    for a in authors_list
                    if isinstance(a, dict) and str(a.get("name") or "").strip()
                ]
                author = "; ".join(author_names) if author_names else "Unknown Author"
                lang = _normalize_source_language(item.get("languages") or [])
                cover = str(formats.get("image/jpeg") or "").strip()

                entry: dict[str, Any] = {
                    "title": str(item.get("title") or "Unknown Title").strip(),
                    "author": author,
                    "year": "",
                    "format": chosen_fmt,
                    "extension": chosen_fmt,
                    "size": "",
                    "language": lang,
                    "lang": lang,
                    "pages": "",
                    "publisher": "Project Gutenberg",
                    "series": "",
                    "isbn": "",
                    "md5": md5,
                    "source": "gutenberg",
                    "download": "direct",
                    "mirror": base_url.rstrip("/"),
                    "download_page": f"https://www.gutenberg.org/ebooks/{book_id}",
                    "_direct_info": direct_info,
                }
                if cover:
                    entry["cover"] = cover
                hits.append(entry)

            if direct_batch:
                self._register_direct_downloads_batch(direct_batch, persist_db=True)
            if hits:
                return True, hits

        return any_ok, []

    async def _search_archive(
        self,
        client: httpx.AsyncClient,
        mirrors_list: list[str],
        cleaned_query: str,
        cat: str,
        clean_langs: list[str],
        clean_formats: list[str] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        if not mirrors_list:
            return True, []

        safe_q = _sanitize_lucene_query(cleaned_query)
        if not safe_q:
            return True, []

        requested_fmts = clean_formats or []
        if requested_fmts:
            format_terms = list(
                dict.fromkeys(
                    _ARCHIVE_FORMAT_TERMS[f]
                    for f in requested_fmts
                    if f in _ARCHIVE_FORMAT_TERMS
                )
            )
            if not format_terms:
                return True, []
            fmt_clause = f"format:({' OR '.join(format_terms)})"
        elif cat in ("comic", "book_comic", "comics", "c"):
            fmt_clause = 'format:("Comic Book ZIP" OR "Comic Book RAR" OR "Text PDF" OR EPUB)'
        else:
            fmt_clause = 'format:(EPUB OR "Text PDF")'

        lucene_q = (
            f"({safe_q}) AND mediatype:texts AND {fmt_clause} "
            "AND NOT collection:(inlibrary OR printdisabled)"
        )
        if cat in ("comic", "book_comic", "comics", "c"):
            lucene_q = f"{lucene_q} AND (collection:comics OR subject:comics)"
        elif cat in ("magazine", "magazines", "m"):
            lucene_q = f"{lucene_q} AND (collection:magazine_rack OR subject:magazines)"
        elif cat in ("article", "journal_article", "articles", "a"):
            lucene_q = f"{lucene_q} AND (subject:articles OR subject:journals OR collection:journals)"
        elif cat in ("fiction", "book_fiction", "f"):
            lucene_q = f"{lucene_q} AND subject:fiction"
        elif cat in ("nonfiction", "book_nonfiction", "non_fiction", "l"):
            lucene_q = f"{lucene_q} AND NOT subject:fiction"

        if clean_langs:
            lang_terms: list[str] = []
            seen_terms: set[str] = set()
            for l in clean_langs:
                for cand in (LIBGEN_LANG_CODES.get(l), LANG_DISPLAY_NAMES.get(l), ISO2_LANG_CODES.get(l)):
                    if cand and cand not in seen_terms:
                        seen_terms.add(cand)
                        lang_terms.append(cand)
            if lang_terms:
                lang_expr = " OR ".join(lang_terms)
                lucene_q = f"{lucene_q} AND language:({lang_expr})"

        params = {
            "q": lucene_q,
            "fl[]": ["identifier", "title", "creator", "year", "language", "publisher", "format"],
            "sort[]": "downloads desc",
            "rows": "25",
            "output": "json",
        }
        qs = urllib.parse.urlencode(params, doseq=True)

        any_ok = False
        for base_url in mirrors_list:
            root = base_url.rstrip("/")
            url = f"{root}/advancedsearch.php?{qs}"
            try:
                status_code, _, _, _, page_text = await self._fetch_bounded(
                    client, url, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
                )
                if status_code != 200:
                    continue
                payload = json.loads(page_text)
            except Exception:
                continue

            any_ok = True
            docs = ((payload.get("response") or {}).get("docs")) or []
            if not isinstance(docs, list):
                continue

            hits: list[dict[str, Any]] = []
            direct_batch: list[tuple[str, dict[str, Any]]] = []
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                identifier = str(doc.get("identifier") or "").strip()
                raw_title = doc.get("title")
                if isinstance(raw_title, list):
                    raw_title = raw_title[0] if raw_title else ""
                title = str(raw_title or "").strip()
                if not identifier or not title:
                    continue

                raw_formats = doc.get("format") or []
                if isinstance(raw_formats, str):
                    raw_formats = [raw_formats]
                lower_formats = [str(f).strip().lower() for f in raw_formats]

                fmt = ""
                if requested_fmts:
                    for req_f in requested_fmts:
                        matchers = _ARCHIVE_FORMAT_MATCHERS.get(req_f, (req_f,))
                        if any(lf == m or m in lf for lf in lower_formats for m in matchers):
                            fmt = req_f
                            break
                    if not fmt:
                        continue
                elif cat in ("comic", "book_comic", "comics", "c"):
                    for cand in ("cbz", "cbr", "pdf", "epub"):
                        matchers = _ARCHIVE_FORMAT_MATCHERS[cand]
                        if any(lf == m or m in lf for lf in lower_formats for m in matchers):
                            fmt = cand
                            break
                    if not fmt:
                        fmt = "cbz"
                else:
                    fmt = "epub" if any(lf == "epub" for lf in lower_formats) else "pdf"

                raw_creator = doc.get("creator")
                if isinstance(raw_creator, list):
                    author = "; ".join(str(c).strip() for c in raw_creator if str(c).strip())
                else:
                    author = str(raw_creator or "").strip()

                raw_pub = doc.get("publisher")
                if isinstance(raw_pub, list):
                    publisher = ", ".join(str(p).strip() for p in raw_pub if str(p).strip())
                else:
                    publisher = str(raw_pub or "").strip()

                year = str(doc.get("year") or "").strip()
                lang = _normalize_source_language(doc.get("language") or "")

                md5 = _deterministic_md5(f"archive:{identifier}:{fmt}")
                direct_info = {
                    "source": "archive",
                    "identifier": identifier,
                    "format": fmt,
                    "mirror": root,
                }
                direct_batch.append((md5, direct_info))

                hits.append({
                    "title": title,
                    "author": author or "Unknown Author",
                    "year": year,
                    "format": fmt,
                    "extension": fmt,
                    "size": "",
                    "language": lang,
                    "lang": lang,
                    "pages": "",
                    "publisher": publisher,
                    "series": "",
                    "isbn": "",
                    "md5": md5,
                    "source": "archive",
                    "download": "archive",
                    "mirror": root,
                    "download_page": f"{root}/details/{identifier}",
                    "cover": f"{root}/services/img/{identifier}",
                    "_direct_info": direct_info,
                })

            if direct_batch:
                self._register_direct_downloads_batch(direct_batch, persist_db=True)
            if hits:
                return True, hits

        return any_ok, []

    def _finalize_result_copy(self, item: dict[str, Any], *, register_direct: bool = False) -> dict[str, Any]:
        copy = dict(item)
        direct_info = copy.pop("_direct_info", None)
        if register_direct and isinstance(direct_info, dict) and copy.get("md5"):
            self._register_direct_download(str(copy["md5"]), direct_info)
        return copy

    async def search_books(
        self,
        query: str,
        category: str = "all_books",
        languages: list[str] | None = None,
        sources: list[str] | None = None,
        formats: list[str] | None = None,
    ) -> dict[str, Any]:
        cleaned_query = (query or "").strip()
        cat = (category or "all_books").strip().lower()
        clean_formats = _normalize_formats(formats)
        if not cleaned_query:
            return {
                "status": "ok",
                "query": "",
                "category": cat,
                "formats": clean_formats,
                "count": 0,
                "results": [],
                "sources_queried": [],
                "sources_used": [],
                "source_status": {},
            }

        clean_langs = [l.strip().lower() for l in languages if l and l.strip()] if languages else []
        explicit_sources = False
        requested_sources: list[str] = []
        if sources:
            filtered_src = [
                s.strip().lower()
                for s in sources
                if s and s.strip().lower() != "all" and s.strip().lower() in SUPPORTED_SOURCES
            ]
            if filtered_src:
                explicit_sources = True
                requested_sources = list(dict.fromkeys(filtered_src))
        if not requested_sources:
            requested_sources = list(SUPPORTED_SOURCES)

        lang_key = ",".join(sorted(clean_langs))
        source_key = ",".join(sorted(requested_sources))
        fmt_key = ",".join(sorted(clean_formats))
        cache_key = f"{cleaned_query.lower()}::{cat}::{lang_key}::{source_key}::{fmt_key}"
        now = time.time()
        cached = self._search_cache.get(cache_key)
        if cached and (now - cached[0]) < self.ttl_seconds:
            self._search_cache.move_to_end(cache_key)
            missing_direct = [
                (str(r["md5"]), dict(r["_direct_info"]))
                for r in cached[1]
                if isinstance(r.get("_direct_info"), dict)
                and r.get("md5")
                and str(r["md5"]).strip().lower() not in self._direct_downloads
            ]
            if missing_direct:
                self._register_direct_downloads_batch(missing_direct, persist_db=True)
            cached_results = [
                self._finalize_result_copy(r, register_direct=False)
                for r in cached[1]
            ]
            BookMetadataEnricher(mirror_prober=self).overlay_cached_metadata(cached_results)
            sources_used = sorted(
                {str(r.get("source") or "libgen") for r in cached_results},
                key=lambda s: SOURCE_PRIORITY.get(s, 99),
            )
            cached_status = cached[2] if len(cached) > 2 and isinstance(cached[2], dict) else {}
            return {
                "status": "ok",
                "query": cleaned_query,
                "category": cat,
                "languages": clean_langs,
                "formats": clean_formats,
                "count": len(cached_results),
                "results": cached_results,
                "sources_queried": requested_sources,
                "sources_used": sources_used,
                "source_status": dict(cached_status),
            }

        mirrors = await self.get_mirrors()
        flat_mirrors = mirrors.get("flat_mirrors") or {}
        source_entries = mirrors.get("sources") or {}

        source_mirror_map: dict[str, list[str]] = {}
        if "libgen" in requested_sources:
            if "libgen" in flat_mirrors:
                libgen_list = list(flat_mirrors.get("libgen") or [])
            else:
                libgen_list = ["https://libgen.li"]
            if explicit_sources and not libgen_list:
                libgen_list = _resolve_candidates("ORDPRESSE_LIBGEN_MIRRORS", LIBGEN_CANDIDATES)
            source_mirror_map["libgen"] = libgen_list

        if "welib" in requested_sources:
            if explicit_sources:
                welib_list = list(flat_mirrors.get("welib") or [])
                if not welib_list:
                    welib_list = _resolve_candidates("ORDPRESSE_WELIB_MIRRORS", WELIB_CANDIDATES)
            elif "welib" in source_entries:
                welib_list = [
                    str(m["url"])
                    for m in (source_entries.get("welib") or [])
                    if isinstance(m, dict) and m.get("healthy") and not m.get("ddos_guard", False)
                ]
            else:
                welib_list = list(flat_mirrors.get("welib") or [])
            source_mirror_map["welib"] = welib_list

        if "annas" in requested_sources:
            if explicit_sources:
                annas_list = list(flat_mirrors.get("annas") or [])
                if not annas_list:
                    annas_list = _resolve_candidates("ORDPRESSE_ANNAS_MIRRORS", ANNAS_CANDIDATES)
            else:
                annas_list = [
                    str(m["url"])
                    for m in (source_entries.get("annas") or [])
                    if isinstance(m, dict) and m.get("healthy") and not m.get("ddos_guard", False)
                ]
            source_mirror_map["annas"] = annas_list

        if "gutenberg" in requested_sources:
            gutenberg_list = list(flat_mirrors.get("gutenberg") or [])
            if explicit_sources and not gutenberg_list:
                gutenberg_list = _resolve_candidates("ORDPRESSE_GUTENDEX_MIRRORS", GUTENDEX_CANDIDATES)
            source_mirror_map["gutenberg"] = gutenberg_list

        if "archive" in requested_sources:
            archive_list = list(flat_mirrors.get("archive") or [])
            if explicit_sources and not archive_list:
                archive_list = _resolve_candidates("ORDPRESSE_ARCHIVE_MIRRORS", ARCHIVE_CANDIDATES)
            source_mirror_map["archive"] = archive_list

        source_status: dict[str, str] = {}
        active_sources: list[str] = []
        for s in SUPPORTED_SOURCES:
            if s not in requested_sources:
                continue
            if s == "gutenberg" and cat in ("comic", "magazine", "article"):
                source_status[s] = "skipped_category"
                continue
            if s == "gutenberg" and clean_formats and not any(f in _GUTENBERG_FORMAT_MIMES for f in clean_formats):
                source_status[s] = "skipped_format"
                continue
            if s == "archive" and clean_formats and not any(f in _ARCHIVE_FORMAT_TERMS for f in clean_formats):
                source_status[s] = "skipped_format"
                continue
            if source_mirror_map.get(s):
                active_sources.append(s)
            else:
                entries = source_entries.get(s) or []
                if any(isinstance(m, dict) and m.get("healthy") and m.get("ddos_guard", False) for m in entries):
                    source_status[s] = "ddg"
                else:
                    source_status[s] = "offline"

        results_by_source: dict[str, list[dict[str, Any]]] = {}
        overall_ok = False

        if active_sources:
            async with httpx.AsyncClient(
                timeout=20.0,
                headers={"User-Agent": BROWSER_UA},
                verify=True,
                follow_redirects=False,
            ) as client:
                async def _run_source(src: str) -> tuple[str, bool, list[dict[str, Any]], str]:
                    m_list = source_mirror_map[src]
                    t_limit = 18.0 if src == "libgen" else 12.0
                    try:
                        if src == "libgen":
                            ok, hits = await asyncio.wait_for(
                                self._search_libgen(client, m_list, cleaned_query, cat, clean_langs, clean_formats),
                                timeout=t_limit,
                            )
                        elif src in ("welib", "annas"):
                            ok, hits = await asyncio.wait_for(
                                self._search_annas_like(client, m_list, cleaned_query, cat, clean_langs, src, clean_formats),
                                timeout=t_limit,
                            )
                        elif src == "gutenberg":
                            ok, hits = await asyncio.wait_for(
                                self._search_gutenberg(client, m_list, cleaned_query, cat, clean_langs, clean_formats),
                                timeout=t_limit,
                            )
                        elif src == "archive":
                            ok, hits = await asyncio.wait_for(
                                self._search_archive(client, m_list, cleaned_query, cat, clean_langs, clean_formats),
                                timeout=t_limit,
                            )
                        else:
                            return src, False, [], "error"
                        status_label = ("ok" if hits else "empty") if ok else "error"
                        return src, ok, hits, status_label
                    except asyncio.TimeoutError:
                        return src, False, [], "timeout"
                    except Exception:
                        return src, False, [], "error"

                outcomes = await asyncio.gather(
                    *(_run_source(src) for src in active_sources),
                    return_exceptions=True,
                )

            for outcome in outcomes:
                if isinstance(outcome, Exception) or not isinstance(outcome, tuple):
                    continue
                src, ok, hits, status_label = outcome
                source_status[src] = status_label
                if ok:
                    overall_ok = True
                results_by_source[src] = hits

        results: list[dict[str, Any]] = []
        seen_md5s: set[str] = set()
        for src in SUPPORTED_SOURCES:
            for item in results_by_source.get(src, []):
                item_md5 = str(item.get("md5") or "").strip().lower()
                if item_md5 and item_md5 in seen_md5s:
                    continue
                if item_md5:
                    seen_md5s.add(item_md5)
                results.append(item)

        if clean_langs:
            results = [
                r for r in results
                if _match_language_filter(
                    str(r.get("language") or ""),
                    clean_langs,
                    allow_empty=(str(r.get("source") or "libgen") not in ("gutenberg", "archive")),
                )
            ]

        if clean_formats:
            fmt_set = set(clean_formats)
            results = [
                r for r in results
                if str(r.get("format") or "").strip().lower() in fmt_set
            ]

        format_priority = {"epub": 1, "azw3": 2, "mobi": 3, "pdf": 4, "cbz": 5, "cbr": 6}
        norm_q = cleaned_query.lower()
        query_tokens = [t for t in re.findall(r"\w+", norm_q) if len(t) >= 2]

        def _sort_key(r: dict[str, Any]) -> tuple[int, int, int]:
            fmt_score = format_priority.get(str(r.get("format") or "").lower(), 10)
            title_str = (r.get("title") or "").lower()
            author_str = (r.get("author") or "").lower()
            combined_str = f"{title_str} {author_str}"
            if title_str.strip() == norm_q or (query_tokens and all(tok in author_str for tok in query_tokens)):
                relevance_rank = 0
            elif query_tokens and all(tok in title_str for tok in query_tokens):
                relevance_rank = 1
            elif query_tokens and all(tok in combined_str for tok in query_tokens):
                relevance_rank = 2
            else:
                relevance_rank = 3
            src_rank = SOURCE_PRIORITY.get(str(r.get("source") or "libgen"), 9)
            return (fmt_score, relevance_rank, src_rank)

        results.sort(key=_sort_key)

        # Never cache partial or failed mirror results; evict expired entries and enforce bounded LRU cap (500)
        all_active_clean = all(source_status.get(s) in ("ok", "empty") for s in active_sources)
        if overall_ok and all_active_clean and results:
            for k in list(self._search_cache.keys()):
                if (now - self._search_cache[k][0]) >= self.ttl_seconds:
                    self._search_cache.pop(k, None)
            while len(self._search_cache) >= MAX_SEARCH_CACHE_ENTRIES:
                self._search_cache.popitem(last=False)
            self._search_cache[cache_key] = (now, [dict(r) for r in results], dict(source_status))
            self._search_cache.move_to_end(cache_key)

        enriched_results = [self._finalize_result_copy(r) for r in results]
        BookMetadataEnricher(mirror_prober=self).overlay_cached_metadata(enriched_results)
        sources_used = sorted(
            {str(r.get("source") or "libgen") for r in enriched_results},
            key=lambda s: SOURCE_PRIORITY.get(s, 99),
        )
        return {
            "status": "ok",
            "query": cleaned_query,
            "category": cat,
            "languages": clean_langs,
            "formats": clean_formats,
            "count": len(enriched_results),
            "results": enriched_results,
            "sources_queried": active_sources,
            "sources_used": sources_used,
            "source_status": source_status,
        }

    async def _resolve_archive_download(
        self,
        client: httpx.AsyncClient,
        cleaned_md5: str,
        entry: dict[str, Any],
    ) -> dict[str, Any] | None:
        identifier = str(entry.get("identifier") or "").strip()
        preferred_fmt = str(entry.get("format") or "epub").strip().lower()
        mirror = str(entry.get("mirror") or "https://archive.org").rstrip("/")
        if not identifier:
            return None
        meta_url = f"{mirror}/metadata/{urllib.parse.quote(identifier)}/files"
        try:
            status_code, _, _, _, page_text = await self._fetch_bounded(
                client, meta_url, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
            )
            if status_code != 200:
                return None
            payload = json.loads(page_text)
        except Exception:
            return None

        files = payload.get("result") or []
        if not isinstance(files, list):
            return None

        candidates_pref: list[str] = []
        candidates_fallback: list[str] = []
        for f_obj in files:
            if not isinstance(f_obj, dict):
                continue
            name = str(f_obj.get("name") or "").strip()
            if not name:
                continue
            if str(f_obj.get("private") or "").strip().lower() == "true":
                continue
            low_name = name.lower()
            if low_name.endswith(".acsm") or "_encrypted" in low_name or "encrypted." in low_name:
                continue
            if low_name.endswith(f".{preferred_fmt}"):
                candidates_pref.append(name)
            elif any(low_name.endswith(f".{ext_cand}") for ext_cand in ("epub", "pdf", "cbz", "cbr", "djvu", "txt", "mobi")):
                candidates_fallback.append(name)

        chosen = (candidates_pref or candidates_fallback or [None])[0]
        if not chosen:
            return None
        raw_url = f"{mirror}/download/{urllib.parse.quote(identifier)}/{urllib.parse.quote(chosen)}"
        try:
            safe_url = validate_outbound_url(raw_url, resolve_dns=False)
        except SSRFError:
            return None
        return {
            "status": "ok",
            "md5": cleaned_md5,
            "download_url": safe_url,
            "source": "archive",
        }

    async def _extract_libgen_get_url(
        self,
        client: httpx.AsyncClient,
        ads_url: str,
    ) -> str | None:
        try:
            safe_ads = validate_outbound_url(ads_url, resolve_dns=False)
        except SSRFError:
            return None
        try:
            status_code, _, _, final_url, page_text = await self._fetch_bounded(
                client, safe_ads, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
            )
            if status_code != 200:
                return None
            m = re.search(r'href=[\'"]([^\'"]*get\.php[^\'"]*)[\'"]', page_text)
            if not m:
                return None
            raw_href = html.unescape(m.group(1))
            download_url = urllib.parse.urljoin(final_url, raw_href)
            return validate_outbound_url(download_url, resolve_dns=False)
        except (SSRFError, Exception):
            return None

    async def _resolve_annas_like_ticket(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        cleaned_md5: str,
        source_name: str,
    ) -> dict[str, Any] | None:
        root = base_url.rstrip("/")
        md5_url = f"{root}/md5/{cleaned_md5}"
        try:
            status_code, headers, cookies, final_url, page_text = await self._fetch_bounded(
                client, md5_url, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
            )
        except Exception:
            return None

        body_lower = page_text[:16384].lower()
        if status_code != 200 or self._is_parked(body_lower) or _has_challenge_or_block(status_code, headers, cookies, body_lower):
            return None

        soup = BeautifulSoup(_unwrap_html_comments_with_md5(page_text), "html.parser")
        slow_links: list[str] = []
        libgen_ads_links: list[str] = []
        direct_file_links: list[str] = []

        for a_tag in soup.find_all("a", href=True):
            raw_href = html.unescape(str(a_tag["href"]).strip())
            if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
                continue
            abs_url = urllib.parse.urljoin(final_url, raw_href)
            low_url = abs_url.lower()
            path_part = urllib.parse.urlsplit(abs_url).path.lower()

            if "ads.php" in low_url and "md5=" in low_url and "libgen" in low_url:
                libgen_ads_links.append(abs_url)
            elif "get.php" in low_url and "md5=" in low_url:
                direct_file_links.append(abs_url)
            elif any(path_part.endswith(ext) for ext in _DIRECT_BOOK_EXTS):
                direct_file_links.append(abs_url)
            elif f"/slow_download/{cleaned_md5}" in path_part:
                if abs_url not in slow_links:
                    slow_links.append(abs_url)

        # 1. External LibGen ads.php link -> resolve get.php
        for ads_url in libgen_ads_links[:2]:
            dl_url = await self._extract_libgen_get_url(client, ads_url)
            if dl_url:
                return {
                    "status": "ok",
                    "md5": cleaned_md5,
                    "download_url": dl_url,
                    "source": source_name,
                }

        # 2. Direct get.php or direct file URL
        for file_url in direct_file_links:
            try:
                safe_url = validate_outbound_url(file_url, resolve_dns=False)
                return {
                    "status": "ok",
                    "md5": cleaned_md5,
                    "download_url": safe_url,
                    "source": source_name,
                }
            except SSRFError:
                continue

        # 3. Try up to 2 slow_download pages (skipping challenges, login walls, and wait-timer-only pages)
        skip_fragments = ("/md5/", "/slow_download/", "/donate", "/account", "/login", "/register")
        for slow_url in slow_links[:2]:
            try:
                safe_slow = validate_outbound_url(slow_url, resolve_dns=False)
            except SSRFError:
                continue
            try:
                s_code, s_headers, s_cookies, s_final, s_text = await self._fetch_bounded(
                    client, safe_slow, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
                )
            except Exception:
                continue
            s_lower = s_text[:16384].lower()
            if s_code != 200 or self._is_parked(s_lower) or _has_challenge_or_block(s_code, s_headers, s_cookies, s_lower):
                continue

            s_soup = BeautifulSoup(s_text, "html.parser")
            s_host = (urllib.parse.urlsplit(s_final).hostname or "").lower()
            for a_tag in s_soup.find_all("a", href=True):
                raw_href = html.unescape(str(a_tag["href"]).strip())
                if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
                    continue
                abs_url = urllib.parse.urljoin(s_final, raw_href)
                parsed_abs = urllib.parse.urlsplit(abs_url)
                if parsed_abs.scheme not in ("http", "https"):
                    continue
                path_low = parsed_abs.path.lower()
                if any(frag in path_low for frag in skip_fragments):
                    continue
                link_text = a_tag.get_text(" ", strip=True).lower()
                cand_host = (parsed_abs.hostname or "").lower()
                is_direct_ext = any(path_low.endswith(ext) for ext in _DIRECT_BOOK_EXTS)
                is_download_now = "download now" in link_text
                is_external_file = bool(cand_host and cand_host != s_host and ("download" in link_text or "get.php" in abs_url.lower()))
                if is_direct_ext or is_download_now or is_external_file:
                    try:
                        safe_dl = validate_outbound_url(abs_url, resolve_dns=False)
                        return {
                            "status": "ok",
                            "md5": cleaned_md5,
                            "download_url": safe_dl,
                            "source": source_name,
                        }
                    except SSRFError:
                        continue

        return None

    async def resolve_download_ticket(self, md5: str) -> dict[str, Any]:
        cleaned_md5 = (md5 or "").strip().lower()
        if not re.match(r"^[0-9a-fA-F]{32}$", cleaned_md5):
            return {"status": "error", "error": "Invalid MD5"}

        # Step 1: Check direct download registry (Project Gutenberg & Internet Archive), backed by SQLite
        direct_entry = self._direct_downloads.get(cleaned_md5)
        if not direct_entry:
            db = None
            try:
                from ordpresse.db import Database

                db = Database()
                persisted = db.get_direct_download(cleaned_md5)
                if persisted:
                    direct_entry = persisted
                    while len(self._direct_downloads) >= MAX_DIRECT_DOWNLOAD_ENTRIES:
                        self._direct_downloads.popitem(last=False)
                    self._direct_downloads[cleaned_md5] = dict(persisted)
                    self._direct_downloads.move_to_end(cleaned_md5)
            except Exception:
                direct_entry = None
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass
        if direct_entry:
            src = str(direct_entry.get("source") or "")
            if src == "gutenberg":
                raw_url = str(direct_entry.get("url") or "").strip()
                if raw_url:
                    try:
                        safe_url = validate_outbound_url(raw_url, resolve_dns=False)
                        return {
                            "status": "ok",
                            "md5": cleaned_md5,
                            "download_url": safe_url,
                            "source": "gutenberg",
                        }
                    except SSRFError:
                        pass
            elif src == "archive":
                async with httpx.AsyncClient(
                    timeout=12.0,
                    headers={"User-Agent": BROWSER_UA},
                    verify=True,
                    follow_redirects=False,
                ) as client:
                    resolved = await self._resolve_archive_download(client, cleaned_md5, direct_entry)
                    if resolved:
                        return resolved

        mirrors = await self.get_mirrors()
        flat_mirrors = mirrors.get("flat_mirrors") or {}
        libgen_mirrors = list(flat_mirrors.get("libgen") or ["https://libgen.li"])
        welib_mirrors = list(flat_mirrors.get("welib") or [])
        annas_mirrors = list(flat_mirrors.get("annas") or [])

        async with httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": BROWSER_UA},
            verify=True,
            follow_redirects=False,
        ) as client:
            # Step 2: LibGen mirrors
            for base_url in libgen_mirrors:
                ads_url = f"{base_url}/ads.php?md5={cleaned_md5}"
                dl_url = await self._extract_libgen_get_url(client, ads_url)
                if dl_url:
                    return {
                        "status": "ok",
                        "md5": cleaned_md5,
                        "download_url": dl_url,
                    }

            # Step 3: WeLib mirrors
            for base_url in welib_mirrors:
                resolved = await self._resolve_annas_like_ticket(client, base_url, cleaned_md5, "welib")
                if resolved:
                    return resolved

            # Step 4: Anna's Archive mirrors
            for base_url in annas_mirrors:
                resolved = await self._resolve_annas_like_ticket(client, base_url, cleaned_md5, "annas")
                if resolved:
                    return resolved

        return {"status": "error", "error": "Could not resolve download ticket"}
