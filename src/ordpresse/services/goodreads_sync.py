"""Goodreads automatic reading-progress, shelf, date, and edition-matching sync service."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
import io
import json
import logging
import math
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable, Optional
from urllib.parse import quote_plus, urljoin, urlparse
import zipfile

from bs4 import BeautifulSoup
import httpx

from ordpresse.db import Database
from ordpresse.net_security import validate_outbound_url
from ordpresse.services.opds_service import get_books_dir

logger = logging.getLogger(__name__)

GOODREADS_BASE_URL = "https://www.goodreads.com"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

UNWANTED_FORMAT_KEYWORDS = (
    "audiobook",
    "audible",
    "audio cd",
    "mp3 cd",
    "cd-audio",
    "box set",
    "boxed set",
    "omnibus",
    "study guide",
    "summary",
    "workbook",
    "teacher's guide",
)

PREFERRED_FORMAT_KEYWORDS = (
    "paperback",
    "hardcover",
    "kindle",
    "ebook",
    "mass market",
)

WTR_START_THRESHOLD_PCT = 3.0
SESSION_START_THRESHOLD_PCT = 3.0
MIN_SESSION_SECONDS = 300


def evaluate_auto_sync_eligibility(
    *,
    percentage: float,
    cfg: dict,
    finished: bool = False,
    rating: Optional[int] = None,
    force: bool = False,
    session_seconds: int = 0,
    is_in_wtr: bool = False,
    already_active_on_goodreads: bool = False,
) -> tuple[bool, str, str]:
    """
    Determine whether a reading progress event should trigger Goodreads sync.
    Applies identically to EPUB and PDF files (no format exclusion).
    """
    pct = max(0.0, min(100.0, float(percentage or 0.0)))
    start_thresh = float(cfg.get("start_threshold_pct", 10.0))
    finish_thresh = float(cfg.get("finish_threshold_pct", 98.0))
    wtr_thresh = min(WTR_START_THRESHOLD_PCT, start_thresh)
    session_pct_thresh = min(SESSION_START_THRESHOLD_PCT, start_thresh)

    if force or finished or rating is not None:
        return True, "explicit", ""
    if already_active_on_goodreads:
        return True, "active", ""
    if pct >= finish_thresh:
        return True, "finished_threshold", ""
    if pct >= start_thresh:
        return True, "threshold_met", ""
    if is_in_wtr and pct >= wtr_thresh:
        return True, "want_to_read", ""
    if int(session_seconds or 0) >= MIN_SESSION_SECONDS and pct >= session_pct_thresh:
        return True, "session_duration", ""

    if pct <= 2.0:
        return False, "just_opened", f"Bare åbnet ({int(round(pct))} %)"
    if is_in_wtr:
        return False, "below_wtr_threshold", f"På Want-to-Read · starter ved {wtr_thresh:g} %"
    return False, "below_threshold", f"Under startgrænse · starter ved {start_thresh:g} %"


class GoodreadsAuthError(Exception):
    """Raised when Goodreads returns a login wall or invalidates the session cookie."""


class GoodreadsSyncError(Exception):
    """Raised on transient or unexpected Goodreads HTTP/parsing failures."""


# ---------------------------------------------------------------------
# ISBN & Text Normalization Utilities
# ---------------------------------------------------------------------


def _isbn10_check_digit(body9: str) -> str:
    total = sum((10 - idx) * int(ch) for idx, ch in enumerate(body9))
    rem = (11 - (total % 11)) % 11
    return "X" if rem == 10 else str(rem)


def _isbn13_check_digit(body12: str) -> str:
    total = sum((1 if idx % 2 == 0 else 3) * int(ch) for idx, ch in enumerate(body12))
    return str((10 - (total % 10)) % 10)


def normalize_isbn(raw: str) -> tuple[str, str]:
    """Validate and normalize a raw ISBN string into (isbn13, isbn10). Returns ('', '') if invalid."""
    if not raw:
        return "", ""
    cleaned = re.sub(r"[^0-9Xx]", "", raw.upper())
    if len(cleaned) == 13 and cleaned.isdigit() and cleaned[:3] in ("978", "979"):
        if cleaned[-1] == _isbn13_check_digit(cleaned[:12]):
            isbn10 = ""
            if cleaned.startswith("978"):
                body9 = cleaned[3:12]
                isbn10 = body9 + _isbn10_check_digit(body9)
            return cleaned, isbn10
    elif len(cleaned) == 10 and cleaned[:9].isdigit() and (cleaned[9].isdigit() or cleaned[9] == "X"):
        if cleaned[9] == _isbn10_check_digit(cleaned[:9]):
            body12 = "978" + cleaned[:9]
            isbn13 = body12 + _isbn13_check_digit(body12)
            return isbn13, cleaned
    return "", ""


MAX_ISBN_ENTRY_BYTES = 2 * 1024 * 1024


def _read_epub_zip_limited(zf: zipfile.ZipFile, name: str, max_bytes: int = MAX_ISBN_ENTRY_BYTES) -> bytes:
    """Safely read an OPF/container XML entry from an EPUB ZIP with a strict byte limit."""
    if not name or "\x00" in name or "\\" in name or name.startswith("/") or ".." in PurePosixPath(name).parts:
        return b""
    info = zf.getinfo(name)
    if info.file_size > max_bytes:
        return b""
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return b""
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_isbn_from_zip(zf: zipfile.ZipFile) -> str:
    """Extract a validated ISBN-13 from an open EPUB ZipFile's OPF metadata."""
    names = zf.namelist()
    opf_path = None
    if "META-INF/container.xml" in names:
        container = _read_epub_zip_limited(zf, "META-INF/container.xml").decode("utf-8", errors="ignore")
        m = re.search(r'full-path=["\']([^"\']+\.opf)["\']', container, re.I)
        if m:
            opf_path = m.group(1).strip()
    if not opf_path:
        for name in names:
            if name.lower().endswith(".opf"):
                opf_path = name
                break
    if not opf_path or opf_path not in names:
        return ""
    opf_xml = _read_epub_zip_limited(zf, opf_path).decode("utf-8", errors="ignore")
    if not opf_xml:
        return ""

    try:
        soup = BeautifulSoup(opf_xml, "xml")
    except Exception:
        soup = BeautifulSoup(opf_xml, "html.parser")

    identifiers = soup.find_all(["dc:identifier", "identifier"])
    fallback_isbn = ""
    for ident in identifiers:
        text = ident.get_text(" ", strip=True)
        scheme = (ident.get("opf:scheme") or ident.get("scheme") or "").lower()
        ident_id = (ident.get("id") or "").lower()
        isbn13, _ = normalize_isbn(text)
        if not isbn13:
            m = re.search(r"(?:isbn[:\s-]*)([0-9X\-]{10,17})", text, re.I)
            if m:
                isbn13, _ = normalize_isbn(m.group(1))
        if isbn13:
            if "isbn" in scheme or "isbn" in ident_id or "isbn" in text.lower():
                return isbn13
            if not fallback_isbn:
                fallback_isbn = isbn13
    return fallback_isbn


def extract_isbn_from_epub(epub_bytes: bytes) -> str:
    """Extract a validated ISBN-13 from an EPUB's OPF metadata, or '' if none found."""
    if not epub_bytes:
        return ""
    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
            return _extract_isbn_from_zip(zf)
    except Exception:
        return ""


def find_local_epub_isbn(db: Database, partial_md5: str = "", title: str = "", author: str = "") -> str:
    """Attempt to locate the EPUB in data/books/ and extract its ISBN-13."""
    books_dir = get_books_dir()
    if not books_dir.is_dir():
        return ""
    resolved_books_dir = books_dir.resolve()

    candidates: list[Path] = []
    if partial_md5:
        rec = db.get_downloaded_book(partial_md5.strip().lower())
        if rec and rec.get("filename"):
            p = (resolved_books_dir / Path(str(rec["filename"]).replace("\\", "/")).name).resolve()
            if p.is_relative_to(resolved_books_dir) and p.is_file():
                candidates.append(p)

    if not candidates and title:
        norm_target = db.normalize_book_key(title, author)
        norm_title_only = db.normalize_book_key(title, "")
        for rec in db.list_downloaded_books():
            rec_norm = db.normalize_book_key(rec.get("title", ""), rec.get("author", ""))
            rec_title_only = db.normalize_book_key(rec.get("title", ""), "")
            if (norm_target and rec_norm == norm_target) or (norm_title_only and rec_title_only == norm_title_only):
                p = (resolved_books_dir / Path(str(rec.get("filename") or "").replace("\\", "/")).name).resolve()
                if p.is_relative_to(resolved_books_dir) and p.is_file():
                    candidates.append(p)
                    break

    for path in candidates:
        try:
            with zipfile.ZipFile(path, "r") as zf:
                isbn13 = _extract_isbn_from_zip(zf)
            if isbn13:
                return isbn13
        except Exception:
            continue
    return ""


def _clean_text(s: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", s or "")
    s = re.sub(r"\s*:\s*.*$", "", s)  # strip subtitle for base comparison
    s = re.sub(r"[^a-z0-9æøåäöü]+", " ", s.lower())
    return " ".join(s.split())


def _text_similarity(a: str, b: str) -> float:
    na = _clean_text(a)
    nb = _clean_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        shorter = min(len(na), len(nb))
        longer = max(len(na), len(nb))
        return max(0.82, shorter / max(1, longer))
    return SequenceMatcher(None, na, nb).ratio()


def _author_similarity(a: str, b: str) -> float:
    """Compare author strings, handling 'Last, First' vs 'First Last'."""
    def _norm_tokens(s: str) -> set[str]:
        parts = re.sub(r"[^a-z0-9æøåäöü]+", " ", (s or "").lower()).split()
        return {p for p in parts if len(p) > 1}

    ta = _norm_tokens(a)
    tb = _norm_tokens(b)
    if not ta or not tb:
        return 0.0
    if ta == tb:
        return 1.0
    inter = len(ta & tb)
    if inter == 0:
        return 0.0
    return inter / max(len(ta), len(tb))


def _is_unwanted_format(fmt: str, title: str = "") -> bool:
    hay = f"{fmt} {title}".lower()
    return any(kw in hay for kw in UNWANTED_FORMAT_KEYWORDS)


def _is_preferred_format(fmt: str) -> bool:
    low = (fmt or "").lower()
    return any(kw in low for kw in PREFERRED_FORMAT_KEYWORDS)


def _parse_int(text: str) -> int:
    digits = re.sub(r"[^0-9]", "", text or "")
    return int(digits) if digits else 0


def parse_goodreads_avg_rating(raw: Any) -> Optional[float]:
    """Parse and validate a Goodreads average star rating strictly within (0.0, 5.0]."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        fval = float(raw)
        if not math.isfinite(fval) or fval <= 0.0 or fval > 5.0:
            return None
        return round(fval, 2)
    txt = str(raw).strip()
    if not txt:
        return None
    m = re.fullmatch(r"([0-5](?:[.,]\d{1,2})?)", txt)
    if not m:
        return None
    fval = float(m.group(1).replace(",", "."))
    if not math.isfinite(fval) or fval <= 0.0 or fval > 5.0:
        return None
    return round(fval, 2)


def _is_inside_excluded_rating_scope(el: Any) -> bool:
    """Return True if a BeautifulSoup element lives inside a review card or related-works block."""
    cur = el
    while cur is not None and getattr(cur, "name", None):
        tag = str(cur.name).lower()
        classes = cur.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        cls_set = {str(c).lower() for c in classes}
        testid = str(cur.get("data-testid") or "").lower()
        el_id = str(cur.get("id") or "").lower()
        if (
            (tag == "article" and "reviewcard" in cls_set)
            or testid in ("reviewcard", "relatedworks")
            or el_id == "relatedworks"
            or "bookcarousel" in cls_set
            or "friendreviews" in cls_set
            or "reviewcard" in cls_set
        ):
            return True
        cur = cur.parent
    return False


def _extract_next_data_primary_rating(soup: BeautifulSoup, current_book_id: str = "") -> tuple[Optional[float], int]:
    """Extract (avg_rating, ratings_count) strictly from the primary Book/Work in __NEXT_DATA__ apolloState."""
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        return None, 0
    try:
        data = json.loads(script.string)
    except Exception:
        return None, 0
    if not isinstance(data, dict):
        return None, 0

    apollo = (((data.get("props") or {}).get("pageProps") or {}).get("apolloState"))
    if not isinstance(apollo, dict):
        return None, 0

    def _deref(node: Any) -> Any:
        if isinstance(node, dict) and "__ref" in node:
            return apollo.get(str(node["__ref"]))
        return node

    def _stats_from_obj(obj: Any) -> tuple[Optional[float], int]:
        if not isinstance(obj, dict):
            return None, 0
        stats = obj.get("stats")
        if not isinstance(stats, dict):
            return None, 0
        avg = parse_goodreads_avg_rating(stats.get("averageRating"))
        cnt_raw = stats.get("ratingsCount")
        cnt = 0
        if cnt_raw not in (None, "") and not isinstance(cnt_raw, bool):
            try:
                cnt = max(0, int(cnt_raw))
            except (TypeError, ValueError):
                cnt = _parse_ratings_count(str(cnt_raw))
        return avg, cnt

    best_avg: Optional[float] = None
    best_cnt = 0

    def _consider(obj: Any) -> None:
        nonlocal best_avg, best_cnt
        if not isinstance(obj, dict):
            return
        avg, cnt = _stats_from_obj(obj)
        if avg is not None and best_avg is None:
            best_avg = avg
        if cnt > 0 and best_cnt == 0:
            best_cnt = cnt
        work = _deref(obj.get("work"))
        if isinstance(work, dict):
            w_avg, w_cnt = _stats_from_obj(work)
            if w_avg is not None and best_avg is None:
                best_avg = w_avg
            if w_cnt > 0 and best_cnt == 0:
                best_cnt = w_cnt

    root_q = apollo.get("ROOT_QUERY")
    if isinstance(root_q, dict):
        for k, v in root_q.items():
            kl = str(k)
            if kl.startswith("getBookByLegacyId") or kl.startswith("getWork"):
                if (
                    current_book_id
                    and kl.startswith("getBookByLegacyId")
                    and not re.search(rf"(?<!\d){re.escape(str(current_book_id))}(?!\d)", kl)
                ):
                    continue
                _consider(_deref(v))
                if best_avg is not None:
                    return best_avg, best_cnt

    if current_book_id:
        for k, v in apollo.items():
            if not str(k).startswith("Book:") or not isinstance(v, dict):
                continue
            legacy_id = str(v.get("legacyId") or "")
            if legacy_id == str(current_book_id):
                _consider(v)
                if best_avg is not None:
                    return best_avg, best_cnt

    return best_avg, best_cnt


def _extract_book_page_rating(soup: BeautifulSoup, *, current_book_id: str = "") -> tuple[Optional[float], int]:
    """Extract (avg_rating, ratings_count) for the primary book from a Goodreads book page."""
    avg_rating: Optional[float] = None
    ratings_count = 0

    # Priority 1: Schema.org JSON-LD (supports single dict, list, or @graph)
    def _iter_ld_books(node: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        if isinstance(node, list):
            for el in node:
                found.extend(_iter_ld_books(el))
        elif isinstance(node, dict):
            node_type = node.get("@type")
            if node_type == "Book" or (isinstance(node_type, list) and "Book" in node_type):
                found.append(node)
            graph = node.get("@graph")
            if isinstance(graph, list):
                found.extend(_iter_ld_books(graph))
        return found

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            ld_raw = json.loads(script.string or "")
        except Exception:
            continue
        for ld in _iter_ld_books(ld_raw):
            agg = ld.get("aggregateRating") or {}
            if isinstance(agg, dict):
                if avg_rating is None:
                    avg_rating = parse_goodreads_avg_rating(agg.get("ratingValue"))
                if ratings_count <= 0 and agg.get("ratingCount") not in (None, ""):
                    try:
                        ratings_count = max(0, int(agg.get("ratingCount") or 0))
                    except (TypeError, ValueError):
                        ratings_count = _parse_ratings_count(str(agg.get("ratingCount") or ""))
            if avg_rating is not None and ratings_count > 0:
                return avg_rating, ratings_count

    # Priority 2: Modern Goodreads book page DOM (excluding review/related cards)
    for r_el in soup.select(".RatingStatistics__rating"):
        if _is_inside_excluded_rating_scope(r_el):
            continue
        cand_avg = parse_goodreads_avg_rating(r_el.get_text(" ", strip=True))
        if cand_avg is not None and avg_rating is None:
            avg_rating = cand_avg
            break
    if ratings_count <= 0:
        for c_el in soup.select("[data-testid='ratingsCount']"):
            if _is_inside_excluded_rating_scope(c_el):
                continue
            parsed_cnt = _parse_ratings_count(c_el.get_text(" ", strip=True))
            if parsed_cnt > 0:
                ratings_count = parsed_cnt
                break

    if avg_rating is not None and ratings_count > 0:
        return avg_rating, ratings_count

    # Priority 3: Classic Goodreads book page DOM
    if avg_rating is None:
        val_el = soup.select_one("span[itemprop='ratingValue']")
        if val_el and not _is_inside_excluded_rating_scope(val_el):
            avg_rating = parse_goodreads_avg_rating(val_el.get_text(" ", strip=True))
    if ratings_count <= 0:
        meta_cnt = soup.select_one("meta[itemprop='ratingCount']")
        if meta_cnt and meta_cnt.get("content"):
            ratings_count = _parse_ratings_count(str(meta_cnt.get("content") or ""))
        if ratings_count <= 0:
            rev_link = soup.select_one("a[href='#other_reviews']")
            if rev_link and not _is_inside_excluded_rating_scope(rev_link):
                txt = rev_link.get_text(" ", strip=True)
                if "rating" in txt.lower():
                    ratings_count = _parse_ratings_count(txt)

    if avg_rating is not None and ratings_count > 0:
        return avg_rating, ratings_count

    # Priority 4: __NEXT_DATA__ primary Book/Work only
    next_avg, next_cnt = _extract_next_data_primary_rating(soup, current_book_id=current_book_id)
    if avg_rating is None and next_avg is not None:
        avg_rating = next_avg
    if ratings_count <= 0 and next_cnt > 0:
        ratings_count = next_cnt

    return avg_rating, ratings_count


def _parse_ratings_count(text: str) -> int:
    """Parse integer or human-readable rating counts ('1.3 million ratings', '56.7 thousand', '12,345')."""
    if not text:
        return 0
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(million|thousand|[km])\b", text, re.I)
    if m:
        num_str = m.group(1).replace(",", ".")
        try:
            val = float(num_str)
        except ValueError:
            return 0
        unit = m.group(2).lower()
        if unit in ("million", "m"):
            return int(val * 1_000_000)
        if unit in ("thousand", "k"):
            return int(val * 1_000)
    m_num = re.search(r"([\d,.\s]+)\s+rating", text, re.I)
    if m_num:
        return _parse_int(m_num.group(1))
    return _parse_int(text)


# ---------------------------------------------------------------------
# Goodreads HTML / JSON Response Parsers
# ---------------------------------------------------------------------


def is_login_response(html: str, final_url: str = "") -> bool:
    """Detect silent Goodreads session expiry (200 OK redirected/rendered as login page)."""
    url_low = (final_url or "").lower()
    if "/user/sign_in" in url_low or "/ap/signin" in url_low:
        return True
    if not html:
        return True
    low = html.lower()
    if 'name="ap_signin_form"' in low or 'id="ap_signin_form"' in low:
        return True
    if "/user/sign_in" in low and ("sign in to goodreads" in low or "continue with amazon" in low):
        if "/user/show/" not in low and 'data-user-id="' not in low:
            return True
    if "<title>sign in" in low:
        return True
    return False


def is_bot_challenge_response(status_code: int, html_text: str) -> bool:
    """Detect AWS WAF / CAPTCHA bot challenge responses (commonly HTTP 202 on Goodreads)."""
    if status_code == 202:
        return True
    if not html_text:
        return False
    low = html_text.lower()
    return any(
        marker in low
        for marker in (
            "verify that you're not a robot",
            "awswaf",
            "captcha-delivery",
            "challenge-container",
        )
    )


def extract_csrf_token(html: str) -> str:
    """Extract Goodreads Rails CSRF authenticity_token from HTML meta or form input."""
    if not html:
        return ""
    m = re.search(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
    if m:
        return m.group(1).strip()
    m2 = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']csrf-token["\']', html, re.I)
    if m2:
        return m2.group(1).strip()
    m3 = re.search(r'name=["\']authenticity_token["\'][^>]+value=["\']([^"\']+)["\']', html, re.I)
    if m3:
        return m3.group(1).strip()
    return ""


def parse_cookie_header_to_dict(cookie_header: str) -> dict[str, str]:
    """Parse an HTTP Cookie header string into a {name: value} mapping."""
    cookies: dict[str, str] = {}
    for part in (cookie_header or "").split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        name = name.strip()
        if not name:
            continue
        cookies[name] = value.strip()
    return cookies


def merge_cookies_into_header(existing_header: str, client_cookies: httpx.Cookies) -> str:
    """Merge updated non-expired Goodreads cookies from an httpx.Cookies jar into a Cookie header."""
    merged = parse_cookie_header_to_dict(existing_header)
    for cookie_obj in client_cookies.jar:
        if cookie_obj.is_expired():
            continue
        domain = str(getattr(cookie_obj, "domain", "") or "").lstrip(".").lower()
        if domain and not domain.endswith("goodreads.com"):
            continue
        if cookie_obj.name and cookie_obj.value is not None:
            merged[cookie_obj.name] = cookie_obj.value
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def extract_user_identity(html: str, final_url: str = "") -> tuple[str, str]:
    """Extract (user_id, user_name) from a logged-in Goodreads HTML page or redirect URL."""
    user_id = ""
    user_name = ""

    if final_url:
        m_url = re.search(r"/(?:review/list|user/show)/(\d+)(?:-([^/?#]+))?", final_url)
        if m_url:
            user_id = m_url.group(1)
            if m_url.group(2):
                user_name = m_url.group(2).replace("-", " ").title()

    if not html:
        return user_id, user_name

    soup = BeautifulSoup(html, "html.parser")

    # 1. Search header/nav profile links first so another reader's link in page body isn't picked
    search_scopes = list(soup.select("header, nav, .siteHeader")) or []
    search_scopes.append(soup)
    profile_href_re = re.compile(r"/(?:user/show|review/list)/(\d+)")
    for scope in search_scopes:
        for a in scope.find_all("a", href=profile_href_re):
            href = a.get("href", "")
            m = re.search(r"/(?:user/show|review/list)/(\d+)(?:-([^/?#]+))?", href)
            if m:
                if not user_id:
                    user_id = m.group(1)
                txt = a.get_text(" ", strip=True)
                if not user_name and txt and txt.lower() not in ("profile", "view profile", "my books"):
                    user_name = txt
                elif not user_name and m.group(2):
                    user_name = m.group(2).replace("-", " ").title()
                if user_id and user_name:
                    break
        if user_id:
            break

    # 2. Fallback JSON/data attributes in Goodreads header script
    if not user_id:
        for pat in (r'"userId"\s*:\s*"?(\d+)"?', r'"currentUser"\s*:\s*\{[^}]*"id"\s*:\s*"?(\d+)"?', r'data-user-id=["\'](\d+)["\']'):
            m = re.search(pat, html)
            if m:
                user_id = m.group(1)
                break

    if not user_name:
        m_name = re.search(r'"currentUser"\s*:\s*\{[^}]*"name"\s*:\s*"([^"]+)"', html)
        if m_name:
            user_name = m_name.group(1).strip()

    if not user_name:
        h1 = soup.find("h1", class_=re.compile(r"userProfileName", re.I))
        if h1:
            user_name = h1.get_text(" ", strip=True)

    return user_id, user_name


def parse_want_to_read_html(html: str) -> list[dict]:
    """Parse Goodreads 'to-read' shelf HTML table rows into structured book dicts."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("#booksBody tr.bookalike, tr[id^='review_']")
    items: list[dict] = []
    seen_ids: set[str] = set()

    for tr in rows:
        row_id = tr.get("id", "")
        review_id = row_id.replace("review_", "") if row_id.startswith("review_") else ""

        title_link = (
            tr.select_one("td.field.title a[href*='/book/show/']")
            or tr.select_one("a.bookTitle[href*='/book/show/']")
            or tr.select_one("a[href*='/book/show/']")
        )
        if not title_link:
            continue
        href = title_link.get("href", "")
        m_id = re.search(r"/book/show/(\d+)", href)
        if not m_id:
            continue
        book_id = m_id.group(1)
        if book_id in seen_ids:
            continue
        seen_ids.add(book_id)

        title = title_link.get("title") or title_link.get_text(" ", strip=True)
        # Clean inline series suffix if inside <span> inside <a>
        title = re.sub(r"\s+", " ", title).strip()

        author_el = tr.select_one("td.field.author a, a.authorName")
        author = author_el.get_text(" ", strip=True) if author_el else ""
        if "," in author:
            parts = [p.strip() for p in author.split(",", 1)]
            if len(parts) == 2 and parts[0] and parts[1]:
                author = f"{parts[1]} {parts[0]}"

        isbn13_raw = (tr.select_one("td.field.isbn13 .value") or tr.select_one("td.field.isbn13"))
        isbn10_raw = (tr.select_one("td.field.isbn .value") or tr.select_one("td.field.isbn"))
        isbn13, _ = normalize_isbn(isbn13_raw.get_text(" ", strip=True) if isbn13_raw else "")
        raw10_txt = isbn10_raw.get_text(" ", strip=True) if isbn10_raw else ""
        isbn13_from_10, isbn10 = normalize_isbn(raw10_txt)
        if not isbn13 and isbn13_from_10:
            isbn13 = isbn13_from_10

        pages_el = tr.select_one("td.field.num_pages .value") or tr.select_one("td.field.num_pages")
        num_pages = _parse_int(pages_el.get_text(" ", strip=True) if pages_el else "")

        fmt_el = tr.select_one("td.field.format .value") or tr.select_one("td.field.format")
        edition_format = fmt_el.get_text(" ", strip=True) if fmt_el else ""
        edition_format = re.sub(r"^format\s*", "", edition_format, flags=re.I)
        edition_format = re.sub(r"\s*\[edit\]\s*$", "", edition_format, flags=re.I).strip()

        year_el = tr.select_one("td.field.date_pub_edition .value") or tr.select_one("td.field.date_pub .value")
        pub_year = ""
        if year_el:
            m_yr = re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b", year_el.get_text(" ", strip=True))
            if m_yr:
                pub_year = m_yr.group(1)

        ratings_el = tr.select_one("td.field.num_ratings .value") or tr.select_one("td.field.num_ratings")
        ratings_count = _parse_int(ratings_el.get_text(" ", strip=True) if ratings_el else "")

        avg_rating: Optional[float] = None
        avg_el = tr.select_one("td.field.avg_rating .value") or tr.select_one("td.field.avg_rating")
        if avg_el:
            avg_txt = re.sub(r"^avg\s+rating\s*", "", avg_el.get_text(" ", strip=True), flags=re.I).strip()
            m_avg = re.search(r"\b([0-5](?:\.\d{1,2})?)\b", avg_txt)
            if m_avg:
                avg_rating = parse_goodreads_avg_rating(m_avg.group(1))

        cover_el = tr.select_one("td.field.cover img")
        cover_url = cover_el.get("src", "") if cover_el else ""

        items.append({
            "goodreads_book_id": book_id,
            "work_id": "",
            "title": title,
            "author": author,
            "isbn13": isbn13,
            "isbn10": isbn10,
            "num_pages": num_pages,
            "pub_year": pub_year,
            "edition_format": edition_format,
            "cover_url": cover_url,
            "ratings_count": ratings_count,
            "avg_rating": avg_rating,
            "review_id": review_id,
            "in_want_to_read": True,
        })
    return items


_RATING_TITLE_MAP = {
    "it was amazing": 5,
    "really liked it": 4,
    "liked it": 3,
    "it was ok": 2,
    "did not like it": 1,
}


def _parse_gr_date_to_iso(raw_text: str) -> str:
    txt = re.sub(r"\s+", " ", (raw_text or "")).strip()
    if not txt or txt.lower() in ("not set", "none", "[edit]"):
        return ""
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})", txt)
    if m_iso:
        return m_iso.group(1)
    cleaned = re.sub(r"\s*\[edit\]\s*$", "", txt, flags=re.I).strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%b %Y", "%Y"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    m_yr = re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b", cleaned)
    return f"{m_yr.group(1)}-01-01" if m_yr else ""


def parse_read_shelf_html(html: str) -> list[dict]:
    """Parse Goodreads 'read' shelf HTML table rows including star ratings, reviews, and dates."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("#booksBody tr.bookalike, tr[id^='review_']")
    items: list[dict] = []
    seen_ids: set[str] = set()

    for tr in rows:
        row_id = tr.get("id", "")
        review_id = row_id.replace("review_", "") if row_id.startswith("review_") else ""

        title_link = (
            tr.select_one("td.field.title a[href*='/book/show/']")
            or tr.select_one("a.bookTitle[href*='/book/show/']")
            or tr.select_one("a[href*='/book/show/']")
        )
        if not title_link:
            continue
        href = title_link.get("href", "")
        m_id = re.search(r"/book/show/(\d+)", href)
        if not m_id:
            continue
        book_id = m_id.group(1)
        if book_id in seen_ids:
            continue
        seen_ids.add(book_id)

        title = title_link.get("title") or title_link.get_text(" ", strip=True)
        title = re.sub(r"\s+", " ", title).strip()

        author_el = tr.select_one("td.field.author a, a.authorName")
        author = author_el.get_text(" ", strip=True) if author_el else ""
        if "," in author:
            parts = [p.strip() for p in author.split(",", 1)]
            if len(parts) == 2 and parts[0] and parts[1]:
                author = f"{parts[1]} {parts[0]}"

        isbn13_raw = tr.select_one("td.field.isbn13 .value") or tr.select_one("td.field.isbn13")
        isbn10_raw = tr.select_one("td.field.isbn .value") or tr.select_one("td.field.isbn")
        isbn13, _ = normalize_isbn(isbn13_raw.get_text(" ", strip=True) if isbn13_raw else "")
        raw10_txt = isbn10_raw.get_text(" ", strip=True) if isbn10_raw else ""
        isbn13_from_10, isbn10 = normalize_isbn(raw10_txt)
        if not isbn13 and isbn13_from_10:
            isbn13 = isbn13_from_10

        pages_el = tr.select_one("td.field.num_pages .value") or tr.select_one("td.field.num_pages")
        num_pages = _parse_int(pages_el.get_text(" ", strip=True) if pages_el else "")

        year_el = tr.select_one("td.field.date_pub_edition .value") or tr.select_one("td.field.date_pub .value")
        pub_year = ""
        if year_el:
            m_yr = re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b", year_el.get_text(" ", strip=True))
            if m_yr:
                pub_year = m_yr.group(1)

        cover_el = tr.select_one("td.field.cover img")
        cover_url = cover_el.get("src", "") if cover_el else ""

        rating = 0
        rating_td = tr.select_one("td.field.rating")
        if rating_td:
            p10_stars = rating_td.select(".staticStar.p10")
            if p10_stars:
                rating = min(5, len(p10_stars))
            else:
                stars_el = rating_td.select_one(".staticStars[title], span[title]")
                title_attr = (stars_el.get("title") or "").strip().lower() if stars_el else ""
                if title_attr in _RATING_TITLE_MAP:
                    rating = _RATING_TITLE_MAP[title_attr]
                else:
                    r_txt = rating_td.get_text(" ", strip=True)
                    m_r = re.search(r"\b([1-5])\s*(?:/\s*5|stars?|of\s+5)?\b", r_txt, re.I)
                    if m_r:
                        rating = int(m_r.group(1))

        review_text = ""
        rev_el = tr.select_one("td.field.review .value") or tr.select_one("td.field.review")
        if rev_el:
            raw_rev = re.sub(r"\s+", " ", rev_el.get_text(" ", strip=True)).strip()
            raw_rev = re.sub(r"^(?:review\s*)", "", raw_rev, flags=re.I)
            raw_rev = re.sub(r"\s*\[edit\]\s*$", "", raw_rev, flags=re.I).strip()
            if raw_rev.lower() not in ("", "none", "add a review", "write a review"):
                review_text = raw_rev[:2000]

        date_read_el = tr.select_one("td.field.date_read .value") or tr.select_one("td.field.date_read")
        date_upd_el = tr.select_one("td.field.date_updated .value") or tr.select_one("td.field.date_updated")
        date_read = _parse_gr_date_to_iso(date_read_el.get_text(" ", strip=True) if date_read_el else "")
        date_updated = _parse_gr_date_to_iso(date_upd_el.get_text(" ", strip=True) if date_upd_el else "")

        avg_rating: Optional[float] = None
        avg_el = tr.select_one("td.field.avg_rating .value") or tr.select_one("td.field.avg_rating")
        if avg_el:
            avg_txt = re.sub(r"^avg\s+rating\s*", "", avg_el.get_text(" ", strip=True), flags=re.I).strip()
            m_avg = re.search(r"\b([0-5](?:\.\d{1,2})?)\b", avg_txt)
            if m_avg:
                avg_rating = parse_goodreads_avg_rating(m_avg.group(1))

        items.append({
            "goodreads_book_id": book_id,
            "title": title,
            "author": author,
            "isbn13": isbn13,
            "isbn10": isbn10,
            "num_pages": num_pages,
            "pub_year": pub_year,
            "cover_url": cover_url,
            "review_id": review_id,
            "rating": rating,
            "avg_rating": avg_rating,
            "review_text": review_text,
            "date_read": date_read,
            "date_updated": date_updated or date_read,
        })
    return items


def _extract_gr_next_data_context(soup: BeautifulSoup, current_book_id: str = "") -> dict[str, Any]:
    """Extract description, genres, and similar books from Goodreads __NEXT_DATA__ JSON when present."""
    out: dict[str, Any] = {"description": "", "tags": [], "similar_books": []}
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        return out
    try:
        data = json.loads(script.string)
    except Exception:
        return out

    seen_tags: set[str] = set()
    seen_sim: set[str] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            desc = obj.get("description")
            if isinstance(desc, str) and len(desc.strip()) > len(out["description"]):
                t_name = str(obj.get("__typename") or "")
                if t_name in ("Book", "Work", "") and ("title" in obj or "bookGenres" in obj or "details" in obj):
                    out["description"] = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc)).strip()[:1200]
            bg = obj.get("bookGenres")
            if isinstance(bg, list):
                for entry in bg:
                    if not isinstance(entry, dict):
                        continue
                    g_obj = entry.get("genre") or {}
                    g_name = str(g_obj.get("name") or "").strip() if isinstance(g_obj, dict) else ""
                    if g_name and g_name.lower() not in seen_tags and len(out["tags"]) < 10:
                        seen_tags.add(g_name.lower())
                        out["tags"].append(g_name)
            for rel_key in ("similarBooks", "relatedWorks", "edges"):
                rel = obj.get(rel_key)
                if rel_key == "edges" and not obj.get("__isConnection"):
                    continue
                if isinstance(rel, list):
                    for item in rel:
                        node = item.get("node") if isinstance(item, dict) and isinstance(item.get("node"), dict) else item
                        if not isinstance(node, dict):
                            continue
                        if str(node.get("__typename") or "") not in ("Book", "Work", ""):
                            continue
                        bid = str(node.get("legacyId") or node.get("id") or "")
                        m_id = re.search(r"(\d+)", bid)
                        sid = m_id.group(1) if m_id else ""
                        stitle = str(node.get("title") or "").strip()
                        if not sid or not stitle or sid == current_book_id or sid in seen_sim:
                            continue
                        sauthor = ""
                        pc = node.get("primaryContributorEdge") or {}
                        if isinstance(pc, dict) and isinstance(pc.get("node"), dict):
                            sauthor = str(pc["node"].get("name") or "").strip()
                        seen_sim.add(sid)
                        out["similar_books"].append({"goodreads_id": sid, "title": stitle[:160], "author": sauthor})
                        if len(out["similar_books"]) >= 12:
                            break
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                if isinstance(v, (dict, list)):
                    _walk(v)

    _walk(data)
    return out


def parse_book_page_discovery_context(html: str, *, current_book_id: str = "") -> dict:
    """Extract blurb, top-10 tags/genres, similar books, and contrast reviews from a Goodreads book page."""
    if not html:
        return {}
    soup = BeautifulSoup(html, "html.parser")
    next_ctx = _extract_gr_next_data_context(soup, current_book_id=str(current_book_id or "").strip())

    description = next_ctx["description"]
    if not description:
        desc_el = soup.select_one("[data-testid='description'] .Formatted, [data-testid='description'], #description span:last-child, #description")
        if desc_el:
            description = re.sub(r"\s+", " ", desc_el.get_text(" ", strip=True)).strip()[:1200]

    tags: list[str] = list(next_ctx["tags"])
    seen_tags: set[str] = {t.lower() for t in tags}
    if len(tags) < 10:
        for a in soup.select("[data-testid='genresList'] a, .bookPageGenreLink, a[href*='/genres/']"):
            t = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            tl = t.lower()
            if not t or tl in seen_tags or tl in ("genres", "more", "...more", "show all"):
                continue
            seen_tags.add(tl)
            tags.append(t)
            if len(tags) >= 10:
                break

    similar_books: list[dict[str, str]] = list(next_ctx["similar_books"])
    seen_sim: set[str] = {b["goodreads_id"] for b in similar_books}
    curr_id = str(current_book_id or "").strip()
    # NEVER fall back to entire `soup` document (would scrape nav/self links as CF candidates)
    sim_scope = soup.select_one("[data-testid='relatedWorks'], .bookCarousel, #relatedWorks")
    if sim_scope is not None and len(similar_books) < 12:
        for card in sim_scope.select("a[href*='/book/show/']"):
            href = str(card.get("href") or "")
            m_id = re.search(r"/book/show/(\d+)", href)
            if not m_id:
                continue
            sid = m_id.group(1)
            if sid in seen_sim or (curr_id and sid == curr_id):
                continue
            stitle = re.sub(r"\s+", " ", (card.get("title") or card.get_text(" ", strip=True))).strip()
            if not stitle or len(stitle) > 160:
                continue
            parent = card.parent
            sauthor = ""
            if parent:
                a_el = parent.select_one("span[data-testid='author'], .BookCard__authorName, .authorName")
                if a_el:
                    sauthor = re.sub(r"\s+", " ", a_el.get_text(" ", strip=True)).strip()
            seen_sim.add(sid)
            similar_books.append({"goodreads_id": sid, "title": stitle, "author": sauthor})
            if len(similar_books) >= 12:
                break

    positive_reviews: list[str] = []
    critical_reviews: list[str] = []
    for rev in soup.select("article.ReviewCard, .friendReviews .review, [data-testid='reviewCard']"):
        stars = 0
        rating_el = rev.select_one("[aria-label*='Rating '], .staticStars[title], span[title]")
        if rating_el:
            label = (rating_el.get("aria-label") or rating_el.get("title") or "").strip().lower()
            m_st = re.search(r"([1-5])\s+out\s+of\s+5", label)
            if m_st:
                stars = int(m_st.group(1))
            elif label in _RATING_TITLE_MAP:
                stars = _RATING_TITLE_MAP[label]
        if stars == 0:
            p10 = rev.select(".staticStar.p10")
            if p10:
                stars = min(5, len(p10))

        body_el = rev.select_one(".ReviewText__content .Formatted, .ReviewText .Formatted, .reviewText span:last-child, .reviewText")
        if not body_el:
            continue
        body = re.sub(r"\s+", " ", body_el.get_text(" ", strip=True)).strip()
        if len(body) < 25:
            continue
        snippet = body[:350]
        if stars == 5 and len(positive_reviews) < 2:
            positive_reviews.append(snippet)
        elif stars in (2, 3) and len(critical_reviews) < 2:
            critical_reviews.append(snippet)
        if len(positive_reviews) >= 2 and len(critical_reviews) >= 2:
            break

    avg_rating, ratings_count = _extract_book_page_rating(soup, current_book_id=curr_id)

    return {
        "description": description,
        "tags": tags,
        "similar_books": similar_books,
        "positive_reviews": positive_reviews,
        "critical_reviews": critical_reviews,
        "avg_rating": avg_rating,
        "ratings_count": ratings_count,
    }


def parse_book_page_html(html: str, fallback_book_id: str = "") -> dict:
    """Parse a Goodreads /book/show/<id> HTML page for edition metadata & current user shelf state."""
    if not html:
        return {}
    soup = BeautifulSoup(html, "html.parser")

    info: dict[str, Any] = {
        "goodreads_book_id": fallback_book_id,
        "work_id": "",
        "title": "",
        "author": "",
        "isbn13": "",
        "num_pages": 0,
        "pub_year": "",
        "edition_format": "",
        "cover_url": "",
        "ratings_count": 0,
        "avg_rating": None,
        "review_id": "",
        "shelf": "",
        "started_at": "",
        "finished_at": "",
        "rating": 0,
        "read_count": 0,
    }

    # Canonical book ID from canonical link or og:url
    canon = soup.find("link", rel="canonical")
    if canon and canon.get("href"):
        m = re.search(r"/book/show/(\d+)", canon["href"])
        if m:
            info["goodreads_book_id"] = m.group(1)

    # 1. Parse schema.org JSON-LD (present on both modern & classic Goodreads pages)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            ld = json.loads(script.string or "")
        except Exception:
            continue
        if isinstance(ld, dict) and ld.get("@type") == "Book":
            info["title"] = info["title"] or str(ld.get("name") or "").strip()
            info["edition_format"] = info["edition_format"] or str(ld.get("bookFormat") or "").strip()
            info["num_pages"] = info["num_pages"] or int(ld.get("numberOfPages") or 0)
            info["cover_url"] = info["cover_url"] or str(ld.get("image") or "").strip()
            isbn13, _ = normalize_isbn(str(ld.get("isbn") or ""))
            if isbn13:
                info["isbn13"] = isbn13
            authors = ld.get("author")
            if isinstance(authors, list) and authors:
                info["author"] = str(authors[0].get("name") or "").strip()
            elif isinstance(authors, dict):
                info["author"] = str(authors.get("name") or "").strip()
            agg = ld.get("aggregateRating") or {}
            if isinstance(agg, dict):
                if info["avg_rating"] is None:
                    info["avg_rating"] = parse_goodreads_avg_rating(agg.get("ratingValue"))
                if not info["ratings_count"] and agg.get("ratingCount") not in (None, ""):
                    try:
                        info["ratings_count"] = max(0, int(agg.get("ratingCount") or 0))
                    except (TypeError, ValueError):
                        info["ratings_count"] = _parse_ratings_count(str(agg.get("ratingCount") or ""))

    ext_avg, ext_cnt = _extract_book_page_rating(soup, current_book_id=info["goodreads_book_id"])
    if info["avg_rating"] is None and ext_avg is not None:
        info["avg_rating"] = ext_avg
    if not info["ratings_count"] and ext_cnt > 0:
        info["ratings_count"] = ext_cnt

    # 2. Classic / Modern DOM fallbacks
    if not info["title"]:
        t_el = soup.select_one("h1[data-testid='bookTitle'], h1#bookTitle")
        if t_el:
            info["title"] = t_el.get_text(" ", strip=True)
    if not info["author"]:
        a_el = soup.select_one("span[data-testid='name'], a.authorName")
        if a_el:
            info["author"] = a_el.get_text(" ", strip=True)
    if not info["num_pages"]:
        p_el = soup.select_one("p[data-testid='pagesFormat'], span[itemprop='numberOfPages']")
        if p_el:
            p_txt = p_el.get_text(" ", strip=True)
            m_pg = re.search(r"(\d+)\s*pages", p_txt, re.I)
            if m_pg:
                info["num_pages"] = int(m_pg.group(1))
            if not info["edition_format"] and "," in p_txt:
                info["edition_format"] = p_txt.split(",", 1)[1].strip()
    if not info["pub_year"]:
        pub_el = soup.select_one("p[data-testid='publicationInfo'], #details")
        if pub_el:
            m_yr = re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b", pub_el.get_text(" ", strip=True))
            if m_yr:
                info["pub_year"] = m_yr.group(1)

    if not info["cover_url"]:
        cov_el = soup.select_one("img.ResponsiveImage, img#coverImage")
        if cov_el and cov_el.get("src"):
            info["cover_url"] = str(cov_el["src"]).strip()
        else:
            og_img = soup.find("meta", property="og:image")
            if og_img and og_img.get("content"):
                info["cover_url"] = str(og_img["content"]).strip()

    if not info["work_id"]:
        m_w = re.search(r'"work_id"\s*:\s*(\d+)|/work/editions/(\d+)', html)
        if m_w:
            info["work_id"] = m_w.group(1) or m_w.group(2)

    # 3. Extract existing user review / shelf state ONLY from viewer-scoped markup or __NEXT_DATA__
    m_rev = re.search(r'/review/update/(\d+)|"userReviewId"\s*:\s*"?(\d+)"?', html)
    if m_rev:
        cand_rid = m_rev.group(1) or m_rev.group(2)
        if cand_rid and cand_rid != info["goodreads_book_id"]:
            info["review_id"] = cand_rid

    shelf_btn = soup.select_one("[data-testid='shelfStatus'], .wtrStatusToRead, .wtrExclusiveShelfName")
    if shelf_btn:
        txt = shelf_btn.get_text(" ", strip=True).lower()
        if "currently reading" in txt:
            info["shelf"] = "currently-reading"
        elif "want to read" in txt:
            info["shelf"] = "to-read"
        elif "read" in txt:
            info["shelf"] = "read"

    next_data_script = soup.find("script", id="__NEXT_DATA__")
    if next_data_script and next_data_script.string:
        try:
            next_data = json.loads(next_data_script.string)

            def _scan_viewer_state(obj: Any) -> None:
                if isinstance(obj, dict):
                    for vk in ("viewerReview", "userReview", "shelfStatus", "readingStatus"):
                        sub = obj.get(vk)
                        if isinstance(sub, dict):
                            rid_val = sub.get("id") or sub.get("reviewId") or sub.get("legacyId")
                            if rid_val and not info["review_id"]:
                                s_rid = re.sub(r"\D", "", str(rid_val))
                                if s_rid and s_rid != info["goodreads_book_id"]:
                                    info["review_id"] = s_rid
                            sh_val = sub.get("shelfName") or sub.get("name") or sub.get("shelf")
                            if isinstance(sh_val, dict):
                                sh_val = sh_val.get("name")
                            if sh_val in ("read", "currently-reading", "to-read") and not info["shelf"]:
                                info["shelf"] = sh_val
                            fin_val = sub.get("finishedAt") or sub.get("readAt")
                            if isinstance(fin_val, str) and not info["finished_at"]:
                                m_d = re.match(r"^(\d{4}-\d{2}-\d{2})", fin_val.strip())
                                if m_d:
                                    info["finished_at"] = m_d.group(1)
                    for v in obj.values():
                        if isinstance(v, (dict, list)):
                            _scan_viewer_state(v)
                elif isinstance(obj, list):
                    for v in obj:
                        if isinstance(v, (dict, list)):
                            _scan_viewer_state(v)

            _scan_viewer_state(next_data)
        except Exception:
            pass

    return info


def extract_review_and_session_from_shelf_html(html: str, book_id: str) -> tuple[str, str]:
    """Extract (review_id, reading_session_id) for book_id from a /review/list HTML table."""
    if not html or not book_id:
        return "", ""
    soup = BeautifulSoup(html, "html.parser")
    pat = re.compile(rf"/book/show/{re.escape(str(book_id))}(?:\D|$)")
    for tr in soup.select("table#books tbody tr"):
        tr_id = str(tr.get("id") or "").strip()
        m_rid = re.match(r"^review_(\d+)$", tr_id)
        if not m_rid:
            continue
        if any(pat.search(str(a.get("href") or "")) for a in tr.select("a[href]")):
            review_id = m_rid.group(1)
            m_sess = re.search(
                r'reading_session_id\s*:\s*(?:&quot;|")([^"&]+)(?:&quot;|")',
                str(tr),
            )
            session_id = m_sess.group(1).strip() if m_sess else ""
            return review_id, session_id
    return "", ""


def extract_review_id_for_book_from_shelf_html(html: str, book_id: str) -> str:
    """Extract the user's real Goodreads review_id for a given book_id from a /review/list HTML table."""
    review_id, _ = extract_review_and_session_from_shelf_html(html, book_id)
    return review_id


def parse_search_results_html(html: str) -> list[dict]:
    """Parse Goodreads /search?q=... results (classic tableList and modern React cards) into candidate dicts."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[dict] = []
    seen_ids: set[str] = set()

    # 1. Classic Goodreads table.tableList rows
    for tr in soup.select("table.tableList tr"):
        title_el = tr.select_one("a.bookTitle")
        if not title_el:
            continue
        href = title_el.get("href", "")
        m_id = re.search(r"/book/show/(\d+)", href)
        if not m_id:
            continue
        book_id = m_id.group(1)
        if book_id in seen_ids:
            continue
        seen_ids.add(book_id)

        title = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)).strip()
        author_el = tr.select_one("a.authorName")
        author = author_el.get_text(" ", strip=True) if author_el else ""

        cover_el = tr.select_one("img.bookCover")
        cover_url = cover_el.get("src", "") if cover_el else ""

        row_text = tr.get_text(" ", strip=True)
        ratings_count = _parse_ratings_count(row_text) if "rating" in row_text.lower() else 0

        avg_rating: Optional[float] = None
        minirating_el = tr.select_one("span.minirating")
        rating_src_text = minirating_el.get_text(" ", strip=True) if minirating_el else row_text
        m_avg = re.search(r"([0-5](?:\.\d{1,2})?)\s+avg\s+rating", rating_src_text, re.I)
        if m_avg:
            avg_rating = parse_goodreads_avg_rating(m_avg.group(1))

        pub_year = ""
        m_yr = re.search(r"published\s+(1[0-9]{3}|20[0-9]{2})", row_text, re.I)
        if m_yr:
            pub_year = m_yr.group(1)

        work_id = ""
        ed_link = tr.select_one("a[href*='/work/editions/']")
        if ed_link:
            m_w = re.search(r"/work/editions/(\d+)", ed_link.get("href", ""))
            if m_w:
                work_id = m_w.group(1)

        num_pages = 0
        m_pg = re.search(r"(\d+)\s+pages", row_text, re.I)
        if m_pg:
            num_pages = int(m_pg.group(1))

        edition_format = ""
        for fmt in ("Kindle Edition", "Paperback", "Hardcover", "Audiobook", "Audible Audio", "ebook"):
            if fmt.lower() in row_text.lower():
                edition_format = fmt
                break

        candidates.append({
            "goodreads_book_id": book_id,
            "work_id": work_id,
            "title": title,
            "author": author,
            "isbn13": "",
            "num_pages": num_pages,
            "pub_year": pub_year,
            "edition_format": edition_format,
            "cover_url": cover_url,
            "ratings_count": ratings_count,
            "avg_rating": avg_rating,
            "in_want_to_read": False,
        })

    # 2. Modern Goodreads React search cards ([data-testid="book-item-content"])
    if not candidates:
        for card in soup.select('[data-testid="book-item-content"]'):
            title_el = card.select_one('[data-testid="book-item-title"] a[href*="/book/show/"]')
            if not title_el:
                continue
            m_id = re.search(r"/book/show/(\d+)", title_el.get("href", ""))
            if not m_id:
                continue
            book_id = m_id.group(1)
            if book_id in seen_ids:
                continue
            seen_ids.add(book_id)

            title = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)).strip()
            author_el = card.select_one('[data-testid="book-item-contributors"] [data-testid="name"], .ContributorLink__name')
            author = author_el.get_text(" ", strip=True) if author_el else ""

            stats_el = card.select_one('[data-testid="book-item-stats"]')
            stats_text = stats_el.get_text(" ", strip=True) if stats_el else ""
            ratings_count = _parse_ratings_count(stats_text) if "rating" in stats_text.lower() else 0

            avg_rating = None
            m_avg_mod = re.search(r"([0-5](?:\.\d{1,2})?)\s+avg\s+rating", stats_text, re.I)
            if not m_avg_mod:
                m_avg_mod = re.search(
                    r"(?:^|\s)([0-5]\.\d{1,2})(?!\s*(?:million|thousand|m|k)\b)(?:\s*(?:·|•|—|-|\|)|\s|$)",
                    stats_text,
                    re.I,
                )
            if m_avg_mod:
                avg_rating = parse_goodreads_avg_rating(m_avg_mod.group(1))

            outer = card.parent.parent if card.parent and card.parent.parent else card.parent
            img_el = outer.select_one("img") if outer else None
            cover_url = str(img_el.get("src") or "").strip() if img_el else ""
            if "no-cover" in cover_url:
                cover_url = ""

            candidates.append({
                "goodreads_book_id": book_id,
                "work_id": "",
                "title": title,
                "author": author,
                "isbn13": "",
                "num_pages": 0,
                "pub_year": "",
                "edition_format": "",
                "cover_url": cover_url,
                "ratings_count": ratings_count,
                "avg_rating": avg_rating,
                "in_want_to_read": False,
            })

    return candidates


def parse_review_state_html(html: str) -> dict:
    """Parse /review/edit/<book_id> or /review/show_by_user_and_book for review_id, shelf, dates, rating."""
    if not html:
        return {}
    soup = BeautifulSoup(html, "html.parser")
    state: dict[str, Any] = {
        "review_id": "",
        "shelf": "",
        "started_at": "",
        "finished_at": "",
        "rating": 0,
        "read_count": 0,
    }

    form = soup.find("form", action=re.compile(r"/review/(?:update|edit)/(\d+)"))
    if form:
        m = re.search(r"/review/(?:update|edit)/(\d+)", form.get("action", ""))
        if m:
            state["review_id"] = m.group(1)
    if not state["review_id"]:
        m_id = re.search(r'/review/(?:update|edit|show)/(\d+)', html)
        if m_id:
            state["review_id"] = m_id.group(1)

    for shelf_name in ("read", "currently-reading", "to-read"):
        inp = soup.find("input", attrs={"value": shelf_name, "checked": True})
        if inp:
            state["shelf"] = shelf_name
            break

    # Detect existing started_at / finished_at from date inputs or read_status rows
    fin_matches = re.findall(r"finished[_a-z]*[\"']?\s*(?:value=|:)\s*[\"']?(\d{4}-\d{2}-\d{2})", html, re.I)
    if fin_matches:
        state["finished_at"] = fin_matches[0]
    start_matches = re.findall(r"started[_a-z]*[\"']?\s*(?:value=|:)\s*[\"']?(\d{4}-\d{2}-\d{2})", html, re.I)
    if start_matches:
        state["started_at"] = start_matches[0]

    # Detect read_status blocks or shelf=read as completed read count
    rs_blocks = soup.select(".read_status_fields, [data-read-status-id]")
    if rs_blocks:
        state["read_count"] = len(rs_blocks)
    elif state["shelf"] == "read" or state["finished_at"]:
        state["read_count"] = 1

    return state


def score_edition_candidate(
    cand: dict,
    *,
    target_title: str,
    target_author: str,
    target_isbn13: str = "",
    wtr_ids: Optional[set[str]] = None,
) -> float:
    """Compute a 0.0-1.0 confidence score for a Goodreads edition candidate."""
    if target_isbn13 and cand.get("isbn13") == target_isbn13 and not _is_unwanted_format(
        cand.get("edition_format", ""), cand.get("title", "")
    ):
        return 0.99

    cand_title = cand.get("title", "")
    if target_author and f" by {target_author}".lower() in cand_title.lower():
        cand_title = re.sub(rf"\s+by\s+{re.escape(target_author)}$", "", cand_title, flags=re.I).strip()
    t_sim = _text_similarity(target_title, cand_title)
    a_sim = _author_similarity(target_author, cand.get("author", "")) if target_author else 0.7

    score = (0.48 * t_sim) + (0.27 * a_sim)

    ratings = int(cand.get("ratings_count") or 0)
    if ratings > 0:
        score += min(0.16, math.log10(ratings + 1) * 0.032)

    pages = int(cand.get("num_pages") or 0)
    if pages > 0:
        score += 0.09
    else:
        score -= 0.12

    fmt = cand.get("edition_format", "")
    if _is_unwanted_format(fmt, cand.get("title", "")):
        score -= 0.55
    elif _is_preferred_format(fmt):
        score += 0.05

    if wtr_ids and str(cand.get("goodreads_book_id")) in wtr_ids:
        score += 0.18

    return round(max(0.0, min(1.0, score)), 4)


# ---------------------------------------------------------------------
# HTTP Client & Orchestrator
# ---------------------------------------------------------------------


class GoodreadsSyncService:
    """Stateful Goodreads synchronization and entity-resolution service backed by SQLite."""

    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        base_url: str = GOODREADS_BASE_URL,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        date_provider: Optional[Callable[[], str]] = None,
    ):
        self._explicit_db = db
        self._default_db: Optional[Database] = None
        self._queue_lock = asyncio.Lock()
        self.base_url = base_url.rstrip("/")
        self.transport = transport
        self._date_provider = date_provider or (lambda: datetime.now().strftime("%Y-%m-%d"))
        self.last_shelf_warning: str = ""

    @property
    def db(self) -> Database:
        if self._explicit_db is not None:
            return self._explicit_db
        from ordpresse import config as _cfg
        if (
            self._default_db is None
            or self._default_db.cache_path != _cfg.CACHE_DB_PATH
            or self._default_db.datasets_path != _cfg.DATASETS_DB_PATH
        ):
            if self._default_db is not None:
                self._default_db.close()
            self._default_db = Database()
        return self._default_db

    def today_str(self) -> str:
        return self._date_provider()

    def _build_client(self, cookie_header: str) -> httpx.AsyncClient:
        headers = {
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,da;q=0.8",
            "Referer": f"{self.base_url}/",
        }

        jar = httpx.Cookies()
        host = urlparse(self.base_url).hostname or "www.goodreads.com"
        cookie_domain = ".goodreads.com" if host.endswith("goodreads.com") else host
        for name, value in parse_cookie_header_to_dict(cookie_header).items():
            jar.set(name, value, domain=cookie_domain, path="/")

        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "headers": headers,
            "cookies": jar,
            "follow_redirects": True,
            "timeout": httpx.Timeout(20.0, connect=10.0),
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(**kwargs)

    def _persist_client_cookies(self, client: httpx.AsyncClient, original_cookie: str) -> str:
        """Persist any Set-Cookie rotations from Goodreads back into SQLite."""
        updated = merge_cookies_into_header(original_cookie, client.cookies)
        if updated and updated != (original_cookie or "").strip():
            self.db.save_goodreads_config(cookie_header=updated)
        return updated or (original_cookie or "").strip()

    async def _notify_auth_expired(self, webhook_url: str, message: str) -> None:
        if not webhook_url:
            return
        try:
            safe_url = validate_outbound_url(webhook_url, resolve_dns=(self.transport is None))
            kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0), "follow_redirects": False}
            if self.transport is not None:
                kwargs["transport"] = self.transport
            async with httpx.AsyncClient(**kwargs) as client:
                await client.post(
                    safe_url,
                    json={
                        "event": "goodreads_session_expired",
                        "source": "ordpresse",
                        "message": message,
                        "timestamp": datetime.now().isoformat(),
                    },
                )
        except Exception as exc:
            logger.warning(f"Goodreads webhook notification failed: {exc}")

    async def _mark_session_expired(self, reason: str) -> None:
        cfg = self.db.get_goodreads_config()
        was_valid = bool(cfg.get("session_valid"))
        self.db.save_goodreads_config(session_valid=False, last_error=reason)
        if was_valid and cfg.get("notify_webhook_url"):
            await self._notify_auth_expired(cfg["notify_webhook_url"], reason)

    async def _gr_get(self, client: httpx.AsyncClient, path: str) -> httpx.Response:
        resp = await client.get(path)
        if resp.status_code in (401, 403):
            raise GoodreadsAuthError(f"Goodreads afviste sessionen (HTTP {resp.status_code}).")
        if is_login_response(resp.text, str(resp.url)):
            raise GoodreadsAuthError("Goodreads-sessionen er udløbet (omdirigeret til login-side).")
        if is_bot_challenge_response(resp.status_code, resp.text):
            raise GoodreadsSyncError(
                f"Goodreads blokerede opslaget med anti-bot-tjek (HTTP {resp.status_code})."
            )
        if resp.status_code >= 400:
            raise GoodreadsSyncError(f"Goodreads GET {path} fejlede med HTTP {resp.status_code}.")
        return resp

    async def _gr_post(
        self,
        client: httpx.AsyncClient,
        path: str,
        data: dict[str, Any],
        csrf_token: str = "",
    ) -> httpx.Response:
        headers: dict[str, str] = {
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self.base_url,
        }
        if csrf_token:
            headers["X-CSRF-Token"] = csrf_token
            data = {**data, "authenticity_token": csrf_token}
        resp = await client.post(path, data=data, headers=headers)
        if resp.status_code in (401, 403):
            raise GoodreadsAuthError(f"Goodreads afviste POST (HTTP {resp.status_code}).")
        if resp.status_code == 422 and "authenticity" in resp.text.lower():
            raise GoodreadsAuthError("Goodreads CSRF/session-token er ugyldig.")
        if is_login_response(resp.text, str(resp.url)):
            raise GoodreadsAuthError("Goodreads-sessionen udløb under opdatering (200 OK login-side).")
        if is_bot_challenge_response(resp.status_code, resp.text):
            raise GoodreadsSyncError(
                f"Goodreads blokerede POST {path} med anti-bot-tjek (HTTP {resp.status_code})."
            )
        if resp.status_code >= 400:
            raise GoodreadsSyncError(f"Goodreads POST {path} fejlede med HTTP {resp.status_code}.")
        return resp

    async def _fetch_authenticated_identity(self, client: httpx.AsyncClient) -> tuple[str, str, str]:
        """Probe authenticated Goodreads routes (/user/edit, /, /review/list) to extract user_id, user_name, csrf."""
        last_exc: Optional[Exception] = None
        for probe_path in ("/user/edit", "/", "/review/list"):
            try:
                resp = await self._gr_get(client, probe_path)
            except GoodreadsAuthError as exc:
                last_exc = exc
                continue
            except Exception as exc:
                last_exc = exc
                continue
            uid, uname = extract_user_identity(resp.text, final_url=str(resp.url))
            csrf = extract_csrf_token(resp.text)
            if uid:
                return uid, uname, csrf
        if last_exc is not None:
            raise last_exc
        return "", "", ""

    async def verify_session(self, cookie_header: Optional[str] = None) -> dict:
        """Validate Goodreads cookie, extract user_id/user_name/CSRF, and update config."""
        cfg = self.db.get_goodreads_config()
        cookie = (cookie_header if cookie_header is not None else cfg.get("cookie_header", "")).strip()
        if not cookie:
            self.db.save_goodreads_config(session_valid=False, last_error="Ingen Goodreads-cookie gemt.")
            return {"valid": False, "error": "Ingen Goodreads-cookie gemt."}

        async with self._build_client(cookie) as client:
            try:
                user_id, user_name, csrf = await self._fetch_authenticated_identity(client)
            except GoodreadsAuthError as exc:
                await self._mark_session_expired(str(exc))
                return {"valid": False, "error": str(exc)}
            except Exception as exc:
                self.db.save_goodreads_config(session_valid=False, last_error=str(exc))
                return {"valid": False, "error": f"Forbindelsesfejl: {exc}"}
            cookie = self._persist_client_cookies(client, cookie)

        if not user_id:
            err = "Kunne ikke finde dit Goodreads user_id i svaret (ugyldig eller udløbet cookie)."
            await self._mark_session_expired(err)
            return {"valid": False, "error": err}

        now_iso = datetime.now(timezone.utc).isoformat()
        updated = self.db.save_goodreads_config(
            cookie_header=cookie,
            user_id=user_id,
            user_name=user_name or f"Bruger {user_id}",
            session_valid=True,
            last_verified_at=now_iso,
            last_error="",
        )
        return {
            "valid": True,
            "user_id": updated["user_id"],
            "user_name": updated["user_name"],
            "has_csrf": bool(csrf),
            "last_verified_at": now_iso,
        }

    async def _confirm_session_expired(self, cookie: str) -> bool:
        """Confirm whether the stored cookie is genuinely expired on /user/edit or /."""
        if not (cookie or "").strip():
            return True
        try:
            async with self._build_client(cookie) as client:
                uid, _, _ = await self._fetch_authenticated_identity(client)
                if uid:
                    self._persist_client_cookies(client, cookie)
                    return False
                return True
        except GoodreadsAuthError:
            return True
        except Exception:
            return False

    async def refresh_want_to_read(self, force: bool = False) -> list[dict]:
        """Fetch and cache the user's Goodreads Want-to-Read ('to-read') shelf."""
        cfg = self.db.get_goodreads_config()
        cached = self.db.list_goodreads_want_to_read()
        if not force and cached:
            newest = max(int(x.get("fetched_at") or 0) for x in cached)
            if (int(datetime.now().timestamp()) - newest) < 3600:
                return cached

        cookie = cfg.get("cookie_header", "").strip()
        user_id = cfg.get("user_id", "").strip()
        if not cookie:
            return cached

        async with self._build_client(cookie) as client:
            if not user_id:
                user_id, user_name, _ = await self._fetch_authenticated_identity(client)
                if user_id:
                    self.db.save_goodreads_config(
                        user_id=user_id,
                        user_name=user_name,
                        session_valid=True,
                        last_error="",
                    )
            if not user_id:
                return cached

            all_items: list[dict] = []
            for page in range(1, 4):  # up to 300 books
                resp = await self._gr_get(
                    client,
                    f"/review/list/{user_id}?shelf=to-read&per_page=100&page={page}",
                )
                page_items = parse_want_to_read_html(resp.text)
                if not page_items:
                    break
                all_items.extend(page_items)
                if len(page_items) < 100:
                    break

            self.db.replace_goodreads_want_to_read(all_items)
            self._persist_client_cookies(client, cookie)
            return self.db.list_goodreads_want_to_read()

    async def fetch_read_shelf(self, max_pages: int = 3) -> list[dict]:
        """Fetch user's Goodreads 'read' shelf including ratings and review text."""
        self.last_shelf_warning = ""
        cfg = self.db.get_goodreads_config()
        cookie = cfg.get("cookie_header", "").strip()
        user_id = cfg.get("user_id", "").strip()
        if not cookie:
            return []
        try:
            async with self._build_client(cookie) as client:
                if not user_id:
                    user_id, user_name, _ = await self._fetch_authenticated_identity(client)
                    if user_id:
                        self.db.save_goodreads_config(
                            user_id=user_id,
                            user_name=user_name,
                            session_valid=True,
                            last_error="",
                        )
                if not user_id:
                    return []
                all_items: list[dict] = []
                for page in range(1, max(1, max_pages) + 1):
                    resp = await self._gr_get(
                        client,
                        f"/review/list/{user_id}?shelf=read&per_page=100&page={page}&sort=date_read&order=d",
                    )
                    page_items = parse_read_shelf_html(resp.text)
                    if not page_items:
                        break
                    all_items.extend(page_items)
                    if len(page_items) < 100:
                        break
                self._persist_client_cookies(client, cookie)
                return all_items
        except GoodreadsAuthError as exc:
            self.last_shelf_warning = str(exc)
            await self._mark_session_expired(str(exc))
            return []
        except GoodreadsSyncError as exc:
            self.last_shelf_warning = str(exc)
            logger.warning(f"Kunne ikke hente Goodreads 'read'-hylde: {exc}")
            return []
        except Exception as exc:
            self.last_shelf_warning = str(exc)
            logger.warning(f"Kunne ikke hente Goodreads 'read'-hylde: {exc}")
            return []

    async def add_to_want_to_read(
        self,
        *,
        goodreads_book_id: str = "",
        title: str = "",
        author: str = "",
        isbn13: str = "",
        num_pages: int = 0,
        pub_year: str = "",
        cover_url: str = "",
    ) -> dict:
        """Add a book to Goodreads Want-to-Read shelf and update local WTR cache."""
        cfg = self.db.get_goodreads_config()
        cookie = cfg.get("cookie_header", "").strip()
        gr_id = str(goodreads_book_id or "").strip()
        remote_synced = False
        status = "local_only"
        detail = ""

        if cookie:
            try:
                async with self._build_client(cookie) as client:
                    if not gr_id and title:
                        cands = await self._search_and_score_editions(
                            client,
                            query=f"{title} {author}".strip(),
                            target_title=title,
                            target_author=author,
                            isbn13=isbn13,
                        )
                        if cands:
                            gr_id = str(cands[0].get("goodreads_book_id") or "").strip()
                    if gr_id:
                        user_id = cfg.get("user_id", "").strip()
                        csrf, _ = await self._fetch_remote_review_context(client, gr_id, user_id)
                        await self._gr_post(
                            client,
                            "/shelf/add_to_shelf",
                            {"book_id": gr_id, "name": "to-read"},
                            csrf_token=csrf,
                        )
                        self._persist_client_cookies(client, cookie)
                        remote_synced = True
                        status = "synced"
                    else:
                        detail = "Kunne ikke finde udgaven på Goodreads; gemt lokalt."
            except GoodreadsAuthError as exc:
                await self._mark_session_expired(str(exc))
                status = "needs_auth"
                detail = str(exc)
            except Exception as exc:
                status = "local_only"
                detail = f"Goodreads-synk fejlede (gemt lokalt i Opdag): {exc}"

        # Only cache in goodreads_want_to_read when remotely synced with a real numeric Goodreads ID —
        # Goodreads auto-sync treats every row in that table as actually present on the remote WTR shelf.
        if remote_synced and gr_id and gr_id.isdigit():
            norm_key = self.db.normalize_book_key(title, author)
            now_ts = int(datetime.now().timestamp())
            with self.db._write_lock:
                with self.db.cache_conn:
                    self.db.cache_conn.execute(
                        """
                        INSERT INTO goodreads_want_to_read (
                            goodreads_book_id, work_id, title, author, norm_key, isbn13, isbn10,
                            num_pages, pub_year, edition_format, cover_url, ratings_count, review_id, fetched_at
                        ) VALUES (?, '', ?, ?, ?, ?, '', ?, ?, '', ?, 0, '', ?)
                        ON CONFLICT(goodreads_book_id) DO UPDATE SET
                            title = excluded.title,
                            author = excluded.author,
                            norm_key = excluded.norm_key,
                            fetched_at = excluded.fetched_at
                        """,
                        (
                            gr_id,
                            title.strip(),
                            author.strip(),
                            norm_key,
                            isbn13.strip(),
                            int(num_pages or 0),
                            str(pub_year or ""),
                            cover_url.strip(),
                            now_ts,
                        ),
                    )
        return {
            "status": status,
            "remote_synced": remote_synced,
            "goodreads_book_id": gr_id if gr_id.isdigit() else "",
            "detail": detail,
        }

    async def mark_book_read(
        self,
        *,
        goodreads_book_id: str = "",
        title: str = "",
        author: str = "",
        isbn13: str = "",
        rating: Optional[int] = None,
        started_at: str = "",
        finished_at: str = "",
    ) -> dict:
        """Mark a book as Read on Goodreads with optional rating (1-5) and full/partial dates (YYYY / YYYY-MM / YYYY-MM-DD)."""
        cfg = self.db.get_goodreads_config()
        cookie = cfg.get("cookie_header", "").strip()
        gr_id = str(goodreads_book_id or "").strip()
        remote_synced = False
        status = "local_only"
        detail = ""

        if cookie:
            try:
                async with self._build_client(cookie) as client:
                    if not gr_id and title:
                        cands = await self._search_and_score_editions(
                            client,
                            query=f"{title} {author}".strip(),
                            target_title=title,
                            target_author=author,
                            isbn13=isbn13,
                        )
                        if cands:
                            gr_id = str(cands[0].get("goodreads_book_id") or "").strip()
                    if gr_id:
                        user_id = cfg.get("user_id", "").strip()
                        csrf, _ = await self._fetch_remote_review_context(client, gr_id, user_id)
                        await self._gr_post(
                            client,
                            "/shelf/add_to_shelf",
                            {"book_id": gr_id, "name": "read"},
                            csrf_token=csrf,
                        )
                        partial_warnings: list[str] = []
                        if rating in (1, 2, 3, 4, 5):
                            try:
                                await self._gr_post(
                                    client,
                                    f"/review/rate/{gr_id}",
                                    {"rating": str(rating)},
                                    csrf_token=csrf,
                                )
                            except GoodreadsAuthError:
                                raise
                            except Exception as rate_exc:
                                logger.warning(f"Goodreads rating fejl for {gr_id}: {rate_exc}")
                                partial_warnings.append("bedømmelse ikke gemt på Goodreads")
                        if started_at or finished_at:
                            sess_id = ""
                            if user_id:
                                try:
                                    _, sess_id = await self._lookup_review_and_session_on_shelf(
                                        client, user_id, gr_id, "read"
                                    )
                                except Exception:
                                    sess_id = ""
                            date_ok = await self._post_reading_session_date(
                                client,
                                user_id,
                                gr_id,
                                sess_id,
                                started_at=started_at,
                                finished_at=finished_at,
                                csrf_token=csrf,
                            )
                            if not date_ok:
                                partial_warnings.append("læsedato ikke gemt på Goodreads")
                        self._persist_client_cookies(client, cookie)
                        remote_synced = True
                        status = "synced"
                        if partial_warnings:
                            detail = f"Markeret som læst på Goodreads (bemærk: {', '.join(partial_warnings)})."
                    else:
                        detail = "Kunne ikke finde udgaven på Goodreads; gemt lokalt."
            except GoodreadsAuthError as exc:
                await self._mark_session_expired(str(exc))
                status = "needs_auth"
                detail = str(exc)
            except Exception as exc:
                status = "local_only"
                detail = f"Goodreads-synk fejlede (gemt lokalt i Opdag): {exc}"

        # Drop from local WTR cache when marked as read
        try:
            norm_key = self.db.normalize_book_key(title, author)
            with self.db._write_lock:
                with self.db.cache_conn:
                    if gr_id and gr_id.isdigit():
                        self.db.cache_conn.execute(
                            "DELETE FROM goodreads_want_to_read WHERE goodreads_book_id = ?",
                            (gr_id,),
                        )
                    if norm_key:
                        self.db.cache_conn.execute(
                            "DELETE FROM goodreads_want_to_read WHERE norm_key = ?",
                            (norm_key,),
                        )
        except Exception:
            pass

        return {
            "status": status,
            "remote_synced": remote_synced,
            "goodreads_book_id": gr_id if gr_id.isdigit() else "",
            "detail": detail,
        }

    def is_book_in_want_to_read_cache(self, *, isbn: str = "", title: str = "", author: str = "") -> bool:
        """Check locally cached Want-to-Read shelf without performing HTTP requests."""
        wtr_items = self.db.list_goodreads_want_to_read()
        if not wtr_items:
            return False
        isbn13, _ = normalize_isbn(isbn)
        return bool(
            self._match_in_want_to_read(
                wtr_items,
                isbn13=isbn13,
                title=(title or "").strip(),
                author=(author or "").strip(),
            )
        )

    def _match_in_want_to_read(
        self,
        wtr_items: list[dict],
        *,
        isbn13: str = "",
        title: str = "",
        author: str = "",
    ) -> Optional[dict]:
        """Check if book exists in cached Want-to-Read shelf by ISBN-13 or strong Title+Author."""
        if not wtr_items:
            return None

        if isbn13:
            for item in wtr_items:
                if item.get("isbn13") == isbn13:
                    return {**item, "confidence": 1.0, "match_source": "want_to_read"}

        best: Optional[dict] = None
        best_score = 0.0
        for item in wtr_items:
            t_sim = _text_similarity(title, item.get("title", ""))
            a_sim = _author_similarity(author, item.get("author", "")) if author else 0.8
            if t_sim >= 0.86 and a_sim >= 0.70:
                score = round(0.6 * t_sim + 0.4 * a_sim, 4)
                if score > best_score:
                    best_score = score
                    best = item

        if best and best_score >= 0.84:
            return {**best, "confidence": min(0.97, best_score), "match_source": "want_to_read"}
        return None

    async def resolve_book_candidates(
        self,
        *,
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        isbn: str = "",
    ) -> dict:
        """
        Run the 3-step entity resolution cascade:
        0. Return existing bound mapping if already resolved.
        1. Check user's Want-to-Read shelf (ISBN-13 or Title+Author), then direct ISBN-13 search.
        2. Search '{title} {author}', filter audiobooks/box sets, weight by pages & ratings.
        3. Return 'matched' (auto-bound) or 'needs_review' with top candidates for human selection.
        """
        clean_md5 = (partial_md5 or "").strip().lower()
        clean_title = (title or "").strip()
        clean_author = (author or "").strip()
        isbn13, _ = normalize_isbn(isbn)
        if not isbn13:
            isbn13 = await asyncio.to_thread(
                find_local_epub_isbn, self.db, clean_md5, clean_title, clean_author
            )

        # 0. Check local cache ("Bind én gang")
        existing = self.db.get_goodreads_mapping(partial_md5=clean_md5, title=clean_title, author=clean_author)
        if existing and existing.get("status") in ("matched", "ignored"):
            return {"status": existing["status"], "mapping": existing, "candidates": existing.get("candidates", [])}

        cfg = self.db.get_goodreads_config()
        cookie = cfg.get("cookie_header", "").strip()

        # Load cached/fresh Want-to-Read shelf so we have wtr_ids ready for scoring & fallback
        try:
            wtr_items = await self.refresh_want_to_read(force=False)
        except GoodreadsAuthError:
            raise
        except Exception as exc:
            logger.warning(f"Want-to-Read opslag fejlede, fortsætter med søgning: {exc}")
            wtr_items = self.db.list_goodreads_want_to_read()

        wtr_ids = {str(x["goodreads_book_id"]) for x in wtr_items}
        candidates: list[dict] = []
        seen_cands: set[str] = set()

        async with self._build_client(cookie) as client:
            # 1. Direct ISBN-13 search on Goodreads FIRST
            if isbn13:
                resp = await self._gr_get(client, f"/search?q={quote_plus(isbn13)}")
                if "/book/show/" in str(resp.url):
                    m_url_id = re.search(r"/book/show/(\d+)", str(resp.url))
                    book_info = parse_book_page_html(resp.text, fallback_book_id=m_url_id.group(1) if m_url_id else "")
                    bid = book_info.get("goodreads_book_id", "")
                    if bid:
                        book_info["isbn13"] = book_info.get("isbn13") or isbn13
                        book_info["in_want_to_read"] = bid in wtr_ids
                        if (
                            int(book_info.get("num_pages") or 0) > 0
                            and not _is_unwanted_format(book_info.get("edition_format", ""), book_info.get("title", ""))
                        ):
                            mapping = self.db.upsert_goodreads_mapping({
                                "partial_md5": clean_md5,
                                "isbn13": isbn13,
                                "title": clean_title or book_info.get("title", ""),
                                "author": clean_author or book_info.get("author", ""),
                                "goodreads_book_id": bid,
                                "goodreads_work_id": book_info.get("work_id", ""),
                                "goodreads_review_id": book_info.get("review_id", ""),
                                "matched_title": book_info.get("title", ""),
                                "matched_author": book_info.get("author", ""),
                                "matched_edition": book_info.get("edition_format", ""),
                                "matched_pages": int(book_info.get("num_pages") or 0),
                                "matched_year": book_info.get("pub_year", ""),
                                "matched_cover_url": book_info.get("cover_url", ""),
                                "match_source": "isbn",
                                "confidence": 0.98,
                                "status": "matched",
                                "candidates": [book_info],
                            })
                            return {"status": "matched", "mapping": mapping, "candidates": [book_info]}
                        seen_cands.add(bid)
                        candidates.append(book_info)
                else:
                    for c in parse_search_results_html(resp.text)[:5]:
                        if c["goodreads_book_id"] not in seen_cands:
                            c["in_want_to_read"] = c["goodreads_book_id"] in wtr_ids
                            seen_cands.add(c["goodreads_book_id"])
                            candidates.append(c)

            # 2. If ISBN did not match unambiguously, check user's Want-to-Read shelf
            wtr_match = self._match_in_want_to_read(wtr_items, isbn13=isbn13, title=clean_title, author=clean_author)
            if wtr_match and (
                not _is_unwanted_format(wtr_match.get("edition_format", ""), wtr_match.get("title", ""))
                or wtr_match.get("isbn13") == isbn13
            ):
                mapping = self.db.upsert_goodreads_mapping({
                    "partial_md5": clean_md5,
                    "isbn13": isbn13 or wtr_match.get("isbn13", ""),
                    "title": clean_title,
                    "author": clean_author,
                    "goodreads_book_id": wtr_match["goodreads_book_id"],
                    "goodreads_work_id": wtr_match.get("work_id", ""),
                    "goodreads_review_id": wtr_match.get("review_id", ""),
                    "matched_title": wtr_match.get("title", clean_title),
                    "matched_author": wtr_match.get("author", clean_author),
                    "matched_edition": wtr_match.get("edition_format", ""),
                    "matched_pages": int(wtr_match.get("num_pages") or 0),
                    "matched_year": wtr_match.get("pub_year", ""),
                    "matched_cover_url": wtr_match.get("cover_url", ""),
                    "match_source": "want_to_read",
                    "confidence": wtr_match["confidence"],
                    "status": "matched",
                    "candidates": [wtr_match],
                })
                return {"status": "matched", "mapping": mapping, "candidates": [wtr_match]}

            # 2b. Check user's currently-reading & read shelves before searching Goodreads (avoids duplicate editions)
            user_id = cfg.get("user_id", "").strip()
            if user_id:
                for shelf_name in ("currently-reading", "read"):
                    try:
                        shelf_items = await self._fetch_shelf_books(client, user_id, shelf_name, max_pages=1)
                    except Exception:
                        shelf_items = []
                    shelf_match = self._match_in_want_to_read(
                        shelf_items, isbn13=isbn13, title=clean_title, author=clean_author
                    )
                    if shelf_match and (
                        not _is_unwanted_format(shelf_match.get("edition_format", ""), shelf_match.get("title", ""))
                        or shelf_match.get("isbn13") == isbn13
                    ):
                        mapping = self.db.upsert_goodreads_mapping({
                            "partial_md5": clean_md5,
                            "isbn13": isbn13 or shelf_match.get("isbn13", ""),
                            "title": clean_title,
                            "author": clean_author,
                            "goodreads_book_id": shelf_match["goodreads_book_id"],
                            "goodreads_work_id": shelf_match.get("work_id", ""),
                            "goodreads_review_id": shelf_match.get("review_id", ""),
                            "matched_title": shelf_match.get("title", clean_title),
                            "matched_author": shelf_match.get("author", clean_author),
                            "matched_edition": shelf_match.get("edition_format", ""),
                            "matched_pages": int(shelf_match.get("num_pages") or 0),
                            "matched_year": shelf_match.get("pub_year", ""),
                            "matched_cover_url": shelf_match.get("cover_url", ""),
                            "match_source": f"{shelf_name}_shelf",
                            "confidence": shelf_match["confidence"],
                            "status": "matched",
                            "candidates": [shelf_match],
                        })
                        return {"status": "matched", "mapping": mapping, "candidates": [shelf_match]}

            # 3. Title + Author search & edition enrichment
            query = " ".join(p for p in (clean_title, clean_author) if p).strip()
            top_candidates = await self._search_and_score_editions(
                client,
                query=query,
                target_title=clean_title,
                target_author=clean_author,
                isbn13=isbn13,
                wtr_items=wtr_items,
                wtr_ids=wtr_ids,
                seed_candidates=candidates,
                seen_ids=seen_cands,
            )

        # Decide auto-match vs human-in-the-loop
        auto_matched = False
        if top_candidates:
            top = top_candidates[0]
            second_score = top_candidates[1]["confidence"] if len(top_candidates) > 1 else 0.0
            has_pages = int(top.get("num_pages") or 0) > 0
            not_unwanted = not _is_unwanted_format(top.get("edition_format", ""), top.get("title", ""))
            if (
                top["confidence"] >= 0.80
                and has_pages
                and not_unwanted
                and (len(top_candidates) == 1 or (top["confidence"] - second_score) >= 0.06 or top.get("in_want_to_read"))
            ):
                auto_matched = True

        if auto_matched:
            winner = top_candidates[0]
            mapping = self.db.upsert_goodreads_mapping({
                "partial_md5": clean_md5,
                "isbn13": isbn13 or winner.get("isbn13", ""),
                "title": clean_title,
                "author": clean_author,
                "goodreads_book_id": winner["goodreads_book_id"],
                "goodreads_work_id": winner.get("work_id", ""),
                "matched_title": winner.get("title", clean_title),
                "matched_author": winner.get("author", clean_author),
                "matched_edition": winner.get("edition_format", ""),
                "matched_pages": int(winner.get("num_pages") or 0),
                "matched_year": winner.get("pub_year", ""),
                "matched_cover_url": winner.get("cover_url", ""),
                "match_source": "want_to_read" if winner.get("in_want_to_read") else "search_auto",
                "confidence": winner["confidence"],
                "status": "matched",
                "candidates": top_candidates,
            })
            return {"status": "matched", "mapping": mapping, "candidates": top_candidates}

        # Step 3: Human-in-the-loop fallback
        mapping = self.db.upsert_goodreads_mapping({
            "partial_md5": clean_md5,
            "isbn13": isbn13,
            "title": clean_title,
            "author": clean_author,
            "status": "needs_review",
            "confidence": top_candidates[0]["confidence"] if top_candidates else 0.0,
            "candidates": top_candidates,
        })
        return {"status": "needs_review", "mapping": mapping, "candidates": top_candidates}

    async def _fetch_shelf_books(
        self,
        client: httpx.AsyncClient,
        user_id: str,
        shelf: str,
        max_pages: int = 1,
    ) -> list[dict]:
        """Fetch books on a specific Goodreads user shelf (non-fatal on non-200)."""
        if not user_id or not shelf:
            return []
        items: list[dict] = []
        for page in range(1, max(1, max_pages) + 1):
            resp = await client.get(
                f"/review/list/{user_id}?shelf={shelf}&per_page=100&page={page}&sort=date_updated&order=d"
            )
            if resp.status_code != 200 or is_login_response(resp.text, str(resp.url)):
                break
            page_items = parse_want_to_read_html(resp.text)
            if not page_items:
                break
            items.extend(page_items)
            if len(page_items) < 100:
                break
        return items

    async def _search_and_score_editions(
        self,
        client: httpx.AsyncClient,
        *,
        query: str,
        target_title: str,
        target_author: str,
        isbn13: str = "",
        wtr_items: Optional[list[dict]] = None,
        wtr_ids: Optional[set[str]] = None,
        seed_candidates: Optional[list[dict]] = None,
        seen_ids: Optional[set[str]] = None,
    ) -> list[dict]:
        """Search Goodreads editions, enrich top 5 candidates via /book/show, and return scored top 5."""
        candidates = list(seed_candidates or [])
        seen_cands = set(seen_ids or set())
        wtr_id_set = set(wtr_ids or set())

        if query:
            search_resp = await self._gr_get(client, f"/search?q={quote_plus(query)}")
            if "/book/show/" in str(search_resp.url):
                m_url_id = re.search(r"/book/show/(\d+)", str(search_resp.url))
                direct = parse_book_page_html(
                    search_resp.text, fallback_book_id=m_url_id.group(1) if m_url_id else ""
                )
                bid = direct.get("goodreads_book_id", "")
                if bid and bid not in seen_cands:
                    direct["in_want_to_read"] = bid in wtr_id_set
                    seen_cands.add(bid)
                    candidates.append(direct)
            else:
                for c in parse_search_results_html(search_resp.text)[:20]:
                    bid = c["goodreads_book_id"]
                    if bid not in seen_cands:
                        c["in_want_to_read"] = bid in wtr_id_set
                        seen_cands.add(bid)
                        candidates.append(c)

        pre_non_unwanted = [
            c for c in candidates if not _is_unwanted_format(c.get("edition_format", ""), c.get("title", ""))
        ]
        pre_pool = pre_non_unwanted if pre_non_unwanted else candidates
        pre_pool.sort(
            key=lambda x: (
                1 if x.get("in_want_to_read") else 0,
                _author_similarity(target_author, x.get("author", "")) if target_author else 0.5,
                int(x.get("ratings_count") or 0),
            ),
            reverse=True,
        )

        enriched: list[dict] = []
        enriched_ids: set[str] = set()
        for idx, cand in enumerate(pre_pool):
            if idx < 5 and (int(cand.get("num_pages") or 0) == 0 or not cand.get("edition_format")):
                try:
                    b_resp = await self._gr_get(client, f"/book/show/{cand['goodreads_book_id']}")
                    b_info = parse_book_page_html(b_resp.text, fallback_book_id=cand["goodreads_book_id"])
                    cand = {
                        **cand,
                        "goodreads_book_id": b_info.get("goodreads_book_id") or cand["goodreads_book_id"],
                        "title": b_info.get("title") or cand.get("title", ""),
                        "author": b_info.get("author") or cand.get("author", ""),
                        "work_id": b_info.get("work_id") or cand.get("work_id", ""),
                        "num_pages": int(b_info.get("num_pages") or cand.get("num_pages") or 0),
                        "edition_format": b_info.get("edition_format") or cand.get("edition_format", ""),
                        "pub_year": b_info.get("pub_year") or cand.get("pub_year", ""),
                        "cover_url": b_info.get("cover_url") or cand.get("cover_url", ""),
                        "ratings_count": int(b_info.get("ratings_count") or cand.get("ratings_count") or 0),
                        "isbn13": b_info.get("isbn13") or cand.get("isbn13", ""),
                    }
                    cand["in_want_to_read"] = cand["goodreads_book_id"] in wtr_id_set
                except GoodreadsAuthError:
                    raise
                except Exception:
                    pass
            if cand["goodreads_book_id"] not in enriched_ids:
                enriched_ids.add(cand["goodreads_book_id"])
                enriched.append(cand)

        for wtr in (wtr_items or []):
            if wtr["goodreads_book_id"] not in seen_cands:
                if _text_similarity(target_title or query, wtr.get("title", "")) >= 0.65:
                    enriched.append({**wtr, "in_want_to_read": True})
                    seen_cands.add(wtr["goodreads_book_id"])

        non_unwanted = [
            c for c in enriched if not _is_unwanted_format(c.get("edition_format", ""), c.get("title", ""))
        ]
        pool = non_unwanted if non_unwanted else enriched

        for c in pool:
            c["confidence"] = score_edition_candidate(
                c,
                target_title=target_title or query,
                target_author=target_author,
                target_isbn13=isbn13,
                wtr_ids=wtr_id_set,
            )
            c["goodreads_url"] = f"{self.base_url}/book/show/{c['goodreads_book_id']}"

        pool.sort(
            key=lambda x: (
                x.get("confidence", 0.0),
                1 if int(x.get("num_pages") or 0) > 0 else 0,
                int(x.get("ratings_count") or 0),
            ),
            reverse=True,
        )
        return pool[:5]

    async def search_edition_candidates(self, *, book_key: str, query: str = "") -> dict:
        """Search alternative Goodreads editions for an existing mapping and reopen edition picker."""
        existing = self.db.get_goodreads_mapping(book_key=book_key)
        if not existing:
            raise ValueError("Bog-mapping ikke fundet.")

        cfg = self.db.get_goodreads_config()
        cookie = cfg.get("cookie_header", "").strip()
        user_id = cfg.get("user_id", "").strip()
        target_title = (existing.get("title") or existing.get("matched_title") or "").strip()
        target_author = (existing.get("author") or existing.get("matched_author") or "").strip()
        search_q = (query or "").strip() or " ".join(p for p in (target_title, target_author) if p).strip()
        wtr_items = self.db.list_goodreads_want_to_read()
        wtr_ids = {str(x["goodreads_book_id"]) for x in wtr_items}

        seed_cands: list[dict] = []
        seen_ids: set[str] = set()
        async with self._build_client(cookie) as client:
            if user_id:
                try:
                    cr_items = await self._fetch_shelf_books(client, user_id, "currently-reading", max_pages=1)
                    for item in cr_items:
                        if _text_similarity(target_title or search_q, item.get("title", "")) >= 0.55:
                            bid = str(item.get("goodreads_book_id") or "")
                            if bid and bid not in seen_ids:
                                seen_ids.add(bid)
                                seed_cands.append({**item, "in_want_to_read": bid in wtr_ids})
                except Exception:
                    pass
            scored_cands = await self._search_and_score_editions(
                client,
                query=search_q,
                target_title=target_title,
                target_author=target_author,
                isbn13=existing.get("isbn13", ""),
                wtr_items=wtr_items,
                wtr_ids=wtr_ids,
                seed_candidates=seed_cands,
                seen_ids=seen_ids,
            )
            self._persist_client_cookies(client, cookie)

        updated = self.db.upsert_goodreads_mapping({
            "book_key": existing["book_key"],
            "status": "needs_review",
            "candidates": scored_cands,
        })
        return {"status": "needs_review", "mapping": updated, "candidates": scored_cands}

    async def bind_manual_edition(
        self,
        *,
        book_key: str = "",
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        goodreads_book_id: str,
    ) -> dict:
        """Bind a book permanently to a user-chosen Goodreads book ID and flush queued events."""
        raw_bid = str(goodreads_book_id or "").strip()
        m = re.search(r"/book/show/(\d+)", raw_bid) or re.fullmatch(r"(\d+)", raw_bid)
        if not m:
            raise ValueError("Ugyldigt Goodreads book ID eller URL.")
        bid = m.group(1)

        existing = self.db.get_goodreads_mapping(
            book_key=book_key,
            partial_md5=partial_md5,
            title=title,
            author=author,
        )
        chosen: dict[str, Any] = {}
        if existing:
            for c in existing.get("candidates", []):
                if str(c.get("goodreads_book_id")) == bid:
                    chosen = c
                    break

        cfg = self.db.get_goodreads_config()
        cookie = cfg.get("cookie_header", "").strip()
        if not chosen.get("title") and cookie:
            try:
                async with self._build_client(cookie) as client:
                    resp = await self._gr_get(client, f"/book/show/{bid}")
                    chosen = parse_book_page_html(resp.text, fallback_book_id=bid)
            except GoodreadsAuthError as exc:
                await self._mark_session_expired(str(exc))
            except Exception:
                pass

        edition_changed = bool(existing and str(existing.get("goodreads_book_id") or "").strip() != bid)
        upsert_payload: dict[str, Any] = {
            "book_key": (existing or {}).get("book_key") or book_key,
            "partial_md5": partial_md5 or (existing or {}).get("partial_md5", ""),
            "title": title or (existing or {}).get("title", "") or chosen.get("title", ""),
            "author": author or (existing or {}).get("author", "") or chosen.get("author", ""),
            "isbn13": (existing or {}).get("isbn13", "") or chosen.get("isbn13", ""),
            "goodreads_book_id": bid,
            "goodreads_work_id": chosen.get("work_id", ""),
            "matched_title": chosen.get("title") or title or (existing or {}).get("title", ""),
            "matched_author": chosen.get("author") or author or (existing or {}).get("author", ""),
            "matched_edition": chosen.get("edition_format", ""),
            "matched_pages": int(chosen.get("num_pages") or 0),
            "matched_year": chosen.get("pub_year", ""),
            "matched_cover_url": chosen.get("cover_url", ""),
            "match_source": "manual",
            "confidence": 1.0,
            "status": "matched",
        }
        if edition_changed:
            upsert_payload.update({
                "goodreads_review_id": "",
                "last_synced_shelf": "",
                "last_synced_pct": 0.0,
                "finished_at": "",
                "is_reread": 0,
            })

        mapping = self.db.upsert_goodreads_mapping(upsert_payload)

        # Replay any queued 'needs_match' items for this book_key
        flushed = await self.flush_queue(book_key=mapping["book_key"])
        if edition_changed and flushed.get("sent", 0) == 0 and cfg.get("enabled") and cookie:
            prog = self.db.find_reading_progress(
                partial_md5=mapping.get("partial_md5", ""),
                title=mapping.get("title", ""),
                author=mapping.get("author", ""),
            )
            if prog and float(prog.get("percentage") or 0.0) > 0.0:
                try:
                    await self.sync_reading_event(
                        partial_md5=mapping.get("partial_md5", ""),
                        title=mapping.get("title", ""),
                        author=mapping.get("author", ""),
                        percentage=float(prog["percentage"]),
                        force=True,
                    )
                    mapping = self.db.get_goodreads_mapping(book_key=mapping["book_key"]) or mapping
                except Exception as exc:
                    logger.warning(f"Goodreads gensync efter udgaveskift fejlede for {bid}: {exc}")

        return {"status": "matched", "mapping": mapping, "flushed": flushed}

    async def _fetch_remote_review_context(
        self,
        client: httpx.AsyncClient,
        book_id: str,
        user_id: str,
    ) -> tuple[str, dict]:
        """Fetch CSRF token and existing Goodreads shelf/review state for a book."""
        book_resp = await self._gr_get(client, f"/book/show/{book_id}")
        csrf = extract_csrf_token(book_resp.text)
        b_state = parse_book_page_html(book_resp.text, fallback_book_id=book_id)
        review_state: dict[str, Any] = {
            "review_id": b_state.get("review_id", ""),
            "shelf": b_state.get("shelf", ""),
            "started_at": "",
            "finished_at": b_state.get("finished_at", ""),
            "read_count": 1 if (b_state.get("shelf") == "read" or b_state.get("finished_at")) else 0,
        }

        # Non-fatal probe of /review/edit/{book_id}: live Goodreads often redirects this route
        # to /user/sign_in even with a valid session, so do not fail auth if it redirects.
        try:
            edit_resp = await client.get(f"/review/edit/{book_id}")
            if edit_resp.status_code == 200 and not is_login_response(edit_resp.text, str(edit_resp.url)):
                edit_state = parse_review_state_html(edit_resp.text)
                for k in ("review_id", "shelf", "started_at", "finished_at", "read_count"):
                    if edit_state.get(k):
                        review_state[k] = edit_state[k]
                if not csrf:
                    csrf = extract_csrf_token(edit_resp.text)
        except Exception:
            pass

        if not csrf:
            probe_paths = ["/user/edit"]
            if user_id:
                probe_paths.append(f"/review/list/{user_id}?shelf=to-read&per_page=1")
            probe_paths.append("/")
            for probe_path in probe_paths:
                try:
                    probe_resp = await self._gr_get(client, probe_path)
                except GoodreadsAuthError:
                    raise
                except Exception:
                    continue
                if probe_resp.status_code != 200:
                    continue
                csrf = extract_csrf_token(probe_resp.text)
                if csrf:
                    break

        return csrf, review_state

    @staticmethod
    @staticmethod
    def _split_ymd(date_str: str) -> Optional[tuple[str, str, str]]:
        raw = (date_str or "").strip()
        m_full = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", raw)
        if m_full:
            return m_full.group(1), str(int(m_full.group(2))), str(int(m_full.group(3)))
        m_ym = re.match(r"^(\d{4})-(\d{2})$", raw)
        if m_ym:
            return m_ym.group(1), str(int(m_ym.group(2))), ""
        m_y = re.match(r"^(\d{4})$", raw)
        if m_y:
            return m_y.group(1), "", ""
        return None

    async def _post_reading_session_date(
        self,
        client: httpx.AsyncClient,
        user_id: str,
        book_id: str,
        reading_session_id: str,
        *,
        started_at: str = "",
        finished_at: str = "",
        csrf_token: str = "",
    ) -> bool:
        """Persist started_at / finished_at on Goodreads via POST /review/update/{book_id} (ReviewEditor)."""
        if not book_id or (not finished_at and not started_at):
            return False
        payload: dict[str, str] = {
            "utf8": "✓",
            "format": "json",
            "view": "table",
        }
        if reading_session_id:
            payload["reading_session_id"] = reading_session_id
        fin_ymd = self._split_ymd(finished_at)
        if fin_ymd:
            payload["review[read_at(1i)]"] = fin_ymd[0]
            payload["review[read_at(2i)]"] = fin_ymd[1]
            payload["review[read_at(3i)]"] = fin_ymd[2]
        start_ymd = self._split_ymd(started_at)
        if start_ymd:
            payload["review[started_at(1i)]"] = start_ymd[0]
            payload["review[started_at(2i)]"] = start_ymd[1]
            payload["review[started_at(3i)]"] = start_ymd[2]

        try:
            await self._gr_post(client, f"/review/update/{book_id}", payload, csrf_token=csrf_token)
            return True
        except GoodreadsAuthError:
            raise
        except Exception as exc:
            logger.warning(f"Goodreads /review/update/{book_id} dato-opdatering fejlede: {exc}")
            return False

    async def _post_optional_review_update(
        self,
        client: httpx.AsyncClient,
        path: str,
        data: dict[str, Any],
        csrf_token: str,
        *,
        fallback_rate_book_id: str = "",
        fallback_rating: int = 0,
        user_id: str = "",
        book_id: str = "",
        reading_session_id: str = "",
        started_at: str = "",
        finished_at: str = "",
    ) -> bool:
        """Post /review/update/{id}, falling back to /review/update/{book_id} date form & /review/rate on 404."""
        try:
            await self._gr_post(client, path, data, csrf_token=csrf_token)
            return True
        except GoodreadsSyncError as exc:
            if "HTTP 404" in str(exc) and path.startswith("/review/update/"):
                logger.info(
                    f"Goodreads {path} returnerede 404 (hylde er allerede opdateret via /shelf/add_to_shelf)."
                )
                target_bid = book_id or fallback_rate_book_id
                if target_bid and (finished_at or started_at):
                    sess_id = reading_session_id
                    if not sess_id and user_id:
                        _, sess_id = await self._lookup_review_and_session_on_shelf(
                            client,
                            user_id,
                            target_bid,
                            "read" if finished_at else "currently-reading",
                        )
                    await self._post_reading_session_date(
                        client,
                        user_id,
                        target_bid,
                        sess_id,
                        started_at=started_at,
                        finished_at=finished_at,
                        csrf_token=csrf_token,
                    )
                if fallback_rate_book_id and fallback_rating in (1, 2, 3, 4, 5):
                    try:
                        await self._gr_post(
                            client,
                            f"/review/rate/{fallback_rate_book_id}",
                            {"rating": str(fallback_rating)},
                            csrf_token=csrf_token,
                        )
                    except GoodreadsAuthError:
                        raise
                    except Exception as rate_exc:
                        logger.warning(
                            f"Goodreads fallback /review/rate/{fallback_rate_book_id} fejlede: {rate_exc}"
                        )
                return False
            raise

    async def _post_optional_read_status(
        self,
        client: httpx.AsyncClient,
        data: dict[str, Any],
        csrf_token: str,
        *,
        user_id: str = "",
        book_id: str = "",
        started_at: str = "",
        finished_at: str = "",
        fallback_shelf: str = "",
        fallback_rating: int = 0,
    ) -> bool:
        """Post /read_statuses, gracefully falling back to shelf/date/rate routes on HTTP 404."""
        try:
            await self._gr_post(client, "/read_statuses", data, csrf_token=csrf_token)
            return True
        except GoodreadsAuthError:
            raise
        except GoodreadsSyncError as exc:
            if "HTTP 404" not in str(exc):
                raise
            logger.info("Goodreads /read_statuses returnerede 404 — fortsætter med hylde/dato-fallback.")
            if fallback_shelf and book_id:
                try:
                    await self._gr_post(
                        client,
                        "/shelf/add_to_shelf",
                        {"book_id": book_id, "name": fallback_shelf},
                        csrf_token=csrf_token,
                    )
                except GoodreadsAuthError:
                    raise
                except Exception as sh_exc:
                    logger.warning(
                        f"Goodreads fallback /shelf/add_to_shelf ({fallback_shelf}) fejlede for {book_id}: {sh_exc}"
                    )
            if book_id and (started_at or finished_at):
                await self._post_reading_session_date(
                    client,
                    user_id,
                    book_id,
                    "",
                    started_at=started_at,
                    finished_at=finished_at,
                    csrf_token=csrf_token,
                )
            if book_id and fallback_rating in (1, 2, 3, 4, 5):
                try:
                    await self._gr_post(
                        client,
                        f"/review/rate/{book_id}",
                        {"rating": str(fallback_rating)},
                        csrf_token=csrf_token,
                    )
                except GoodreadsAuthError:
                    raise
                except Exception as rate_exc:
                    logger.warning(f"Goodreads fallback /review/rate/{book_id} fejlede: {rate_exc}")
            return False

    async def _is_book_missing_from_shelf(
        self,
        client: httpx.AsyncClient,
        user_id: str,
        book_id: str,
        shelf: str,
    ) -> Optional[bool]:
        """Return True if shelf HTML loaded cleanly and book_id is absent, False if present, None if unknown."""
        if not user_id or not book_id or not shelf:
            return None
        try:
            resp = await client.get(
                f"/review/list/{user_id}?shelf={shelf}&per_page=100&sort=date_updated&order=d"
            )
            if resp.status_code != 200 or is_login_response(resp.text, str(resp.url)):
                return None
            if 'id="books"' not in resp.text and 'id="booksBody"' not in resp.text:
                return None
            rid, _ = extract_review_and_session_from_shelf_html(resp.text, book_id)
            if rid or re.search(rf"/book/show/{re.escape(str(book_id))}(?:\D|$)", resp.text):
                return False
            return True
        except Exception:
            return None

    async def _lookup_review_and_session_on_shelf(
        self,
        client: httpx.AsyncClient,
        user_id: str,
        book_id: str,
        shelf: str,
    ) -> tuple[str, str]:
        """Look up (review_id, reading_session_id) for book_id from their Goodreads shelf page."""
        if not user_id or not book_id:
            return "", ""
        try:
            resp = await client.get(
                f"/review/list/{user_id}?shelf={shelf}&per_page=20&sort=date_updated&order=d"
            )
            if resp.status_code == 200 and not is_login_response(resp.text, str(resp.url)):
                return extract_review_and_session_from_shelf_html(resp.text, book_id)
        except Exception:
            pass
        return "", ""

    async def _lookup_review_id_on_shelf(
        self,
        client: httpx.AsyncClient,
        user_id: str,
        book_id: str,
        shelf: str,
    ) -> str:
        """Look up the user's real review_id for book_id from their Goodreads shelf page."""
        review_id, _ = await self._lookup_review_and_session_on_shelf(client, user_id, book_id, shelf)
        return review_id

    async def _resolve_review_id_after_shelf_post(
        self,
        client: httpx.AsyncClient,
        book_id: str,
        user_id: str,
        target_shelf: str,
        shelf_resp_text: str,
        current_review_id: str,
    ) -> str:
        """Resolve real review_id after /shelf/add_to_shelf (never accepting book_id as review_id)."""
        if current_review_id and current_review_id != book_id:
            return current_review_id
        m = re.search(
            r'"review_id"\s*:\s*"?(\d+)"?|id=["\']review_(\d+)["\']|/review/update/(\d+)',
            shelf_resp_text or "",
        )
        if m:
            cand = m.group(1) or m.group(2) or m.group(3)
            if cand and cand != book_id:
                return cand
        if user_id:
            shelf_rid = await self._lookup_review_id_on_shelf(client, user_id, book_id, target_shelf)
            if shelf_rid and shelf_rid != book_id:
                return shelf_rid
        _, remote2 = await self._fetch_remote_review_context(client, book_id, user_id)
        cand2 = str(remote2.get("review_id") or "")
        return cand2 if cand2 and cand2 != book_id else ""

    async def _push_to_goodreads(
        self,
        mapping: dict,
        *,
        percentage: float,
        session_seconds: int = 0,
        is_close: bool = False,
        finished: bool = False,
        rating: Optional[int] = None,
        force: bool = False,
        eligible_to_start: bool = False,
        event_date: Optional[str] = None,
        cfg: Optional[dict] = None,
    ) -> dict:
        """Execute shelf, date, percentage, and rating updates against Goodreads."""
        cfg = cfg or self.db.get_goodreads_config()
        cookie = cfg.get("cookie_header", "").strip()
        if not cookie:
            raise GoodreadsAuthError("Goodreads-cookie mangler.")

        book_id = str(mapping["goodreads_book_id"])
        pct = max(0.0, min(100.0, float(percentage)))
        start_thresh = float(cfg.get("start_threshold_pct", 10.0))
        finish_thresh = float(cfg.get("finish_threshold_pct", 98.0))
        min_delta = float(cfg.get("min_progress_delta", 5.0))
        today = event_date or self.today_str()

        effective_start_ok = bool(
            force
            or eligible_to_start
            or pct >= start_thresh
            or (
                session_seconds >= MIN_SESSION_SECONDS
                and pct >= min(SESSION_START_THRESHOLD_PCT, start_thresh)
            )
        )

        should_finish = bool(finished or pct >= finish_thresh)
        should_start = (
            (not should_finish)
            and effective_start_ok
            and mapping.get("last_synced_shelf") not in ("currently-reading", "read")
        )
        last_pct = float(mapping.get("last_synced_pct") or 0.0)
        delta = abs(pct - last_pct)
        should_send_progress = (
            not should_finish
            and effective_start_ok
            and (
                force
                or should_start
                or delta >= min_delta
                or (is_close and session_seconds >= 600 and delta >= 1.0)
            )
        )

        # If below start threshold and not explicitly finished, skip Goodreads noise (browsing!)
        if not should_start and not should_send_progress and not should_finish and not rating:
            return {"action": "debounced", "percentage": pct, "mapping": mapping}

        actions_taken: list[str] = []

        async with self._build_client(cookie) as client:
            user_id = cfg.get("user_id", "").strip()
            csrf, remote = await self._fetch_remote_review_context(client, book_id, user_id)
            review_id = str(mapping.get("goodreads_review_id") or remote.get("review_id") or "")
            if review_id == book_id:
                review_id = ""
            is_reread = bool(mapping.get("is_reread"))

            # Detect reread if book is already marked 'read' on Goodreads or reopened after finish
            if (
                not mapping.get("last_synced_shelf")
                and (remote.get("shelf") == "read" or bool(remote.get("finished_at")))
            ):
                is_reread = True

            started_at = mapping.get("started_at") or ""
            finished_at = mapping.get("finished_at") or ""
            current_shelf = mapping.get("last_synced_shelf") or ""
            saved_rating = int(rating if rating is not None else (mapping.get("rating") or 0))

            if (
                current_shelf == "read"
                and bool(finished_at)
                and not should_finish
                and effective_start_ok
                and pct < 50.0
                and last_pct >= finish_thresh
            ):
                is_reread = True
                should_start = True
                started_at = today
                finished_at = ""

            # Self-heal if local DB thinks the book is already on currently-reading,
            # but Goodreads actually still has it on to-read or missing from currently-reading.
            if should_send_progress and not should_start and not should_finish and not is_reread:
                if remote.get("shelf") == "to-read":
                    should_start = True
                elif user_id:
                    missing = await self._is_book_missing_from_shelf(client, user_id, book_id, "currently-reading")
                    if missing is True:
                        should_start = True
                        review_id = ""

            # 1. Start reading (> 2%)
            if should_start:
                started_at = started_at or today
                if not is_reread:
                    shelf_resp = await self._gr_post(
                        client,
                        "/shelf/add_to_shelf",
                        {"book_id": book_id, "name": "currently-reading"},
                        csrf_token=csrf,
                    )
                    review_id = await self._resolve_review_id_after_shelf_post(
                        client, book_id, user_id, "currently-reading", shelf_resp.text, review_id
                    )

                if is_reread:
                    await self._post_optional_read_status(
                        client,
                        {
                            "book_id": book_id,
                            "read_status[status]": "currently-reading",
                            "read_status[started_at]": started_at,
                            "reread": "true",
                        },
                        csrf_token=csrf,
                        user_id=user_id,
                        book_id=book_id,
                        started_at=started_at,
                        fallback_shelf="currently-reading",
                    )
                    actions_taken.append("reread_started")
                elif review_id:
                    await self._post_optional_review_update(
                        client,
                        f"/review/update/{review_id}",
                        {
                            "_method": "put",
                            "book_id": book_id,
                            "read_status[status]": "currently-reading",
                            "read_status[started_at]": started_at,
                        },
                        csrf,
                        user_id=user_id,
                        book_id=book_id,
                        started_at=started_at,
                    )
                    actions_taken.append("started")
                else:
                    # Shelf is already updated via /shelf/add_to_shelf; persist start date via ReviewEditor fallback
                    await self._post_reading_session_date(
                        client,
                        user_id,
                        book_id,
                        "",
                        started_at=started_at,
                        csrf_token=csrf,
                    )
                    actions_taken.append("started")
                current_shelf = "currently-reading"

            # 2. Debounced progress percentage (ALWAYS user_status[percent], never page)
            if should_send_progress:
                pct_int = int(round(pct))
                await self._gr_post(
                    client,
                    "/user_status",
                    {
                        "user_status[book_id]": book_id,
                        "user_status[percent]": str(pct_int),
                    },
                    csrf_token=csrf,
                )
                last_pct = pct
                actions_taken.append(f"progress_{pct_int}pct")

            # 3. Finish (>= 98% or explicit finish) + optional 1-5 rating
            if should_finish:
                finished_at = finished_at or today
                started_at = started_at or remote.get("started_at") or today

                if not is_reread:
                    shelf_resp = await self._gr_post(
                        client,
                        "/shelf/add_to_shelf",
                        {"book_id": book_id, "name": "read"},
                        csrf_token=csrf,
                    )
                    review_id = await self._resolve_review_id_after_shelf_post(
                        client, book_id, user_id, "read", shelf_resp.text, review_id
                    )

                finish_payload: dict[str, str] = {
                    "book_id": book_id,
                    "read_status[status]": "read",
                    "read_status[started_at]": started_at,
                    "read_status[finished_at]": finished_at,
                }
                if saved_rating in (1, 2, 3, 4, 5):
                    finish_payload["review[rating]"] = str(saved_rating)

                if is_reread:
                    finish_payload["reread"] = "true"
                    rs_ok = await self._post_optional_read_status(
                        client,
                        finish_payload,
                        csrf_token=csrf,
                        user_id=user_id,
                        book_id=book_id,
                        started_at=started_at,
                        finished_at=finished_at,
                        fallback_shelf="read",
                        fallback_rating=saved_rating,
                    )
                    if rs_ok and saved_rating in (1, 2, 3, 4, 5) and review_id:
                        await self._post_optional_review_update(
                            client,
                            f"/review/update/{review_id}",
                            {"_method": "put", "book_id": book_id, "review[rating]": str(saved_rating)},
                            csrf,
                            fallback_rate_book_id=book_id,
                            fallback_rating=saved_rating,
                        )
                    actions_taken.append("reread_finished")
                elif review_id:
                    await self._post_optional_review_update(
                        client,
                        f"/review/update/{review_id}",
                        {"_method": "put", **finish_payload},
                        csrf,
                        fallback_rate_book_id=book_id,
                        fallback_rating=saved_rating,
                        user_id=user_id,
                        book_id=book_id,
                        started_at=started_at,
                        finished_at=finished_at,
                    )
                    actions_taken.append("finished")
                else:
                    # Shelf is already updated to 'read' via /shelf/add_to_shelf; persist dates + optional rating
                    await self._post_reading_session_date(
                        client,
                        user_id,
                        book_id,
                        "",
                        started_at=started_at,
                        finished_at=finished_at,
                        csrf_token=csrf,
                    )
                    if saved_rating in (1, 2, 3, 4, 5):
                        try:
                            await self._gr_post(
                                client,
                                f"/review/rate/{book_id}",
                                {"rating": str(saved_rating)},
                                csrf_token=csrf,
                            )
                        except GoodreadsAuthError:
                            raise
                        except Exception as rate_exc:
                            logger.warning(f"Goodreads fallback /review/rate/{book_id} fejlede: {rate_exc}")
                    actions_taken.append("finished")

                current_shelf = "read"
                last_pct = 100.0 if pct >= finish_thresh or finished else pct
            elif rating in (1, 2, 3, 4, 5):
                if review_id:
                    await self._post_optional_review_update(
                        client,
                        f"/review/update/{review_id}",
                        {"_method": "put", "book_id": book_id, "review[rating]": str(rating)},
                        csrf,
                        fallback_rate_book_id=book_id,
                        fallback_rating=int(rating),
                    )
                else:
                    await self._gr_post(
                        client,
                        f"/review/rate/{book_id}",
                        {"rating": str(rating)},
                        csrf_token=csrf,
                    )
                actions_taken.append("rated")

            self._persist_client_cookies(client, cookie)

        updated_mapping = self.db.upsert_goodreads_mapping({
            "book_key": mapping["book_key"],
            "goodreads_review_id": review_id,
            "last_synced_pct": last_pct,
            "last_synced_shelf": current_shelf,
            "started_at": started_at,
            "finished_at": finished_at,
            "rating": saved_rating,
            "is_reread": int(is_reread),
            "last_sync_at": int(datetime.now().timestamp()),
        })

        return {
            "action": ",".join(actions_taken) if actions_taken else "noop",
            "is_reread": is_reread,
            "shelf": current_shelf,
            "started_at": started_at,
            "finished_at": finished_at,
            "rating": saved_rating,
            "percentage": last_pct,
            "mapping": updated_mapping,
        }

    async def sync_reading_event(
        self,
        *,
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        isbn: str = "",
        percentage: float = 0.0,
        session_seconds: int = 0,
        is_close: bool = False,
        finished: bool = False,
        rating: Optional[int] = None,
        force: bool = False,
        event_date: Optional[str] = None,
    ) -> dict:
        """
        Main entry point invoked on KOReader/CrossPoint progress updates or manual syncs.
        Handles disabled state, entity resolution, debouncing, and offline/auth queuing.
        """
        cfg = self.db.get_goodreads_config()
        if not cfg.get("enabled"):
            return {"status": "disabled"}

        event_payload = {
            "partial_md5": (partial_md5 or "").strip().lower(),
            "title": (title or "").strip(),
            "author": (author or "").strip(),
            "isbn": (isbn or "").strip(),
            "percentage": float(percentage or 0.0),
            "session_seconds": int(session_seconds or 0),
            "is_close": bool(is_close),
            "finished": bool(finished),
            "rating": rating,
            "force": bool(force),
            "event_date": event_date or self.today_str(),
        }

        existing = self.db.get_goodreads_mapping(
            partial_md5=event_payload["partial_md5"],
            title=event_payload["title"],
            author=event_payload["author"],
        )
        if existing and existing.get("status") == "ignored":
            return {"status": "ignored", "mapping": existing}

        already_active = bool(
            existing
            and existing.get("status") == "matched"
            and existing.get("last_synced_shelf") == "currently-reading"
        )
        is_in_wtr = self.is_book_in_want_to_read_cache(
            isbn=event_payload["isbn"],
            title=event_payload["title"],
            author=event_payload["author"],
        )
        eligible, reason_code, reason_label = evaluate_auto_sync_eligibility(
            percentage=event_payload["percentage"],
            cfg=cfg,
            finished=event_payload["finished"],
            rating=event_payload["rating"],
            force=event_payload["force"],
            session_seconds=event_payload["session_seconds"],
            is_in_wtr=is_in_wtr,
            already_active_on_goodreads=already_active,
        )
        if not eligible:
            return {
                "status": "skipped",
                "action": "debounced",
                "reason": reason_code,
                "reason_label": reason_label,
                "percentage": event_payload["percentage"],
                "mapping": existing,
            }

        if not cfg.get("cookie_header"):
            fallback_key = event_payload["partial_md5"] or self.db.normalize_book_key(
                event_payload["title"], event_payload["author"]
            )
            if fallback_key:
                self.db.enqueue_goodreads_sync(
                    fallback_key,
                    "finish" if finished else "sync_progress",
                    event_payload,
                    status="needs_auth",
                    last_error="Ingen Goodreads-cookie konfigureret.",
                )
            return {"status": "needs_auth", "detail": "Ingen Goodreads-cookie konfigureret."}

        try:
            resolution = await self.resolve_book_candidates(
                partial_md5=event_payload["partial_md5"],
                title=event_payload["title"],
                author=event_payload["author"],
                isbn=event_payload["isbn"],
            )
        except GoodreadsAuthError as exc:
            await self._mark_session_expired(str(exc))
            fallback_key = event_payload["partial_md5"] or self.db.normalize_book_key(
                event_payload["title"], event_payload["author"]
            )
            if fallback_key:
                self.db.enqueue_goodreads_sync(
                    fallback_key,
                    "finish" if finished else "sync_progress",
                    event_payload,
                    status="needs_auth",
                    last_error=str(exc),
                )
            return {"status": "needs_auth", "detail": str(exc)}

        res_status = resolution["status"]
        mapping = resolution["mapping"]

        if res_status == "ignored":
            return {"status": "ignored", "mapping": mapping}

        if res_status == "needs_review":
            self.db.enqueue_goodreads_sync(
                mapping["book_key"],
                "finish" if finished else "sync_progress",
                event_payload,
                status="needs_match",
                last_error="Afventer brugervalg af Goodreads-udgave.",
            )
            return {
                "status": "needs_review",
                "mapping": mapping,
                "candidates": resolution.get("candidates", []),
            }

        try:
            push_res = await self._push_to_goodreads(
                mapping,
                percentage=event_payload["percentage"],
                session_seconds=event_payload["session_seconds"],
                is_close=event_payload["is_close"],
                finished=event_payload["finished"],
                rating=event_payload["rating"],
                force=event_payload["force"],
                eligible_to_start=eligible,
                event_date=event_payload["event_date"],
                cfg=cfg,
            )
            self.db.save_goodreads_config(session_valid=True, last_error="")
            return {"status": "synced", **push_res}
        except GoodreadsAuthError as exc:
            if await self._confirm_session_expired(cfg.get("cookie_header", "")):
                await self._mark_session_expired(str(exc))
                self.db.enqueue_goodreads_sync(
                    mapping["book_key"],
                    "finish" if finished else "sync_progress",
                    event_payload,
                    status="needs_auth",
                    last_error=str(exc),
                )
                return {"status": "needs_auth", "detail": str(exc), "mapping": mapping}
            logger.warning(f"Goodreads endpoint afviste opdatering trods gyldig session: {exc}")
            msg = f"Goodreads endpoint afviste opdatering (session er stadig gyldig): {exc}"
            self.db.enqueue_goodreads_sync(
                mapping["book_key"],
                "finish" if finished else "sync_progress",
                event_payload,
                status="pending",
                last_error=msg,
            )
            return {"status": "queued", "detail": str(exc), "mapping": mapping}
        except Exception as exc:
            logger.warning(f"Goodreads sync fejl, lægger i kø: {exc}")
            self.db.enqueue_goodreads_sync(
                mapping["book_key"],
                "finish" if finished else "sync_progress",
                event_payload,
                status="pending",
                last_error=str(exc),
            )
            return {"status": "queued", "detail": str(exc), "mapping": mapping}

    async def flush_queue(
        self,
        book_key: Optional[str] = None,
        *,
        respect_backoff: bool = False,
        now_ts: Optional[int] = None,
    ) -> dict:
        """Replay pending / needs_auth / needs_match items from the sync queue."""
        async with self._queue_lock:
            items = self.db.list_goodreads_queue(statuses=["pending", "needs_auth", "needs_match"], limit=100)
            if book_key:
                items = [it for it in items if it["book_key"] == book_key]

            cfg = self.db.get_goodreads_config()
            if not cfg.get("enabled"):
                return {"sent": 0, "deferred": 0, "failed": 0, "remaining": len(items)}

            finish_keys = {
                str(it.get("book_key") or "")
                for it in items
                if it.get("event_type") == "finish"
            }
            current_ts = int(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
            sent = 0
            deferred = 0
            failed = 0

            for item in items:
                if item.get("event_type") == "sync_progress" and str(item.get("book_key") or "") in finish_keys:
                    self.db.update_goodreads_queue_item(item["id"], "sent", last_error="Erstattet af finish", increment_attempts=False)
                    continue
                if respect_backoff:
                    if item.get("status") != "pending":
                        deferred += 1
                        continue
                    attempts = int(item.get("attempts") or 0)
                    created_ts = int(item.get("created_at") or 0)
                    if attempts > 0 and created_ts > 0:
                        backoff_sec = min(3600, 300 * (2 ** min(attempts, 4)))
                        if (current_ts - created_ts) < backoff_sec:
                            deferred += 1
                            continue
                payload = item.get("payload") or {}
                res = await self.sync_reading_event(
                    partial_md5=payload.get("partial_md5", ""),
                    title=payload.get("title", ""),
                    author=payload.get("author", ""),
                    isbn=payload.get("isbn", ""),
                    percentage=float(payload.get("percentage", 0.0)),
                    session_seconds=int(payload.get("session_seconds", 0)),
                    is_close=bool(payload.get("is_close", False)),
                    finished=bool(payload.get("finished", False)),
                    rating=payload.get("rating"),
                    force=True,
                    event_date=payload.get("event_date"),
                )
                st = res.get("status")
                if st in ("synced", "ignored"):
                    self.db.update_goodreads_queue_item(item["id"], "sent", increment_attempts=True)
                    sent += 1
                elif st in ("needs_auth", "needs_review"):
                    self.db.update_goodreads_queue_item(
                        item["id"],
                        "needs_auth" if st == "needs_auth" else "needs_match",
                        last_error=res.get("detail", ""),
                        increment_attempts=True,
                    )
                    deferred += 1
                    if st == "needs_auth":
                        break
                elif st == "disabled":
                    break
                elif st == "queued" and (int(item.get("attempts") or 0) + 1) < 10:
                    self.db.update_goodreads_queue_item(
                        item["id"],
                        "pending",
                        last_error=res.get("detail", ""),
                        increment_attempts=True,
                    )
                    deferred += 1
                else:
                    self.db.update_goodreads_queue_item(
                        item["id"],
                        "failed",
                        last_error=res.get("detail", ""),
                        increment_attempts=True,
                    )
                    failed += 1

            return {"sent": sent, "deferred": deferred, "failed": failed}
