"""On-demand book metadata enrichment service (Google Books, Open Library, Libgen detail, SQLite cache)."""

from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import hashlib
import io
import os
from pathlib import Path
import re
import time
from typing import Any, Optional
import urllib.parse
import uuid

from bs4 import BeautifulSoup
import httpx
from PIL import Image

import ordpresse.config as ordpresse_config
from ordpresse.db import Database
from ordpresse.net_security import SSRFError, safe_httpx_get, validate_outbound_url
from ordpresse.services.goodreads_sync import normalize_isbn

MAX_COVER_BYTES = 5 * 1024 * 1024
COVER_CACHE_TTL_SECONDS = 30 * 86400

_ALLOWED_COVER_HOSTS = {
    "books.google.com",
    "books.googleusercontent.com",
    "covers.openlibrary.org",
    "archive.org",
    "www.gutenberg.org",
    "gutenberg.org",
    "images-na.ssl-images-amazon.com",
    "m.media-amazon.com",
    "i.gr-assets.com",
    "images.gr-assets.com",
    "s.gr-assets.com",
    "assets.hardcover.app",
    "hardcover.app",
}

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DERIVATIVE_JUNK_KEYWORDS = (
    "study guide",
    "summary",
    "workbook",
    "audiobook",
    "teacher's guide",
    "cliffsnotes",
    "sparknotes",
    "box set",
    "omnibus",
    "analysis",
)

_LANG_MAP = {
    "da": "Danish",
    "dan": "Danish",
    "danish": "Danish",
    "en": "English",
    "eng": "English",
    "english": "English",
    "sv": "Swedish",
    "swe": "Swedish",
    "swedish": "Swedish",
    "no": "Norwegian",
    "nb": "Norwegian",
    "nn": "Norwegian",
    "nor": "Norwegian",
    "norwegian": "Norwegian",
    "de": "German",
    "deu": "German",
    "ger": "German",
    "german": "German",
    "fr": "French",
    "fra": "French",
    "fre": "French",
    "french": "French",
    "es": "Spanish",
    "spa": "Spanish",
    "spanish": "Spanish",
    "it": "Italian",
    "ita": "Italian",
    "italian": "Italian",
    "nl": "Dutch",
    "nld": "Dutch",
    "dut": "Dutch",
    "dutch": "Dutch",
    "pt": "Portuguese",
    "por": "Portuguese",
    "portuguese": "Portuguese",
}

_SEARCH_IMMUTABLE_KEYS = {
    "md5",
    "format",
    "extension",
    "size",
    "download",
    "download_page",
    "mirror",
}

_OVERLAY_FIELDS = (
    "pages",
    "pages_estimated",
    "publisher",
    "year",
    "series",
    "isbn",
    "language",
    "lang",
    "rating",
    "rating_value",
    "ratings_count",
    "description",
    "subjects",
    "cover",
    "metadata_sources",
)


def clean_book_title(title: str) -> str:
    """Strip bracketed format/edition tags and collapse whitespace in a book title."""
    t = str(title or "").strip()
    if not t:
        return ""
    t = re.sub(r"\[[^\]]*\]", " ", t)
    t = re.sub(
        r"\((?:[^)]*(?:edition|ed\.|udgave|epub|pdf|mobi|azw3|unabridged|abridged|illustrated)[^)]*)\)",
        " ",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\s+", " ", t).strip()
    return t


def clean_book_author(author: str) -> str:
    """Normalize author names from 'Last, First' or Libgen 'Name (Author)' format."""
    a = str(author or "").strip()
    if not a or a.lower() in ("unknown", "unknown author", "ukendt", "ukendt forfatter", "n/a"):
        return ""
    a = re.sub(r"\s*\((?:Author|author|auth\.|ed\.|editor|translator)\)", "", a).strip()
    if ";" in a:
        a = a.split(";", 1)[0].strip()
    if "," in a:
        parts = [p.strip() for p in a.split(",") if p.strip()]
        if len(parts) == 2 and parts[0] and parts[1]:
            a = f"{parts[1]} {parts[0]}"
    a = re.sub(r"\s+", " ", a).strip()
    return a


def _norm_token_text(text: str) -> str:
    lowered = str(text or "").lower()
    cleaned = re.sub(r"[^a-z0-9æøåäöü]+", " ", lowered)
    return re.sub(r"\s+", " ", cleaned).strip()


def build_norm_key(title: str, author: str = "") -> str:
    """Build normalized '<norm_title>::<norm_author>' key using ASCII + Nordic letters."""
    t = _norm_token_text(clean_book_title(title))
    a = _norm_token_text(clean_book_author(author))
    if not t and not a:
        return ""
    return f"{t}::{a}"


def normalize_pages(raw: Any) -> int:
    """Parse a positive integer page count, returning 0 when missing or non-positive."""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw if raw > 0 else 0
    s = str(raw).strip()
    if not s or s.upper() == "N/A":
        return 0
    m = re.search(r"(\d+)", s)
    if not m:
        return 0
    val = int(m.group(1))
    return val if val > 0 else 0


def extract_isbn_from_text(text: str) -> str:
    """Extract and validate an ISBN-13 (converting ISBN-10 when needed) from arbitrary text."""
    if not text:
        return ""
    for candidate in re.findall(r"(?:97[89][-\s]?(?:\d[-\s]?){10}|(?:\d[-\s]?){9}[\dXx])", text):
        isbn13, _ = normalize_isbn(candidate)
        if isbn13:
            return isbn13
    return ""


def _normalize_language_label(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean or clean.upper() == "N/A":
        return ""
    return _LANG_MAP.get(clean.lower(), clean)


def _strip_html_description(raw: str, max_len: int = 2000) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "<" in text and ">" in text:
        text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _is_empty_val(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        s = val.strip()
        return s == "" or s.upper() == "N/A" or s == "0"
    if isinstance(val, (list, dict)):
        return len(val) == 0
    if isinstance(val, (int, float)):
        return val <= 0
    return False


def _get_cover_cache_dir() -> Path:
    base = Path(os.getenv("ORDPRESSE_DATA_DIR", str(ordpresse_config.DATA_DIR)))
    d = base / "cover_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _clean_google_cover_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    u = re.sub(r"([?&])edge=curl(&|$)", lambda m: m.group(1) if m.group(2) else "", u)
    return u.rstrip("?&")


def _is_allowed_cover_url(raw_url: str, extra_hosts: Optional[set[str]] = None) -> str:
    u = _clean_google_cover_url(raw_url)
    if not u:
        return ""
    try:
        validated = validate_outbound_url(u, require_https=True, resolve_dns=False)
    except SSRFError:
        return ""
    host = (urllib.parse.urlsplit(validated).hostname or "").rstrip(".").lower()
    if host in _ALLOWED_COVER_HOSTS or host.endswith(".archive.org") or host.endswith(".mzstatic.com"):
        return validated
    if extra_hosts and host in extra_hosts:
        return validated
    return ""


def _sanitize_cover_url(raw_url: str) -> str:
    u = _clean_google_cover_url(raw_url)
    if not u:
        return ""
    try:
        return validate_outbound_url(u, require_https=True, resolve_dns=False)
    except SSRFError:
        return ""


def _is_derivative_junk(candidate_title: str, query_title: str) -> bool:
    cand_low = str(candidate_title or "").lower()
    query_low = str(query_title or "").lower()
    for kw in DERIVATIVE_JUNK_KEYWORDS:
        if kw in cand_low and kw not in query_low:
            return True
    return False


def _score_candidate(
    *,
    query_title: str,
    query_author: str,
    query_isbn: str,
    query_lang: str,
    cand_title: str,
    cand_authors: list[str],
    cand_isbns: list[str],
    cand_lang: str,
    cand_pages: int,
) -> float:
    if _is_derivative_junk(cand_title, query_title):
        return 0.0

    if query_isbn and query_isbn in cand_isbns:
        return 100.0 + (2.0 if cand_pages > 0 else 0.0)

    qt = _norm_token_text(query_title)
    ct = _norm_token_text(clean_book_title(cand_title))
    if not qt or not ct:
        return 0.0

    title_ratio = SequenceMatcher(None, qt, ct).ratio()
    if qt in ct or ct in qt:
        title_ratio = max(title_ratio, 0.85)
    if title_ratio < 0.70:
        return 0.0

    qa = _norm_token_text(query_author)
    author_score = 0.0
    if qa:
        qa_tokens = qa.split()
        qa_last = qa_tokens[-1] if qa_tokens else ""
        best_a = 0.0
        last_name_hit = False
        for ca in cand_authors:
            ca_norm = _norm_token_text(clean_book_author(ca))
            if not ca_norm:
                continue
            if qa_last and qa_last in ca_norm.split():
                last_name_hit = True
            best_a = max(best_a, SequenceMatcher(None, qa, ca_norm).ratio())
        if not last_name_hit and best_a < 0.55:
            if qa_last and len(qa_last) >= 3 and qa_last in ct.split():
                author_score = 0.75
            else:
                return 0.0
        else:
            author_score = max(best_a, 0.8 if last_name_hit else 0.0)

    lang_bonus = 0.0
    ql_norm = _normalize_language_label(query_lang).lower()
    cl_norm = _normalize_language_label(cand_lang).lower()
    if ql_norm and cl_norm and ql_norm == cl_norm:
        lang_bonus = 0.25

    page_bonus = 0.15 if cand_pages > 0 else 0.0
    return (title_ratio * 10.0) + (author_score * 5.0) + lang_bonus + page_bonus


def _format_rating(avg: Any, count: Any) -> tuple[str, float, int]:
    try:
        val = float(avg)
    except (TypeError, ValueError):
        return "", 0.0, 0
    if val <= 0:
        return "", 0.0, 0
    try:
        cnt = int(count or 0)
    except (TypeError, ValueError):
        cnt = 0
    if cnt > 0:
        return f"{val:.1f}/5 ({cnt})", round(val, 2), cnt
    return f"{val:.1f}/5", round(val, 2), 0


class BookMetadataEnricher:
    """Enriches book metadata on demand via Google Books, Open Library, and local caches."""

    def __init__(self, timeout: float = 4.5, mirror_prober: Any = None) -> None:
        self.timeout = timeout
        self.mirror_prober = mirror_prober
        self._gb_rate_limited_until: float = 0.0

    def overlay_cached_metadata(
        self,
        results: list[dict[str, Any]],
        db: Optional[Database] = None,
    ) -> list[dict[str, Any]]:
        """Apply already-cached metadata onto search results with zero network calls."""
        if not results:
            return results

        own_db = False
        try:
            if db is None:
                db = Database()
                own_db = True

            md5s: list[str] = []
            isbns: list[str] = []
            norms: list[str] = []
            row_keys: list[tuple[str, str, str]] = []

            for item in results:
                m = str(item.get("md5") or "").strip().lower()
                i = extract_isbn_from_text(str(item.get("isbn") or ""))
                n = build_norm_key(str(item.get("title") or ""), str(item.get("author") or ""))
                row_keys.append((m, i, n))
                if m:
                    md5s.append(m)
                if i:
                    isbns.append(i)
                if n:
                    norms.append(n)

            cached_map = db.get_cached_book_metadata_batch(md5s, isbns, norms)
            if not cached_map:
                return results

            for item, (m, i, n) in zip(results, row_keys):
                hit = (
                    (m and cached_map.get(f"md5:{m}"))
                    or (i and cached_map.get(f"isbn:{i}"))
                    or (n and cached_map.get(f"norm:{n}"))
                )
                if not hit:
                    continue
                meta = hit.get("metadata") or {}
                if not isinstance(meta, dict):
                    continue
                applied = False
                for field in _OVERLAY_FIELDS:
                    if field in _SEARCH_IMMUTABLE_KEYS:
                        continue
                    val = meta.get(field)
                    if _is_empty_val(val):
                        continue
                    if field == "pages":
                        existing_pages = normalize_pages(item.get("pages"))
                        new_pages = normalize_pages(val)
                        if existing_pages <= 0 and new_pages > 0:
                            item["pages"] = new_pages
                            item["pages_estimated"] = bool(meta.get("pages_estimated", True))
                            applied = True
                    elif field == "pages_estimated":
                        continue
                    elif _is_empty_val(item.get(field)):
                        item[field] = val
                        applied = True
                if hit.get("sources") and not item.get("metadata_sources"):
                    item["metadata_sources"] = hit["sources"]
                if applied or hit.get("sources"):
                    item["enriched"] = True
        except Exception:
            return results
        finally:
            if own_db and db is not None:
                try:
                    db.close()
                except Exception:
                    pass
        return results

    def _lookup_local_goodreads(
        self,
        db: Database,
        *,
        md5: str,
        isbn13: str,
        norm_key: str,
        title: str,
        author: str,
    ) -> dict[str, Any]:
        """Read matching Goodreads metadata from local SQLite tables with zero HTTP calls."""
        out: dict[str, Any] = {}
        try:
            mapping = db.get_goodreads_mapping(
                partial_md5=md5,
                title=title,
                author=author,
            )
            if mapping and mapping.get("status") == "matched":
                pages = normalize_pages(mapping.get("matched_pages"))
                if pages > 0:
                    out["pages"] = pages
                if mapping.get("matched_year"):
                    out["year"] = str(mapping["matched_year"]).strip()
                if mapping.get("matched_cover_url"):
                    cover = _sanitize_cover_url(mapping["matched_cover_url"])
                    if cover:
                        out["cover"] = cover
                if mapping.get("isbn13"):
                    out["isbn"] = str(mapping["isbn13"]).strip()
                if out:
                    return out

            row = None
            if isbn13:
                row = db.cache_conn.execute(
                    "SELECT * FROM goodreads_want_to_read WHERE isbn13 = ? LIMIT 1",
                    (isbn13,),
                ).fetchone()
            if not row and norm_key:
                gr_norm = db.normalize_book_key(clean_book_title(title), clean_book_author(author))
                if gr_norm:
                    row = db.cache_conn.execute(
                        "SELECT * FROM goodreads_want_to_read WHERE norm_key = ? LIMIT 1",
                        (gr_norm,),
                    ).fetchone()
            if row:
                pages = normalize_pages(row["num_pages"])
                if pages > 0:
                    out["pages"] = pages
                if row["pub_year"]:
                    out["year"] = str(row["pub_year"]).strip()
                if row["cover_url"]:
                    cover = _sanitize_cover_url(row["cover_url"])
                    if cover:
                        out["cover"] = cover
                if row["isbn13"]:
                    out["isbn"] = str(row["isbn13"]).strip()
        except Exception:
            return {}
        return out

    async def _fetch_libgen_detail(
        self,
        client: httpx.AsyncClient,
        md5: str,
    ) -> dict[str, Any]:
        """Fetch extra metadata from the top healthy Libgen mirror's ads.php page."""
        if not self.mirror_prober or not re.match(r"^[0-9a-f]{32}$", md5):
            return {}
        try:
            mirrors = await self.mirror_prober.get_mirrors()
            libgen_mirrors = mirrors.get("flat_mirrors", {}).get("libgen") or []
        except Exception:
            return {}
        if not libgen_mirrors:
            return {}

        base_url = str(libgen_mirrors[0]).rstrip("/")
        try:
            target = validate_outbound_url(f"{base_url}/ads.php?md5={md5}", resolve_dns=False)
        except SSRFError:
            return {}

        try:
            resp = await safe_httpx_get(client, target, timeout=3.0)
        except Exception:
            return {}
        if resp.status_code != 200 or not resp.text:
            return {}

        text = resp.text[:512_000]
        soup = BeautifulSoup(text, "html.parser")
        out: dict[str, Any] = {}

        isbn = extract_isbn_from_text(soup.get_text(" ", strip=True))
        if isbn:
            out["isbn"] = isbn

        for tr in soup.find_all("tr"):
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label = cells[0].get_text(" ", strip=True).rstrip(":").lower()
            val = cells[1].get_text(" ", strip=True)
            if not val:
                continue
            if "page" in label and not out.get("pages"):
                p = normalize_pages(val)
                if p > 0:
                    out["pages"] = p
            elif "publisher" in label and not out.get("publisher"):
                out["publisher"] = val
            elif "year" in label and not out.get("year"):
                m_y = re.search(r"\b(\d{4})\b", val)
                if m_y:
                    out["year"] = m_y.group(1)
            elif "descr" in label and not out.get("description"):
                out["description"] = _strip_html_description(val)

        if not out.get("description"):
            desc_el = soup.find("div", class_=re.compile(r"descr", re.I)) or soup.find("p", class_=re.compile(r"descr", re.I))
            if desc_el:
                desc = _strip_html_description(desc_el.get_text(" ", strip=True))
                if desc:
                    out["description"] = desc

        img = soup.find("img", src=re.compile(r"covers|cover", re.I))
        if img and img.get("src"):
            cover_candidate = urllib.parse.urljoin(base_url + "/", str(img["src"]))
            safe_cover = _sanitize_cover_url(cover_candidate)
            if safe_cover:
                out["cover"] = safe_cover

        return out

    async def _query_google_books(
        self,
        client: httpx.AsyncClient,
        *,
        title: str,
        author: str,
        isbn13: str,
        language: str,
    ) -> dict[str, Any]:
        """Query Google Books API and pick the best validated volume match."""
        if time.monotonic() < self._gb_rate_limited_until:
            return {}
        api_key = os.getenv("GOOGLE_BOOKS_API_KEY", "").strip()

        async def _search_expr(q_expr: str, match_isbn: str) -> Optional[dict[str, Any]]:
            params: dict[str, Any] = {"q": q_expr, "maxResults": 8, "printType": "books"}
            if api_key:
                params["key"] = api_key

            url = f"https://www.googleapis.com/books/v1/volumes?{urllib.parse.urlencode(params)}"
            try:
                resp = await client.get(url, follow_redirects=True)
            except Exception:
                return None
            if resp.status_code == 429:
                self._gb_rate_limited_until = time.monotonic() + 300.0
                return None
            if resp.status_code != 200:
                return None

            try:
                payload = resp.json()
            except Exception:
                return None
            items = payload.get("items") or []
            if not isinstance(items, list) or not items:
                return None

            best_score = 0.0
            best_match: Optional[dict[str, Any]] = None
            for item in items:
                info = item.get("volumeInfo") or {}
                if not isinstance(info, dict):
                    continue
                cand_title = str(info.get("title") or "")
                cand_authors = [str(a) for a in (info.get("authors") or []) if a]
                cand_isbns: list[str] = []
                for ident in info.get("industryIdentifiers") or []:
                    if isinstance(ident, dict) and ident.get("identifier"):
                        i13, _ = normalize_isbn(str(ident["identifier"]))
                        if i13:
                            cand_isbns.append(i13)
                cand_lang = str(info.get("language") or "")
                cand_pages = normalize_pages(info.get("pageCount"))

                score = _score_candidate(
                    query_title=title,
                    query_author=author,
                    query_isbn=match_isbn,
                    query_lang=language,
                    cand_title=cand_title,
                    cand_authors=cand_authors,
                    cand_isbns=cand_isbns,
                    cand_lang=cand_lang,
                    cand_pages=cand_pages,
                )
                if score > best_score:
                    best_score = score
                    best_match = info
            return best_match

        best_info: Optional[dict[str, Any]] = None
        if isbn13:
            best_info = await _search_expr(f"isbn:{isbn13}", isbn13)

        if best_info is None and (title or author):
            parts = []
            if title:
                parts.append(f'intitle:"{title}"')
            if author:
                parts.append(f'inauthor:"{author}"')
            if parts:
                best_info = await _search_expr(" ".join(parts), "")

        if not best_info:
            return {}

        out: dict[str, Any] = {}
        pages = normalize_pages(best_info.get("pageCount"))
        if pages > 0:
            out["pages"] = pages
        desc = _strip_html_description(best_info.get("description") or "")
        if desc:
            out["description"] = desc
        if best_info.get("publisher"):
            out["publisher"] = str(best_info["publisher"]).strip()
        pub_date = str(best_info.get("publishedDate") or "")
        m_y = re.match(r"^(\d{4})", pub_date)
        if m_y:
            out["year"] = m_y.group(1)
        lang_norm = _normalize_language_label(str(best_info.get("language") or ""))
        if lang_norm:
            out["language"] = lang_norm
        for ident in best_info.get("industryIdentifiers") or []:
            if isinstance(ident, dict) and ident.get("identifier"):
                i13, _ = normalize_isbn(str(ident["identifier"]))
                if i13:
                    out["isbn"] = i13
                    break
        rating_str, rating_val, rating_cnt = _format_rating(
            best_info.get("averageRating"),
            best_info.get("ratingsCount"),
        )
        if rating_str:
            out["rating"] = rating_str
            out["rating_value"] = rating_val
            out["ratings_count"] = rating_cnt
        cats = [str(c).strip() for c in (best_info.get("categories") or []) if str(c).strip()][:5]
        if cats:
            out["subjects"] = cats
        image_links = best_info.get("imageLinks") or {}
        if isinstance(image_links, dict):
            raw_cover = (
                image_links.get("large")
                or image_links.get("medium")
                or image_links.get("small")
                or image_links.get("thumbnail")
                or image_links.get("smallThumbnail")
                or ""
            )
            safe_cover = _sanitize_cover_url(raw_cover)
            if safe_cover:
                out["cover"] = safe_cover
        return out

    async def _query_open_library(
        self,
        client: httpx.AsyncClient,
        *,
        title: str,
        author: str,
        isbn13: str,
        language: str,
    ) -> dict[str, Any]:
        """Query Open Library search (and ISBN/work endpoints when appropriate)."""
        out: dict[str, Any] = {}
        work_key_for_desc = ""

        if isbn13:
            isbn_url = f"https://openlibrary.org/isbn/{isbn13}.json"
            try:
                ed_resp = await client.get(isbn_url, follow_redirects=True)
                if ed_resp.status_code == 200:
                    ed = ed_resp.json()
                    if isinstance(ed, dict):
                        ed_pages = normalize_pages(ed.get("number_of_pages"))
                        if ed_pages > 0:
                            out["pages"] = ed_pages
                        pubs = ed.get("publishers") or []
                        if isinstance(pubs, list) and pubs:
                            out["publisher"] = str(pubs[0]).strip()
                        pub_date = str(ed.get("publish_date") or "")
                        m_y = re.search(r"\b(\d{4})\b", pub_date)
                        if m_y:
                            out["year"] = m_y.group(1)
                        ed_desc = ed.get("description")
                        if isinstance(ed_desc, dict):
                            ed_desc = ed_desc.get("value")
                        if ed_desc:
                            out["description"] = _strip_html_description(str(ed_desc))
                        covers = ed.get("covers") or []
                        if isinstance(covers, list) and covers and isinstance(covers[0], int) and covers[0] > 0:
                            safe_cover = _sanitize_cover_url(f"https://covers.openlibrary.org/b/id/{covers[0]}-M.jpg")
                            if safe_cover:
                                out["cover"] = safe_cover
                        works = ed.get("works") or []
                        if isinstance(works, list) and works and isinstance(works[0], dict):
                            work_key_for_desc = str(works[0].get("key") or "")
                        out["isbn"] = isbn13
            except Exception:
                pass

        async def _search_ol(search_params: dict[str, Any], match_isbn: str) -> Optional[dict[str, Any]]:
            search_url = f"https://openlibrary.org/search.json?{urllib.parse.urlencode(search_params)}"
            try:
                resp = await client.get(search_url, follow_redirects=True)
            except Exception:
                return None
            if resp.status_code != 200:
                return None
            try:
                docs = (resp.json() or {}).get("docs") or []
            except Exception:
                return None
            best_score = 0.0
            matched_doc: Optional[dict[str, Any]] = None
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                cand_title = str(doc.get("title") or "")
                cand_authors = [str(a) for a in (doc.get("author_name") or []) if a]
                cand_isbns: list[str] = []
                for raw_i in (doc.get("isbn") or [])[:10]:
                    i13, _ = normalize_isbn(str(raw_i))
                    if i13:
                        cand_isbns.append(i13)
                cand_langs = doc.get("language") or []
                cand_lang = str(cand_langs[0]) if isinstance(cand_langs, list) and cand_langs else ""
                cand_pages = normalize_pages(doc.get("number_of_pages_median"))

                score = _score_candidate(
                    query_title=title,
                    query_author=author,
                    query_isbn=match_isbn,
                    query_lang=language,
                    cand_title=cand_title,
                    cand_authors=cand_authors,
                    cand_isbns=cand_isbns,
                    cand_lang=cand_lang,
                    cand_pages=cand_pages,
                )
                if score > best_score:
                    best_score = score
                    matched_doc = doc
            return matched_doc

        best_doc: Optional[dict[str, Any]] = None
        if isbn13:
            best_doc = await _search_ol({"limit": 8, "isbn": isbn13}, isbn13)

        if (best_doc is None or (not out.get("cover") and not best_doc.get("cover_i"))) and (title or author):
            ta_params: dict[str, Any] = {"limit": 8}
            if title:
                ta_params["title"] = title
            if author:
                ta_params["author"] = author
            fallback_doc = await _search_ol(ta_params, "")
            if best_doc is None:
                best_doc = fallback_doc
            elif fallback_doc and not out.get("cover") and fallback_doc.get("cover_i"):
                safe_cover = _sanitize_cover_url(
                    f"https://covers.openlibrary.org/b/id/{fallback_doc['cover_i']}-M.jpg"
                )
                if safe_cover:
                    out["cover"] = safe_cover

        if not isbn13 and not title and not author:
            return out

        if best_doc:
            if not out.get("pages"):
                med_pages = normalize_pages(best_doc.get("number_of_pages_median"))
                if med_pages > 0:
                    out["pages"] = med_pages
            if not out.get("year") and best_doc.get("first_publish_year"):
                out["year"] = str(best_doc["first_publish_year"]).strip()
            if not out.get("publisher"):
                pubs = best_doc.get("publisher") or []
                if isinstance(pubs, list) and pubs:
                    out["publisher"] = str(pubs[0]).strip()
            if not out.get("language"):
                langs = best_doc.get("language") or []
                if isinstance(langs, list) and langs:
                    lang_norm = _normalize_language_label(str(langs[0]))
                    if lang_norm:
                        out["language"] = lang_norm
            if not out.get("isbn"):
                for raw_i in (best_doc.get("isbn") or [])[:10]:
                    i13, _ = normalize_isbn(str(raw_i))
                    if i13:
                        out["isbn"] = i13
                        break
            rating_str, rating_val, rating_cnt = _format_rating(
                best_doc.get("ratings_average"),
                best_doc.get("ratings_count"),
            )
            if rating_str:
                out["rating"] = rating_str
                out["rating_value"] = rating_val
                out["ratings_count"] = rating_cnt
            subjects = [str(s).strip() for s in (best_doc.get("subject") or []) if str(s).strip()][:5]
            if subjects:
                out["subjects"] = subjects
            if not out.get("cover") and best_doc.get("cover_i"):
                safe_cover = _sanitize_cover_url(
                    f"https://covers.openlibrary.org/b/id/{best_doc['cover_i']}-M.jpg"
                )
                if safe_cover:
                    out["cover"] = safe_cover
            if not work_key_for_desc and best_doc.get("key"):
                work_key_for_desc = str(best_doc["key"])

        if not out.get("description") and re.match(r"^/works/OL\d+W$", work_key_for_desc):
            try:
                w_resp = await client.get(f"https://openlibrary.org{work_key_for_desc}.json", follow_redirects=True)
                if w_resp.status_code == 200:
                    w_data = w_resp.json()
                    if isinstance(w_data, dict):
                        raw_desc = w_data.get("description")
                        if isinstance(raw_desc, dict):
                            raw_desc = raw_desc.get("value")
                        if raw_desc:
                            out["description"] = _strip_html_description(str(raw_desc))
            except Exception:
                pass

        return out

    async def _query_apple_books(
        self,
        client: httpx.AsyncClient,
        *,
        title: str,
        author: str,
        isbn13: str,
        language: str,
    ) -> dict[str, Any]:
        """Query Apple Books / iTunes Search API for ebook covers and metadata (strong Nordic coverage)."""
        term = f"{title} {author}".strip() if title else (isbn13 or author).strip()
        if not term:
            return {}

        lang_norm = _normalize_language_label(language).lower()
        countries = ("dk", "us") if lang_norm in ("", "danish") else ("us", "dk")

        out: dict[str, Any] = {}
        for country in countries:
            params = {
                "term": term,
                "media": "ebook",
                "country": country,
                "limit": 8,
            }
            url = f"https://itunes.apple.com/search?{urllib.parse.urlencode(params)}"
            try:
                resp = await client.get(url, follow_redirects=True)
            except Exception:
                continue
            if resp.status_code != 200:
                continue
            try:
                payload = resp.json()
            except Exception:
                continue
            results = payload.get("results") or []
            if not isinstance(results, list) or not results:
                continue

            best_score = 0.0
            best_item: Optional[dict[str, Any]] = None
            for item in results:
                if not isinstance(item, dict):
                    continue
                cand_title = str(item.get("trackName") or "")
                cand_artist = str(item.get("artistName") or "").strip()
                cand_authors = [cand_artist] if cand_artist else []
                score = _score_candidate(
                    query_title=title,
                    query_author=author,
                    query_isbn="",
                    query_lang=language,
                    cand_title=cand_title,
                    cand_authors=cand_authors,
                    cand_isbns=[],
                    cand_lang="",
                    cand_pages=0,
                )
                if score > best_score:
                    best_score = score
                    best_item = item

            if best_item is None:
                continue

            raw_cover = str(best_item.get("artworkUrl100") or best_item.get("artworkUrl60") or "").strip()
            if raw_cover:
                upgraded = re.sub(r"/\d+x\d+bb(\.[a-z0-9]+)$", r"/600x600bb\1", raw_cover, flags=re.I)
                safe_cover = _sanitize_cover_url(upgraded)
                if safe_cover:
                    out["cover"] = safe_cover

            desc = _strip_html_description(best_item.get("description") or "")
            if desc:
                out["description"] = desc

            rel_date = str(best_item.get("releaseDate") or "")
            m_y = re.match(r"^(\d{4})", rel_date)
            if m_y:
                out["year"] = m_y.group(1)

            rating_str, rating_val, rating_cnt = _format_rating(
                best_item.get("averageUserRating"),
                best_item.get("userRatingCount"),
            )
            if rating_str:
                out["rating"] = rating_str
                out["rating_value"] = rating_val
                out["ratings_count"] = rating_cnt

            genres = [str(g).strip() for g in (best_item.get("genres") or []) if str(g).strip()]
            specific_genres = [g for g in genres if g.lower() not in ("books", "bøger")]
            chosen_genres = (specific_genres or genres)[:5]
            if chosen_genres:
                out["subjects"] = chosen_genres

            break

        return out

    def _merge_base_with_metadata(
        self,
        base: dict[str, Any],
        extra: dict[str, Any],
        *,
        sources: list[str],
    ) -> dict[str, Any]:
        merged = dict(base)
        base_pages = normalize_pages(base.get("pages"))
        if base_pages > 0:
            merged["pages"] = base_pages
            merged["pages_estimated"] = False
        elif normalize_pages(extra.get("pages")) > 0:
            merged["pages"] = normalize_pages(extra.get("pages"))
            merged["pages_estimated"] = bool(extra.get("pages_estimated", True))

        for field in (
            "description",
            "publisher",
            "year",
            "isbn",
            "series",
            "language",
            "subjects",
            "cover",
            "rating",
            "rating_value",
            "ratings_count",
        ):
            if _is_empty_val(merged.get(field)) and not _is_empty_val(extra.get(field)):
                merged[field] = extra[field]

        if merged.get("language") and not merged.get("lang"):
            merged["lang"] = merged["language"]
        merged["metadata_sources"] = list(sources)
        merged["enriched"] = bool(sources)
        return merged

    async def enrich_book(
        self,
        *,
        md5: str = "",
        title: str = "",
        author: str = "",
        isbn: str = "",
        year: str = "",
        language: str = "",
        publisher: str = "",
        pages: Any = "",
        series: str = "",
        force_refresh: bool = False,
        db: Optional[Database] = None,
    ) -> dict[str, Any]:
        """Enrich metadata for a single book on demand, backed by SQLite caching."""
        clean_md5 = (md5 or "").strip().lower()
        if not re.match(r"^[0-9a-f]{32}$", clean_md5):
            clean_md5 = ""

        clean_title = clean_book_title(title)
        clean_author = clean_book_author(author)
        isbn13 = extract_isbn_from_text(isbn)
        norm_key = build_norm_key(clean_title or title, clean_author or author)
        base_pages = normalize_pages(pages)

        base: dict[str, Any] = {
            "md5": clean_md5,
            "title": (title or clean_title).strip(),
            "author": (author or clean_author).strip(),
            "isbn": isbn13,
            "year": (year or "").strip(),
            "language": _normalize_language_label(language),
            "lang": _normalize_language_label(language),
            "publisher": (publisher or "").strip(),
            "pages": base_pages if base_pages > 0 else "",
            "pages_estimated": False,
            "series": (series or "").strip(),
        }

        own_db = False
        if db is None:
            db = Database()
            own_db = True

        try:
            if not force_refresh:
                cached = db.get_cached_book_metadata(
                    md5=clean_md5,
                    isbn13=isbn13,
                    norm_key=norm_key,
                )
                if cached:
                    cached_meta = cached.get("metadata") or {}
                    sources = cached.get("sources") or []
                    merged = self._merge_base_with_metadata(base, cached_meta, sources=sources)
                    return {
                        "status": "ok",
                        "cached": True,
                        "enriched": bool(sources),
                        "sources": sources,
                        "metadata": merged,
                    }

            goodreads_meta = self._lookup_local_goodreads(
                db,
                md5=clean_md5,
                isbn13=isbn13,
                norm_key=norm_key,
                title=clean_title or title,
                author=clean_author or author,
            )
            if not isbn13 and goodreads_meta.get("isbn"):
                isbn13 = str(goodreads_meta["isbn"])

            libgen_detail: dict[str, Any] = {}
            gb_meta: dict[str, Any] = {}
            ol_meta: dict[str, Any] = {}
            apple_meta: dict[str, Any] = {}

            async with httpx.AsyncClient(
                timeout=self.timeout,
                headers={"User-Agent": BROWSER_UA},
                verify=True,
                follow_redirects=False,
            ) as client:
                if not isbn13 and clean_md5 and self.mirror_prober is not None:
                    libgen_detail = await self._fetch_libgen_detail(client, clean_md5)
                    if libgen_detail.get("isbn"):
                        isbn13 = str(libgen_detail["isbn"])

                gb_task = self._query_google_books(
                    client,
                    title=clean_title,
                    author=clean_author,
                    isbn13=isbn13,
                    language=base["language"],
                )
                ol_task = self._query_open_library(
                    client,
                    title=clean_title,
                    author=clean_author,
                    isbn13=isbn13,
                    language=base["language"],
                )
                apple_task = self._query_apple_books(
                    client,
                    title=clean_title,
                    author=clean_author,
                    isbn13=isbn13,
                    language=base["language"],
                )
                gb_res, ol_res, apple_res = await asyncio.gather(
                    gb_task, ol_task, apple_task, return_exceptions=True
                )
                if isinstance(gb_res, dict):
                    gb_meta = gb_res
                if isinstance(ol_res, dict):
                    ol_meta = ol_res
                if isinstance(apple_res, dict):
                    apple_meta = apple_res

                if (
                    not libgen_detail
                    and clean_md5
                    and self.mirror_prober is not None
                    and not (
                        gb_meta.get("cover")
                        or ol_meta.get("cover")
                        or apple_meta.get("cover")
                        or goodreads_meta.get("cover")
                    )
                ):
                    libgen_detail = await self._fetch_libgen_detail(client, clean_md5)

            sources: list[str] = []
            combined: dict[str, Any] = {}

            def _apply_layer(layer: dict[str, Any], source_name: str, *, estimated_pages: bool = True) -> None:
                if not layer:
                    return
                used = False
                for k, v in layer.items():
                    if _is_empty_val(v):
                        continue
                    if _is_empty_val(combined.get(k)):
                        combined[k] = v
                        if k == "pages":
                            combined["pages_estimated"] = estimated_pages
                        used = True
                if used:
                    sources.append(source_name)

            # Conservative priority:
            # pages: existing Libgen -> Libgen detail -> Google Books -> Open Library -> local Goodreads
            # description: Google Books -> Open Library -> Libgen detail
            if base_pages <= 0:
                if normalize_pages(libgen_detail.get("pages")) > 0:
                    combined["pages"] = normalize_pages(libgen_detail["pages"])
                    combined["pages_estimated"] = False
                    if "libgen_detail" not in sources:
                        sources.append("libgen_detail")
                elif normalize_pages(gb_meta.get("pages")) > 0:
                    combined["pages"] = normalize_pages(gb_meta["pages"])
                    combined["pages_estimated"] = True
                    if "google_books" not in sources:
                        sources.append("google_books")
                elif normalize_pages(ol_meta.get("pages")) > 0:
                    combined["pages"] = normalize_pages(ol_meta["pages"])
                    combined["pages_estimated"] = True
                    if "open_library" not in sources:
                        sources.append("open_library")
                elif normalize_pages(goodreads_meta.get("pages")) > 0:
                    combined["pages"] = normalize_pages(goodreads_meta["pages"])
                    combined["pages_estimated"] = True
                    if "goodreads" not in sources:
                        sources.append("goodreads")

            _apply_layer(gb_meta, "google_books", estimated_pages=True)
            _apply_layer(ol_meta, "open_library", estimated_pages=True)
            _apply_layer(apple_meta, "apple_books", estimated_pages=True)
            _apply_layer(libgen_detail, "libgen_detail", estimated_pages=False)
            _apply_layer(goodreads_meta, "goodreads", estimated_pages=True)

            # Deduplicate sources while preserving order
            dedup_sources = list(dict.fromkeys(sources))

            final_isbn = str(combined.get("isbn") or isbn13 or "")
            cache_key = clean_md5 or (f"isbn:{final_isbn}" if final_isbn else norm_key)
            if cache_key:
                ttl = 30 * 86400 if dedup_sources else 86400
                db.save_cached_book_metadata(
                    cache_key=cache_key,
                    metadata=combined,
                    md5=clean_md5,
                    isbn13=final_isbn,
                    norm_key=norm_key,
                    sources=dedup_sources,
                    ttl_seconds=ttl,
                )

            merged = self._merge_base_with_metadata(base, combined, sources=dedup_sources)
            return {
                "status": "ok",
                "cached": False,
                "enriched": bool(dedup_sources),
                "sources": dedup_sources,
                "metadata": merged,
            }
        finally:
            if own_db and db is not None:
                try:
                    db.close()
                except Exception:
                    pass

    def _normalize_cover_to_jpeg(self, raw_bytes: bytes) -> Optional[bytes]:
        """Validate image bytes (rejecting < 40x40 placeholders) and encode as clean RGB JPEG."""
        if not raw_bytes or len(raw_bytes) > MAX_COVER_BYTES:
            return None
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                width, height = img.size
                if width < 40 or height < 40:
                    return None
                if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[3])
                    rgb = bg
                elif img.mode != "RGB":
                    rgb = img.convert("RGB")
                else:
                    rgb = img.copy()
                if rgb.width > 800 or rgb.height > 1200:
                    rgb.thumbnail((800, 1200), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=85, optimize=True)
                return buf.getvalue()
        except Exception:
            return None

    async def fetch_cover_jpeg(
        self,
        *,
        md5: str = "",
        isbn: str = "",
        cover_url: str = "",
        title: str = "",
        author: str = "",
        db: Optional[Database] = None,
    ) -> Optional[bytes]:
        """Resolve, validate, normalize, and cache a book cover as JPEG bytes."""
        clean_md5 = (md5 or "").strip().lower()
        if not re.match(r"^[0-9a-f]{32}$", clean_md5):
            clean_md5 = ""

        isbn13, isbn10 = normalize_isbn(isbn)
        if not isbn13:
            extracted = extract_isbn_from_text(isbn)
            if extracted:
                isbn13, isbn10 = normalize_isbn(extracted)

        cached_cover = ""
        cached_title = ""
        cached_author = ""
        own_db = False
        if db is None:
            db = Database()
            own_db = True

        try:
            cached = db.get_cached_book_metadata(md5=clean_md5, isbn13=isbn13)
            if cached and isinstance(cached.get("metadata"), dict):
                meta = cached["metadata"]
                cached_cover = str(meta.get("cover") or "").strip()
                cached_title = str(meta.get("title") or "").strip()
                cached_author = str(meta.get("author") or "").strip()
                if not isbn13 and meta.get("isbn"):
                    isbn13, isbn10 = normalize_isbn(str(meta["isbn"]))
        except Exception:
            pass
        finally:
            if own_db and db is not None:
                try:
                    db.close()
                except Exception:
                    pass

        eff_title = (title or cached_title).strip()
        eff_author = (author or cached_author).strip()

        extra_hosts: set[str] = set()
        try:
            from ordpresse.services.mirror_prober import LIBGEN_CANDIDATES

            for m_url in LIBGEN_CANDIDATES:
                host = (urllib.parse.urlsplit(str(m_url)).hostname or "").rstrip(".").lower()
                if host:
                    extra_hosts.add(host)
        except Exception:
            pass
        if self.mirror_prober is not None:
            try:
                cached_mirrors = getattr(self.mirror_prober, "_cache", None) or {}
                for m_url in cached_mirrors.get("flat_mirrors", {}).get("libgen", []):
                    host = (urllib.parse.urlsplit(str(m_url)).hostname or "").rstrip(".").lower()
                    if host:
                        extra_hosts.add(host)
            except Exception:
                pass

        safe_passed = _is_allowed_cover_url(cover_url, extra_hosts=extra_hosts)
        safe_cached = _is_allowed_cover_url(cached_cover, extra_hosts=extra_hosts)

        cache_id = (
            isbn13
            or clean_md5
            or (hashlib.sha256(safe_passed.encode("utf-8")).hexdigest()[:16] if safe_passed else "")
            or (
                hashlib.sha256(build_norm_key(eff_title, eff_author).encode("utf-8")).hexdigest()[:16]
                if eff_title
                else ""
            )
        )
        if not cache_id:
            return None

        cache_dir = _get_cover_cache_dir()
        cache_path = cache_dir / f"{cache_id}.jpg"
        try:
            if cache_path.is_file():
                st = cache_path.stat()
                if st.st_size > 0 and (time.time() - st.st_mtime) < COVER_CACHE_TTL_SECONDS:
                    return cache_path.read_bytes()
        except Exception:
            pass

        candidates: list[str] = []

        def _add_candidate(u: str) -> None:
            allowed = _is_allowed_cover_url(u, extra_hosts=extra_hosts)
            if allowed and allowed not in candidates:
                candidates.append(allowed)

        if safe_passed:
            _add_candidate(safe_passed)
        if safe_cached:
            _add_candidate(safe_cached)
        if isbn13:
            _add_candidate(f"https://covers.openlibrary.org/b/isbn/{isbn13}-L.jpg?default=false")
        if isbn10 and isbn13.startswith("978"):
            _add_candidate(f"https://covers.openlibrary.org/b/isbn/{isbn10}-L.jpg?default=false")

        has_google_cand = any("books.google" in c for c in candidates)
        tried: set[str] = set()

        async with httpx.AsyncClient(
            timeout=self.timeout,
            headers={"User-Agent": BROWSER_UA},
            verify=True,
            follow_redirects=False,
        ) as client:
            async def _try_candidate(cand_url: str) -> Optional[bytes]:
                if not cand_url or cand_url in tried:
                    return None
                tried.add(cand_url)
                try:
                    cand_host = (urllib.parse.urlsplit(cand_url).hostname or "").rstrip(".").lower()
                    req_headers = {"Referer": f"https://{cand_host}/"} if cand_host and cand_host in extra_hosts else None
                    resp = await safe_httpx_get(
                        client,
                        cand_url,
                        headers=req_headers,
                        require_https=True,
                    )
                    if resp.status_code != 200 or not resp.content:
                        return None
                    jpeg_bytes = self._normalize_cover_to_jpeg(resp.content)
                    if jpeg_bytes:
                        tmp_path = cache_dir / f".{cache_id}.{uuid.uuid4().hex[:8]}.tmp"
                        try:
                            tmp_path.write_bytes(jpeg_bytes)
                            os.replace(tmp_path, cache_path)
                        except Exception:
                            tmp_path.unlink(missing_ok=True)
                        return jpeg_bytes
                except Exception:
                    return None
                return None

            for cand_url in candidates:
                jpeg_bytes = await _try_candidate(cand_url)
                if jpeg_bytes:
                    return jpeg_bytes

            if isbn13 and not has_google_cand:
                gb_meta = await self._query_google_books(
                    client,
                    title="",
                    author="",
                    isbn13=isbn13,
                    language="",
                )
                gb_cover = _is_allowed_cover_url(str(gb_meta.get("cover") or ""), extra_hosts=extra_hosts)
                if gb_cover:
                    jpeg_bytes = await _try_candidate(gb_cover)
                    if jpeg_bytes:
                        return jpeg_bytes

            if clean_md5 and self.mirror_prober is not None:
                lg_detail = await self._fetch_libgen_detail(client, clean_md5)
                lg_cover = _is_allowed_cover_url(str(lg_detail.get("cover") or ""), extra_hosts=extra_hosts)
                if lg_cover:
                    jpeg_bytes = await _try_candidate(lg_cover)
                    if jpeg_bytes:
                        return jpeg_bytes

            if eff_title:
                apple_meta = await self._query_apple_books(
                    client,
                    title=clean_book_title(eff_title),
                    author=clean_book_author(eff_author),
                    isbn13=isbn13,
                    language="",
                )
                apple_cover = _is_allowed_cover_url(str(apple_meta.get("cover") or ""), extra_hosts=extra_hosts)
                if apple_cover:
                    jpeg_bytes = await _try_candidate(apple_cover)
                    if jpeg_bytes:
                        return jpeg_bytes

        return None
