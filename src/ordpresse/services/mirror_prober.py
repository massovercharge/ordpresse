import asyncio
from collections import OrderedDict
import html
import re
import time
import urllib.parse
from typing import Any
from bs4 import BeautifulSoup
import httpx

from ordpresse.net_security import SSRFError, validate_outbound_url
from ordpresse.services.metadata_enrichment import (
    BookMetadataEnricher,
    extract_isbn_from_text,
    normalize_pages,
)

_REAL_HTTPX_GET = httpx.AsyncClient.get
MAX_SEARCH_CACHE_ENTRIES = 500
MAX_PROBE_BYTES = 65_536
MAX_PAGE_BYTES = 2 * 1024 * 1024

LIBGEN_CANDIDATES = [
    "https://libgen.li",
    "https://libgen.is",
    "https://libgen.rs",
    "https://libgen.gs",
]

ANNAS_CANDIDATES = [
    "https://annas-archive.pk",
    "https://annas-archive.gl",
    "https://annas-archive.gd",
    "https://annas-archive.se",
    "https://annas-archive.org",
]

PARKING_MARKERS = (
    "this domain may be for sale",
    "sedoparking",
    "parked-content",
    "buy this domain",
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


_LIBGEN_ROLE_TAG_RE = re.compile(
    r"\s*\((?:author|auth\.|aut|ill|ccp|edt|trl|ed\.|editor|translator)\)",
    re.IGNORECASE,
)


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


class MirrorProberService:
    def __init__(self, ttl_seconds: int = 3600, timeout: float = 3.5) -> None:
        self.ttl_seconds = ttl_seconds
        self.timeout = timeout
        self._cache: dict[str, Any] | None = None
        self._last_updated: float = 0.0
        self._lock = asyncio.Lock()
        self._backoff_until: dict[str, float] = {}
        self._fail_counts: dict[str, int] = {}
        self._search_cache: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()

    async def _fetch_bounded(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        follow_redirects: bool = True,
        max_bytes: int = MAX_PAGE_BYTES,
        truncate_only: bool = False,
    ) -> tuple[int, httpx.Headers, httpx.Cookies, str, str]:
        """Fetch URL text with an upper byte bound via streaming on real httpx clients."""
        if httpx.AsyncClient.get is not _REAL_HTTPX_GET:
            resp = await client.get(url, follow_redirects=follow_redirects)
            try:
                final_url = str(resp.url)
            except RuntimeError:
                final_url = url
            try:
                cookies = resp.cookies
            except RuntimeError:
                cookies = httpx.Cookies()
            return resp.status_code, resp.headers, cookies, final_url, resp.text[:max_bytes]

        async with client.stream("GET", url, follow_redirects=follow_redirects) as resp:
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

            async with httpx.AsyncClient(
                timeout=self.timeout,
                headers={"User-Agent": BROWSER_UA},
                verify=True,
            ) as client:
                libgen_tasks = [self._probe_libgen(client, u) for u in LIBGEN_CANDIDATES]
                annas_tasks = [self._probe_annas(client, u) for u in ANNAS_CANDIDATES]
                libgen_raw, annas_raw = await asyncio.gather(
                    asyncio.gather(*libgen_tasks),
                    asyncio.gather(*annas_tasks),
                )

            libgen_ok = sorted(
                [r for r in libgen_raw if r is not None],
                key=lambda x: x["latency_ms"],
            )
            annas_ok = sorted(
                [r for r in annas_raw if r is not None],
                key=lambda x: (x.get("ddos_guard", False), x["latency_ms"]),
            )

            if not libgen_ok:
                libgen_ok = [{"url": "https://libgen.li", "latency_ms": 999, "healthy": False}]
            if not annas_ok:
                annas_ok = [{"url": "https://annas-archive.pk", "latency_ms": 999, "healthy": False, "ddos_guard": True}]

            self._last_updated = time.time()
            self._cache = {
                "status": "ok",
                "updated_at": int(self._last_updated),
                "ttl_seconds": self.ttl_seconds,
                "sources": {
                    "libgen": libgen_ok,
                    "annas": annas_ok,
                },
                "flat_mirrors": {
                    "libgen": [m["url"] for m in libgen_ok],
                    "annas": [m["url"] for m in annas_ok],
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

    async def search_books(
        self,
        query: str,
        category: str = "all_books",
        languages: list[str] | None = None,
    ) -> dict[str, Any]:
        cleaned_query = (query or "").strip()
        cat = (category or "all_books").strip().lower()
        if not cleaned_query:
            return {"status": "ok", "query": "", "category": cat, "count": 0, "results": []}

        clean_langs = [l.strip().lower() for l in languages if l and l.strip()] if languages else []
        lang_key = ",".join(sorted(clean_langs))
        cache_key = f"{cleaned_query.lower()}::{cat}::{lang_key}"
        now = time.time()
        cached = self._search_cache.get(cache_key)
        if cached and (now - cached[0]) < self.ttl_seconds:
            self._search_cache.move_to_end(cache_key)
            cached_results = [dict(r) for r in cached[1]]
            BookMetadataEnricher(mirror_prober=self).overlay_cached_metadata(cached_results)
            return {
                "status": "ok",
                "query": cleaned_query,
                "category": cat,
                "languages": clean_langs,
                "count": len(cached_results),
                "results": cached_results,
            }

        mirrors = await self.get_mirrors()
        libgen_mirrors = mirrors.get("flat_mirrors", {}).get("libgen", ["https://libgen.li"])

        # Determine topic query parameters based on category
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
        else:  # all_books (default: novels, literature, textbooks, general non-fiction)
            topic_params = ["topics%5B%5D=f", "topics%5B%5D=l"]

        lang_codes = list(dict.fromkeys(LIBGEN_LANG_CODES[l] for l in clean_langs if l in LIBGEN_LANG_CODES))
        topics_qs = "&".join(topic_params)

        results: list[dict[str, Any]] = []
        seen_md5s: set[str] = set()
        overall_ok = False
        async with httpx.AsyncClient(
            timeout=20.0,
            headers={"User-Agent": BROWSER_UA},
            verify=True,
        ) as client:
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

            for base_url in libgen_mirrors:
                mirror_ok = True
                if lang_codes:
                    gmode_urls = [
                        f"{base_url}/index.php?req={urllib.parse.quote_plus(f'{cleaned_query} lang:{code}')}&gmode=on&{topics_qs}&res=100"
                        for code in lang_codes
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
                if results and mirror_ok:
                    overall_ok = True
                    break

        if clean_langs:
            filtered = []
            for r in results:
                bl = (r.get("language") or "").strip().lower()
                if not bl:
                    filtered.append(r)
                    continue
                matched = False
                for tl in clean_langs:
                    if tl in ("danish", "da", "dan") and ("dan" in bl or bl == "da"):
                        matched = True
                        break
                    elif tl in ("swedish", "sv", "swe") and ("swe" in bl or bl == "sv"):
                        matched = True
                        break
                    elif tl in ("norwegian", "no", "nb", "nn", "nor") and ("nor" in bl or bl == "no"):
                        matched = True
                        break
                    elif tl in ("english", "en", "eng") and ("eng" in bl or bl == "en"):
                        matched = True
                        break
                    elif tl in ("german", "de", "deu", "ger") and ("ger" in bl or "deu" in bl or bl == "de"):
                        matched = True
                        break
                    elif tl in ("french", "fr", "fra", "fre") and ("fre" in bl or "fra" in bl or bl == "fr"):
                        matched = True
                        break
                    elif tl in ("spanish", "sp", "es", "spa") and ("spa" in bl or bl in ("es", "sp")):
                        matched = True
                        break
                    elif tl in ("dutch", "nl", "nld", "dut") and ("dut" in bl or "nld" in bl or bl == "nl"):
                        matched = True
                        break
                    elif tl in ("italian", "it", "ita") and ("ita" in bl or bl == "it"):
                        matched = True
                        break
                    elif tl in ("polish", "pl", "pol") and ("pol" in bl or bl == "pl"):
                        matched = True
                        break
                    elif tl in ("russian", "ru", "rus") and ("rus" in bl or bl == "ru"):
                        matched = True
                        break
                    elif tl in ("portuguese", "pt", "por") and ("por" in bl or bl == "pt"):
                        matched = True
                        break
                    elif tl in bl:
                        matched = True
                        break
                if matched:
                    filtered.append(r)
            results = filtered

        format_priority = {"epub": 1, "azw3": 2, "mobi": 3, "pdf": 4, "cbz": 5, "cbr": 6}
        query_tokens = [t for t in re.findall(r"\w+", cleaned_query.lower()) if len(t) >= 2]

        def _sort_key(r: dict[str, Any]) -> tuple[int, int]:
            fmt_score = format_priority.get(str(r.get("format") or "").lower(), 10)
            author_str = (r.get("author") or "").lower()
            author_rank = 0 if (query_tokens and all(tok in author_str for tok in query_tokens)) else 1
            return (fmt_score, author_rank)

        results.sort(key=_sort_key)

        # Never cache partial or failed mirror results; evict expired entries and enforce bounded LRU cap (500)
        if overall_ok and results:
            for k in list(self._search_cache.keys()):
                if (now - self._search_cache[k][0]) >= self.ttl_seconds:
                    self._search_cache.pop(k, None)
            while len(self._search_cache) >= MAX_SEARCH_CACHE_ENTRIES:
                self._search_cache.popitem(last=False)
            self._search_cache[cache_key] = (now, results)
            self._search_cache.move_to_end(cache_key)
        enriched_results = [dict(r) for r in results]
        BookMetadataEnricher(mirror_prober=self).overlay_cached_metadata(enriched_results)
        return {
            "status": "ok",
            "query": cleaned_query,
            "category": cat,
            "languages": clean_langs,
            "count": len(enriched_results),
            "results": enriched_results,
        }

    async def resolve_download_ticket(self, md5: str) -> dict[str, Any]:
        cleaned_md5 = (md5 or "").strip().lower()
        if not re.match(r"^[0-9a-fA-F]{32}$", cleaned_md5):
            return {"status": "error", "error": "Invalid MD5"}

        mirrors = await self.get_mirrors()
        libgen_mirrors = mirrors.get("flat_mirrors", {}).get("libgen", ["https://libgen.li"])

        async with httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": BROWSER_UA},
            verify=True,
        ) as client:
            for base_url in libgen_mirrors:
                ads_url = f"{base_url}/ads.php?md5={cleaned_md5}"
                try:
                    status_code, _, _, final_url, page_text = await self._fetch_bounded(
                        client, ads_url, follow_redirects=True, max_bytes=MAX_PAGE_BYTES
                    )
                    if status_code == 200:
                        m = re.search(r'href=[\'"]([^\'"]*get\.php[^\'"]*)[\'"]', page_text)
                        if m:
                            raw_href = html.unescape(m.group(1))
                            download_url = urllib.parse.urljoin(final_url, raw_href)
                            try:
                                download_url = validate_outbound_url(download_url, resolve_dns=False)
                            except SSRFError:
                                continue
                            return {
                                "status": "ok",
                                "md5": cleaned_md5,
                                "download_url": download_url,
                            }
                except Exception:
                    continue

        return {"status": "error", "error": "Could not resolve download ticket"}

