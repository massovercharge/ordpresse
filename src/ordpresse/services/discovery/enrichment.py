"""Lag A (AuthorProfile) and Lag B (BookProfile) enrichment + external book verification."""

from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import json
import logging
import math
import re
import time
from typing import Any, Optional
import unicodedata
from urllib.parse import quote, quote_plus

import httpx

from ordpresse.db import Database
from ordpresse.services.discovery.llm_client import (
    JSONParseError,
    LLMCaller,
    LLMRateLimitError,
    call_json_llm,
    extract_partial_json_array_objects,
)
from ordpresse.services.discovery.schemas import AuthorProfile, BookProfile
from ordpresse.services.discovery.store import (
    _build_wtr_rating_index,
    _lookup_wtr_rating,
    build_goodreads_url,
    detect_title_language_hint,
    get_author_profile,
    get_book_candidate,
    is_goodreads_rating_check_fresh,
    normalize_lang_code,
    normalize_preferred_languages,
    sanitize_goodreads_rating,
    update_candidate_context_and_profile,
    update_candidate_goodreads_rating,
    upsert_author_profile,
    utc_now_iso,
)
from ordpresse.services.goodreads_sync import (
    BROWSER_USER_AGENT,
    is_bot_challenge_response,
    is_login_response,
    normalize_isbn,
    parse_book_page_discovery_context,
    parse_book_page_html,
    parse_goodreads_avg_rating,
    parse_search_results_html,
)

logger = logging.getLogger(__name__)

_UA = "DenDanskeOrdpresse/1.0 (https://github.com/ordpresse; book-discovery)"
_WIKI_SECTION_RE = re.compile(
    r"^(?:themes?|style|literary style|writing style|reception|critical reception|"
    r"temaer?|stil|modtagelse|kritisk modtagelse|analyse|baggrund)$",
    re.IGNORECASE,
)


def _norm_compare(text: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", text or "")
    s = re.sub(r"\s*:\s*.*$", "", s)
    s = re.sub(r"[^a-z0-9æøåäöü]+", " ", s.lower())
    return " ".join(s.split())


def _title_similarity(a: str, b: str) -> float:
    na = _norm_compare(a)
    nb = _norm_compare(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return max(0.84, min(len(na), len(nb)) / max(1, max(len(na), len(nb))))
    return SequenceMatcher(None, na, nb).ratio()


def _author_match_score(target: str, candidate: str) -> float:
    ta = {t for t in _norm_compare(target).split() if len(t) > 1}
    ca = {t for t in _norm_compare(candidate).split() if len(t) > 1}
    if not ta or not ca:
        return 0.0
    if ta == ca:
        return 1.0
    inter = len(ta & ca)
    if inter == 0:
        return 0.0
    target_last = _norm_compare(target).split()[-1]
    if target_last in ca:
        return max(0.75, inter / max(len(ta), len(ca)))
    return inter / max(len(ta), len(ca))


# ---------------------------------------------------------------------
# External Open Metadata Collectors (all graceful on error)
# ---------------------------------------------------------------------


async def fetch_wikipedia_author_intro(
    client: httpx.AsyncClient,
    author_name: str,
) -> str:
    clean_name = (author_name or "").strip()
    if not clean_name:
        return ""
    for lang in ("en", "da"):
        url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(clean_name.replace(' ', '_'))}"
        try:
            resp = await client.get(url, headers={"User-Agent": _UA}, timeout=5.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if data.get("type") == "disambiguation":
                continue
            extract = str(data.get("extract") or "").strip()
            if extract:
                return extract[:600]
        except Exception:
            continue
    return ""


async def fetch_wikipedia_book_sections(
    client: httpx.AsyncClient,
    title: str,
    author: str = "",
) -> str:
    """Fetch only Themes, Style, and Reception sections from Wikipedia MediaWiki API."""
    clean_title = (title or "").strip()
    if not clean_title:
        return ""
    for lang in ("en", "da"):
        api_url = f"https://{lang}.wikipedia.org/w/api.php"
        try:
            search_q = f"{clean_title} {author}".strip() if author else clean_title
            sr = await client.get(
                api_url,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": search_q,
                    "srlimit": 2,
                    "format": "json",
                },
                headers={"User-Agent": _UA},
                timeout=5.0,
            )
            if sr.status_code != 200:
                continue
            hits = ((sr.json() or {}).get("query") or {}).get("search") or []
            if not hits:
                continue
            page_title = str(hits[0].get("title") or "")
            if _title_similarity(clean_title, page_title) < 0.60:
                continue

            sec_resp = await client.get(
                api_url,
                params={
                    "action": "parse",
                    "page": page_title,
                    "prop": "sections",
                    "format": "json",
                },
                headers={"User-Agent": _UA},
                timeout=5.0,
            )
            target_sections: list[tuple[str, str]] = []
            if sec_resp.status_code == 200:
                sections = ((sec_resp.json() or {}).get("parse") or {}).get("sections") or []
                for s in sections:
                    line = re.sub(r"<[^>]+>", "", str(s.get("line") or "")).strip()
                    idx = str(s.get("index") or "").strip()
                    if idx and _WIKI_SECTION_RE.match(line):
                        target_sections.append((idx, line))

            chunks: list[str] = []
            for idx, heading in target_sections[:3]:
                pr = await client.get(
                    api_url,
                    params={
                        "action": "parse",
                        "page": page_title,
                        "section": idx,
                        "prop": "text",
                        "format": "json",
                    },
                    headers={"User-Agent": _UA},
                    timeout=5.0,
                )
                if pr.status_code != 200:
                    continue
                raw_html = (((pr.json() or {}).get("parse") or {}).get("text") or {}).get("*") or ""
                plain = re.sub(r"<[^>]+>", " ", raw_html)
                plain = re.sub(r"\[\d+\]", "", plain)
                plain = re.sub(r"\s+", " ", plain).strip()
                if plain:
                    chunks.append(f"{heading}: {plain[:420]}")

            if chunks:
                return "\n".join(chunks)[:1200]

            # Fallback to intro summary if no matching sections existed
            sum_resp = await client.get(
                f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(page_title.replace(' ', '_'))}",
                headers={"User-Agent": _UA},
                timeout=5.0,
            )
            if sum_resp.status_code == 200:
                ext = str((sum_resp.json() or {}).get("extract") or "").strip()
                if ext:
                    return ext[:600]
        except Exception:
            continue
    return ""


def _pick_openlibrary_language(
    raw_langs: Any,
    title: str = "",
    preferred_languages: Optional[list[str]] = None,
) -> str:
    """Choose the best language code from OpenLibrary's unordered language list."""
    raw_list = raw_langs if isinstance(raw_langs, list) else ([raw_langs] if raw_langs else [])
    langs: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        norm = normalize_lang_code(str(item or ""))
        if norm and norm not in seen:
            seen.add(norm)
            langs.append(norm)
    if not langs:
        return ""

    title_hint = detect_title_language_hint(title)
    if title_hint and title_hint in langs:
        return title_hint

    if preferred_languages:
        pref_langs = normalize_preferred_languages(preferred_languages)
        # Keep 'en' ahead of 'da' for neutral/ambiguous titles when both are preferred
        pref_check = (["en"] if "en" in pref_langs else []) + [p for p in pref_langs if p != "en"]
        for pref in pref_check:
            if pref in langs:
                return pref

    if "en" in langs:
        return "en"
    if "da" in langs:
        return "da"
    for fallback in ("no", "sv", "de", "fr", "es"):
        if fallback in langs:
            return fallback
    return langs[0]


async def fetch_openlibrary_book(
    client: httpx.AsyncClient,
    title: str,
    author: str = "",
    isbn13: str = "",
    *,
    strict_match: bool = False,
    preferred_languages: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Query OpenLibrary search (+ work description) for a book."""
    params: dict[str, Any] = {"limit": 5}
    if isbn13:
        params["isbn"] = isbn13
    else:
        if not title:
            return {}
        params["title"] = title
        if author:
            params["author"] = author

    try:
        resp = await client.get(
            "https://openlibrary.org/search.json",
            params=params,
            headers={"User-Agent": _UA},
            timeout=6.0,
        )
        if resp.status_code != 200:
            return {}
        docs = (resp.json() or {}).get("docs") or []
    except Exception:
        return {}

    best_doc: Optional[dict[str, Any]] = None
    best_score = 0.0
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        c_title = str(doc.get("title") or "")
        c_authors = [str(a) for a in (doc.get("author_name") or []) if a]
        t_sim = 1.0 if isbn13 else _title_similarity(title, c_title)
        if t_sim < (0.72 if strict_match else 0.65):
            continue
        a_sim = 1.0
        if author and not isbn13:
            a_sim = max((_author_match_score(author, ca) for ca in c_authors), default=0.0)
            if strict_match and a_sim < 0.55:
                continue
        score = t_sim * 0.65 + a_sim * 0.35
        if score > best_score:
            best_score = score
            best_doc = doc

    if not best_doc:
        return {}

    ol_key = str(best_doc.get("key") or "").strip()
    lang_code = _pick_openlibrary_language(
        best_doc.get("language"),
        title=str(best_doc.get("title") or title),
        preferred_languages=preferred_languages,
    )
    cover_i = best_doc.get("cover_i")
    cover_url = f"https://covers.openlibrary.org/b/id/{cover_i}-M.jpg" if isinstance(cover_i, int) and cover_i > 0 else ""
    subjects = [str(s).strip() for s in (best_doc.get("subject") or []) if str(s).strip()][:10]
    first_author = str((best_doc.get("author_name") or [""])[0] or "").strip()
    isbns = [str(x).strip() for x in (best_doc.get("isbn") or []) if len(str(x).strip()) == 13]
    out: dict[str, Any] = {
        "openlibrary_key": ol_key,
        "title": str(best_doc.get("title") or title).strip(),
        "author": first_author or author,
        "pages": int(best_doc.get("number_of_pages_median") or 0),
        "pub_year": best_doc.get("first_publish_year"),
        "language": lang_code,
        "cover_url": cover_url,
        "subjects": subjects,
        "isbn13": isbns[0] if isbns else isbn13,
        "description": "",
    }

    if ol_key.startswith("/works/"):
        try:
            w_resp = await client.get(
                f"https://openlibrary.org{ol_key}.json",
                headers={"User-Agent": _UA},
                timeout=4.0,
            )
            if w_resp.status_code == 200:
                w_data = w_resp.json() or {}
                desc = w_data.get("description")
                if isinstance(desc, dict):
                    desc = desc.get("value")
                if isinstance(desc, str) and desc.strip():
                    out["description"] = re.sub(r"\s+", " ", desc).strip()[:1000]
                if not out["subjects"] and isinstance(w_data.get("subjects"), list):
                    out["subjects"] = [str(s).strip() for s in w_data["subjects"] if str(s).strip()][:10]
        except Exception:
            pass
    return out


_NON_LATIN_SCRIPT_RE = re.compile(
    r"[\u0400-\u04ff\u0590-\u05ff\u0600-\u06ff\u0900-\u097f\u0e00-\u0e7f"
    r"\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]"
)
_ALLOWED_CF_LANGS = frozenset({"da", "en", "no", "sv", "de", "fr", "es"})


def _has_non_latin_script(text: str) -> bool:
    return bool(_NON_LATIN_SCRIPT_RE.search(text or ""))


def _is_junk_cf_title(title: str) -> bool:
    clean = (title or "").strip()
    if not clean:
        return True
    if _has_non_latin_script(clean):
        return True
    if clean.startswith("[") and clean.endswith("]"):
        return True
    return False


async def fetch_openlibrary_search(
    client: httpx.AsyncClient,
    query: str,
    *,
    author: str = "",
    limit: int = 10,
    preferred_languages: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Search OpenLibrary for candidate books (author-scoped for CF, query-scoped for Concept Hunts)."""
    clean_author = (author or "").strip()
    q = (query or "").strip()
    if not clean_author and not q:
        return []
    allowed_set = (
        set(normalize_preferred_languages(preferred_languages))
        if preferred_languages is not None
        else _ALLOWED_CF_LANGS
    )
    params: dict[str, Any] = {"author": clean_author, "limit": int(limit)} if clean_author else {"q": q, "limit": int(limit)}
    try:
        resp = await client.get(
            "https://openlibrary.org/search.json",
            params=params,
            headers={"User-Agent": _UA},
            timeout=6.0,
        )
        if resp.status_code != 200:
            return []
        docs = (resp.json() or {}).get("docs") or []
    except Exception:
        return []

    results: list[dict[str, Any]] = []
    for doc in docs:
        if not isinstance(doc, dict) or not doc.get("title"):
            continue
        doc_title = str(doc.get("title") or "").strip()
        if _is_junk_cf_title(doc_title):
            continue
        doc_authors = [str(a).strip() for a in (doc.get("author_name") or []) if str(a).strip()]
        if clean_author:
            if not doc_authors or max((_author_match_score(clean_author, da) for da in doc_authors), default=0.0) < 0.55:
                continue
        lang_code = _pick_openlibrary_language(
            doc.get("language"),
            title=doc_title,
            preferred_languages=preferred_languages,
        )
        if clean_author or preferred_languages is not None:
            if lang_code and lang_code not in allowed_set:
                continue
            title_hint = detect_title_language_hint(doc_title)
            if title_hint and title_hint not in allowed_set:
                continue
        cover_i = doc.get("cover_i")
        cover_url = f"https://covers.openlibrary.org/b/id/{cover_i}-M.jpg" if isinstance(cover_i, int) and cover_i > 0 else ""
        results.append({
            "openlibrary_key": str(doc.get("key") or "").strip(),
            "title": doc_title,
            "author": doc_authors[0] if doc_authors else "",
            "pages": int(doc.get("number_of_pages_median") or 0),
            "pub_year": doc.get("first_publish_year"),
            "language": lang_code,
            "cover_url": cover_url,
            "subjects": [str(s).strip() for s in (doc.get("subject") or []) if str(s).strip()][:10],
            "source": "cf",
        })
    return results


def _extract_hardcover_tags(raw_tags: Any) -> tuple[list[str], list[str]]:
    """Parse Hardcover tags/cached_tags supporting both flat lists and categorized dicts."""
    moods: list[str] = []
    tags: list[str] = []

    def _pull(val: Any) -> list[str]:
        out: list[str] = []
        if isinstance(val, list):
            for el in val:
                if isinstance(el, str) and el.strip():
                    out.append(el.strip())
                elif isinstance(el, dict):
                    name = str(el.get("tag") or el.get("name") or el.get("slug") or "").strip()
                    if name:
                        out.append(name)
        return out

    if isinstance(raw_tags, list):
        tags.extend(_pull(raw_tags))
    elif isinstance(raw_tags, dict):
        for k, v in raw_tags.items():
            items = _pull(v)
            kl = str(k).strip().lower()
            if "mood" in kl:
                moods.extend(items)
            else:
                tags.extend(items)
    return list(dict.fromkeys(moods))[:8], list(dict.fromkeys(tags))[:10]


def _parse_hardcover_result_fields(best_doc: dict[str, Any], title: str, author: str) -> dict[str, Any]:
    moods_from_field = [str(m).strip() for m in (best_doc.get("moods") or []) if str(m).strip()][:8]
    tags_from_field: list[str] = []
    cached_tags_only: list[str] = []
    if best_doc.get("tags"):
        _, tags_from_field = _extract_hardcover_tags(best_doc.get("tags"))
    if best_doc.get("cached_tags"):
        moods_from_cached, cached_tags_only = _extract_hardcover_tags(best_doc.get("cached_tags"))
        moods_from_field = list(dict.fromkeys(moods_from_field + moods_from_cached))[:8]
    tags = list(dict.fromkeys(tags_from_field + cached_tags_only))[:10]
    img = best_doc.get("image")
    cover_url = str(img.get("url") if isinstance(img, dict) else (img or "")).strip()
    return {
        "hardcover_id": str(best_doc.get("id") or "").strip(),
        "title": str(best_doc.get("title") or title).strip(),
        "author": str((best_doc.get("author_names") or [author])[0] or author).strip(),
        "pages": int(best_doc.get("pages") or 0),
        "pub_year": best_doc.get("release_year"),
        "description": re.sub(r"\s+", " ", str(best_doc.get("description") or "")).strip()[:1000],
        "moods": moods_from_field,
        "tags": tags,
        "cover_url": cover_url,
    }


async def fetch_hardcover_book(
    client: httpx.AsyncClient,
    token: str,
    title: str,
    author: str = "",
    *,
    strict_match: bool = False,
) -> dict[str, Any]:
    """Optional Hardcover.app GraphQL API enrichment (gracefully returns {} without token)."""
    clean_tok = (token or "").strip()
    if not clean_tok or not title:
        return {}
    auth_header = clean_tok if clean_tok.lower().startswith("bearer ") else f"Bearer {clean_tok}"
    query = """
    query SearchBooks($q: String!) {
      search(query: $q, query_type: "Book", per_page: 5, page: 1) {
        results
      }
    }
    """
    try:
        resp = await client.post(
            "https://api.hardcover.app/v1/graphql",
            json={"query": query, "variables": {"q": f"{title} {author}".strip()}},
            headers={
                "Authorization": auth_header,
                "Content-Type": "application/json",
                "User-Agent": _UA,
            },
            timeout=6.0,
        )
        if resp.status_code != 200:
            return {}
        payload = resp.json() or {}
        raw_results = ((payload.get("data") or {}).get("search") or {}).get("results") or {}
        if isinstance(raw_results, str):
            raw_results = json.loads(raw_results)
        hits = raw_results.get("hits") if isinstance(raw_results, dict) else []
        if not isinstance(hits, list):
            return {}
    except Exception:
        return {}

    best_doc: Optional[dict[str, Any]] = None
    best_score = 0.0
    for hit in hits:
        doc = hit.get("document") if isinstance(hit, dict) else None
        if not isinstance(doc, dict):
            continue
        c_title = str(doc.get("title") or "")
        c_authors = [str(a) for a in (doc.get("author_names") or []) if a]
        t_sim = _title_similarity(title, c_title)
        if t_sim < (0.72 if strict_match else 0.65):
            continue
        a_sim = max((_author_match_score(author, ca) for ca in c_authors), default=0.0) if author else 1.0
        if strict_match and author and a_sim < 0.55:
            continue
        score = t_sim * 0.65 + a_sim * 0.35
        if score > best_score:
            best_score = score
            best_doc = doc

    if not best_doc:
        return {}

    return _parse_hardcover_result_fields(best_doc, title, author)


async def fetch_hardcover_search(
    client: httpx.AsyncClient,
    token: str,
    query: str,
    *,
    author: str = "",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Search Hardcover.app GraphQL API for candidate books (gracefully returns [] without token or on error)."""
    clean_tok = (token or "").strip()
    clean_author = (author or "").strip()
    clean_q = (query or "").strip()
    if not clean_tok or not clean_q:
        return []
    auth_header = clean_tok if clean_tok.lower().startswith("bearer ") else f"Bearer {clean_tok}"
    per_page = min(20, max(1, int(limit)))
    gql = """
    query SearchBooks($q: String!, $perPage: Int!) {
      search(query: $q, query_type: "Book", per_page: $perPage, page: 1) {
        results
      }
    }
    """
    try:
        resp = await client.post(
            "https://api.hardcover.app/v1/graphql",
            json={"query": gql, "variables": {"q": clean_q, "perPage": per_page}},
            headers={
                "Authorization": auth_header,
                "Content-Type": "application/json",
                "User-Agent": _UA,
            },
            timeout=6.0,
        )
        if resp.status_code != 200:
            return []
        payload = resp.json() or {}
        raw_results = ((payload.get("data") or {}).get("search") or {}).get("results") or {}
        if isinstance(raw_results, str):
            raw_results = json.loads(raw_results)
        hits = raw_results.get("hits") if isinstance(raw_results, dict) else []
        if not isinstance(hits, list):
            return []
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for hit in hits:
        doc = hit.get("document") if isinstance(hit, dict) else None
        if not isinstance(doc, dict):
            continue
        raw_title = str(doc.get("title") or "").strip()
        if _is_junk_cf_title(raw_title):
            continue
        parsed = _parse_hardcover_result_fields(doc, raw_title, "")
        if not parsed.get("title") or _is_junk_cf_title(parsed["title"]):
            continue
        if clean_author:
            cand_author = str(parsed.get("author") or "").strip()
            if not cand_author or _author_match_score(clean_author, cand_author) < 0.55:
                continue
        out.append({
            "hardcover_id": parsed.get("hardcover_id", ""),
            "title": parsed["title"],
            "author": parsed.get("author", ""),
            "pages": parsed.get("pages", 0),
            "pub_year": parsed.get("pub_year"),
            "cover_url": parsed.get("cover_url", ""),
            "source": "cf",
            "raw_context": {
                "description": parsed.get("description", ""),
                "moods": parsed.get("moods", []),
                "tags": parsed.get("tags", []),
            },
        })
    return out


def _extract_hardcover_author(cached_contributors: Any) -> str:
    """Extract primary author name from Hardcover book.cached_contributors (preferring Author over Translator/Editor)."""
    data = cached_contributors
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return ""
    if not isinstance(data, list):
        return ""
    fallback = ""
    for entry in data:
        if isinstance(entry, dict):
            author_obj = entry.get("author")
            name = ""
            if isinstance(author_obj, dict) and author_obj.get("name"):
                name = str(author_obj["name"]).strip()
            elif entry.get("name"):
                name = str(entry["name"]).strip()
            if not name:
                continue
            role = str(entry.get("contribution") or entry.get("contributor_role_name") or "").strip().lower()
            if not role or role == "author":
                return name
            if not fallback:
                fallback = name
        elif isinstance(entry, str) and entry.strip():
            return entry.strip()
    return fallback


async def fetch_hardcover_user_library(
    client: httpx.AsyncClient,
    token: str,
    *,
    max_books: int = 500,
) -> dict[str, Any]:
    """Fetch authenticated user's Hardcover library (Want to Read, Reading, Read, DNF, ratings)."""
    clean_tok = (token or "").strip()
    if not clean_tok:
        return {"status": "not_configured", "username": "", "items": [], "error": ""}
    auth_header = clean_tok if clean_tok.lower().startswith("bearer ") else f"Bearer {clean_tok}"
    query = """
    query MeUserBooks($limit: Int!, $offset: Int!) {
      me {
        id
        username
        user_books(limit: $limit, offset: $offset, order_by: [{updated_at: desc}, {id: asc}]) {
          id
          status_id
          rating
          review_raw
          updated_at
          last_read_date
          book {
            id
            title
            pages
            release_year
            cached_contributors
            cached_tags
            image { url }
            default_physical_edition { isbn_13 }
          }
        }
      }
    }
    """
    items: list[dict[str, Any]] = []
    username = ""
    page_size = 100
    offset = 0
    while offset < max_books:
        limit = min(page_size, max_books - offset)
        try:
            resp = await client.post(
                "https://api.hardcover.app/v1/graphql",
                json={"query": query, "variables": {"limit": limit, "offset": offset}},
                headers={
                    "Authorization": auth_header,
                    "Content-Type": "application/json",
                    "User-Agent": _UA,
                },
                timeout=15.0,
            )
        except Exception as exc:
            return {"status": "error", "username": username, "items": items, "error": str(exc)[:200]}
        if resp.status_code != 200:
            return {
                "status": "error",
                "username": username,
                "items": items,
                "error": f"Hardcover API svarede HTTP {resp.status_code}",
            }
        try:
            payload = resp.json() or {}
        except Exception as exc:
            return {"status": "error", "username": username, "items": items, "error": str(exc)[:200]}
        errors = payload.get("errors")
        if errors:
            msg = str(errors[0].get("message") if isinstance(errors[0], dict) else errors[0])
            return {"status": "error", "username": username, "items": items, "error": msg[:200]}

        raw_me = (payload.get("data") or {}).get("me")
        me_obj = raw_me[0] if isinstance(raw_me, list) and raw_me else (raw_me if isinstance(raw_me, dict) else None)
        if not isinstance(me_obj, dict):
            return {
                "status": "error",
                "username": username,
                "items": items,
                "error": "Ugyldigt svar fra Hardcover me-query.",
            }
        if not username and me_obj.get("username"):
            username = str(me_obj["username"]).strip()

        user_books = me_obj.get("user_books") or []
        if not isinstance(user_books, list) or not user_books:
            break

        for ub in user_books:
            if not isinstance(ub, dict):
                continue
            book = ub.get("book") or {}
            if not isinstance(book, dict):
                continue
            title = str(book.get("title") or "").strip()
            if not title:
                continue
            hc_id = str(book.get("id") or "").strip()
            author = _extract_hardcover_author(book.get("cached_contributors"))
            moods, tags = _extract_hardcover_tags(book.get("cached_tags"))
            img = book.get("image")
            cover_url = str(img.get("url") if isinstance(img, dict) else (img or "")).strip()
            def_ed = book.get("default_physical_edition")
            isbn13 = str(def_ed.get("isbn_13") if isinstance(def_ed, dict) else "").strip()
            rating_raw = ub.get("rating")
            rating: Optional[float] = None
            if rating_raw not in (None, ""):
                try:
                    rv = float(rating_raw)
                    if rv > 0:
                        rating = rv
                except (TypeError, ValueError):
                    rating = None
            sig_date = str(ub.get("last_read_date") or "").strip()
            if not sig_date and ub.get("updated_at"):
                sig_date = str(ub["updated_at"])[:10]
            try:
                status_id = int(ub.get("status_id") or 0)
            except (TypeError, ValueError):
                status_id = 0
            try:
                pages = int(book.get("pages") or 0)
            except (TypeError, ValueError):
                pages = 0
            items.append({
                "hardcover_id": hc_id,
                "title": title,
                "author": author,
                "status_id": status_id,
                "rating": rating,
                "review_text": str(ub.get("review_raw") or "").strip()[:2000],
                "signal_date": sig_date,
                "pages": pages,
                "pub_year": book.get("release_year"),
                "isbn13": isbn13,
                "cover_url": cover_url,
                "moods": moods,
                "tags": tags,
            })

        if len(user_books) < limit:
            break
        offset += len(user_books)

    return {"status": "ok", "username": username, "items": items, "error": ""}


async def add_hardcover_want_to_read(
    client: httpx.AsyncClient,
    token: str,
    *,
    hardcover_id: str = "",
    title: str = "",
    author: str = "",
) -> dict[str, Any]:
    """Add a book to the authenticated user's Hardcover Want to Read shelf (status_id=1)."""
    clean_tok = (token or "").strip()
    if not clean_tok:
        return {"synced": False, "hardcover_id": "", "detail": "Hardcover-token ikke konfigureret."}

    resolved_id = str(hardcover_id or "").strip()
    if not resolved_id.isdigit() or int(resolved_id) <= 0:
        found = await fetch_hardcover_book(client, clean_tok, title, author, strict_match=True)
        resolved_id = str(found.get("hardcover_id") or "").strip()
    if not resolved_id.isdigit() or int(resolved_id) <= 0:
        return {"synced": False, "hardcover_id": "", "detail": "Kunne ikke finde bogen på Hardcover."}

    book_id_int = int(resolved_id)
    auth_header = clean_tok if clean_tok.lower().startswith("bearer ") else f"Bearer {clean_tok}"
    mutation = """
    mutation AddHardcoverWtr($bookId: Int!) {
      insert_user_book(object: { book_id: $bookId, status_id: 1 }) {
        id
        error
      }
    }
    """
    try:
        resp = await client.post(
            "https://api.hardcover.app/v1/graphql",
            json={"query": mutation, "variables": {"bookId": book_id_int}},
            headers={
                "Authorization": auth_header,
                "Content-Type": "application/json",
                "User-Agent": _UA,
            },
            timeout=12.0,
        )
        if resp.status_code != 200:
            return {
                "synced": False,
                "hardcover_id": str(book_id_int),
                "detail": f"Hardcover svarede HTTP {resp.status_code}.",
            }
        payload = resp.json() or {}
        errors = payload.get("errors")
        if errors:
            msg = str(errors[0].get("message") if isinstance(errors[0], dict) else errors[0])
            return {"synced": False, "hardcover_id": str(book_id_int), "detail": msg[:200]}
        res = (payload.get("data") or {}).get("insert_user_book") or {}
        if res.get("error"):
            return {"synced": False, "hardcover_id": str(book_id_int), "detail": str(res["error"])[:200]}
        return {
            "synced": True,
            "hardcover_id": str(book_id_int),
            "user_book_id": res.get("id"),
            "detail": "",
        }
    except Exception as exc:
        return {"synced": False, "hardcover_id": str(book_id_int), "detail": str(exc)[:200]}


GOODREADS_RATING_BACKOFF_SECONDS = 300.0
_GR_RATING_BACKOFF_UNTIL: float = 0.0

_DERIVATIVE_KEYWORDS = (
    "study guide",
    "summary",
    "workbook",
    "teacher's guide",
    "cliffsnotes",
    "sparknotes",
    "box set",
    "boxed set",
    "box-set",
    "books set",
    "book set",
    "collection set",
    "books collection",
    "omnibus",
    "estuche",
)

_GR_EDITION_TAIL_RE = re.compile(
    r"\s+\b(?:paperback|hardcover|kindle\s+edition|ebook|mass\s+market(?:\s+paperback)?)\b\s*$",
    re.IGNORECASE,
)


def reset_goodreads_rating_backoff() -> None:
    """Reset the in-process Goodreads public rating backoff timer (used in tests)."""
    global _GR_RATING_BACKOFF_UNTIL
    _GR_RATING_BACKOFF_UNTIL = 0.0


def _norm_gr_compare(text: str) -> str:
    """Normalize text for Goodreads matching, keeping æ/ø/å and folding other diacritics."""
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(text or ""))
    s = re.sub(r"\s*:\s*.*$", "", s)
    out_chars: list[str] = []
    for ch in s.lower():
        if ch in ("æ", "ø", "å"):
            out_chars.append(ch)
        else:
            decomp = unicodedata.normalize("NFKD", ch)
            out_chars.append("".join(c for c in decomp if not unicodedata.combining(c)))
    folded = re.sub(r"[^a-z0-9æøå]+", " ", "".join(out_chars))
    return " ".join(folded.split())


def _gr_title_similarity(target: str, candidate: str, author: str = "") -> float:
    cand_clean = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(candidate or "")).strip()
    if author:
        author_pat = re.escape(re.sub(r"\s+", " ", author).strip())
        if author_pat:
            cand_clean = re.sub(rf"\s+by\s+{author_pat}\b.*$", "", cand_clean, flags=re.IGNORECASE).strip()
    # Also strip generic trailing " by First [Middle] Last" before edition suffixes
    cand_clean = re.sub(r"\s+by\s+[A-ZÀ-Ž][^:()]+$", "", cand_clean).strip()
    cand_clean = _GR_EDITION_TAIL_RE.sub("", cand_clean).strip()
    na = _norm_gr_compare(target)
    nb = _norm_gr_compare(cand_clean)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return max(0.84, min(len(na), len(nb)) / max(1, max(len(na), len(nb))))
    return SequenceMatcher(None, na, nb).ratio()


def _gr_author_match_score(target: str, candidate: str) -> float:
    ta_list = [t for t in _norm_gr_compare(target).split() if len(t) > 1]
    ca_list = [t for t in _norm_gr_compare(candidate).split() if len(t) > 1]
    if not ta_list or not ca_list:
        return 0.0
    ta = set(ta_list)
    ca = set(ca_list)
    if ta == ca:
        return 1.0
    inter = len(ta & ca)
    if inter == 0:
        return 0.0
    if ta_list[-1] in ca:
        return max(0.75, inter / max(len(ta), len(ca)))
    return inter / max(len(ta), len(ca))


def _is_derivative_book(hit_title: str, hit_format: str, target_title: str, raw_title: str = "") -> bool:
    hay = f"{hit_title} {raw_title} {hit_format}".lower()
    target_low = (target_title or "").lower()
    return any(kw in hay and kw not in target_low for kw in _DERIVATIVE_KEYWORDS)


def _clean_gr_search_title(title: str) -> str:
    t = re.sub(r"\[[^\]]*\]", " ", str(title or "").strip())
    t = re.sub(r"\([^)]*#\d+[^)]*\)", " ", t)
    t = re.sub(
        r"\((?:[^)]*(?:edition|ed\.|udgave|epub|pdf|mobi|azw3|unabridged|abridged|illustrated)[^)]*)\)",
        " ",
        t,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", t).strip()


def _short_gr_search_title(title: str) -> str:
    clean = _clean_gr_search_title(title)
    if ":" not in clean:
        return ""
    main = clean.split(":", 1)[0].strip()
    if len(main) <= 2 or main.lower() == clean.lower():
        return ""
    return main


def _parse_goodreads_autocomplete_json(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        return []
    hits: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        book_id = str(item.get("bookId") or "").strip()
        if not book_id.isdigit():
            continue
        raw_title = str(item.get("title") or "").strip()
        bare_title = str(item.get("bookTitleBare") or "").strip()
        author_obj = item.get("author")
        author_name = (
            str(author_obj.get("name") or "").strip()
            if isinstance(author_obj, dict)
            else str(author_obj or "").strip()
        )
        avg_rating = parse_goodreads_avg_rating(item.get("avgRating"))
        try:
            ratings_count = max(0, int(item.get("ratingsCount") or 0))
        except (TypeError, ValueError):
            ratings_count = 0
        try:
            num_pages = max(0, int(item.get("numPages") or 0))
        except (TypeError, ValueError):
            num_pages = 0
        hits.append({
            "goodreads_book_id": book_id,
            "title": bare_title or raw_title,
            "raw_title": raw_title,
            "author": author_name,
            "avg_rating": avg_rating,
            "ratings_count": ratings_count,
            "num_pages": num_pages,
            "edition_format": "",
        })
    return hits


def _clean_gr_search_author(author: str) -> str:
    a = re.sub(r"\s*\((?:author|auth\.|ed\.|editor|translator)\)", "", str(author or "").strip(), flags=re.I)
    if a.lower() in ("unknown", "unknown author", "ukendt", "ukendt forfatter", "n/a"):
        return ""
    return re.sub(r"\s+", " ", a).strip()


def _is_gr_rate_limited(resp: httpx.Response) -> bool:
    if resp.status_code in (202, 429, 403):
        return True
    if is_bot_challenge_response(resp.status_code, resp.text or ""):
        return True
    if resp.status_code == 200 and is_login_response(resp.text or "", str(resp.url)):
        return True
    return False


async def fetch_goodreads_rating_for_book(
    client: httpx.AsyncClient,
    *,
    goodreads_id: str = "",
    isbn13: str = "",
    title: str = "",
    author: str = "",
) -> dict[str, Any]:
    """Fetch public Goodreads average star rating & count via JSON auto_complete with HTML fallback (no cookies)."""
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "application/json,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,da;q=0.8",
    }
    gid = str(goodreads_id or "").strip()
    gid_num = gid if gid.isdigit() else ""
    valid_isbn13, _ = normalize_isbn(str(isbn13 or ""))
    clean_title = _clean_gr_search_title(title)
    short_title = _short_gr_search_title(title)
    clean_author = _clean_gr_search_author(author)
    had_authoritative_200 = False
    had_transient_error = False
    ac_succeeded_200 = False
    ac_rate_limited = False

    def _result(
        *,
        out_gid: str = "",
        avg_rating: Optional[float] = None,
        ratings_count: int = 0,
        checked: bool = False,
        rate_limited: bool = False,
    ) -> dict[str, Any]:
        clean_out_gid = out_gid if (out_gid and out_gid.isdigit()) else gid_num
        return {
            "goodreads_id": clean_out_gid,
            "avg_rating": sanitize_goodreads_rating(avg_rating),
            "ratings_count": max(0, int(ratings_count or 0)),
            "checked": bool(checked),
            "rate_limited": bool(rate_limited),
        }

    async def _match_search_hits(
        hits: list[dict[str, Any]],
        *,
        is_isbn_search: bool,
        allow_page_fetch: bool = True,
    ) -> dict[str, Any] | None:
        scored: list[tuple[float, dict[str, Any]]] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            h_gid = str(hit.get("goodreads_book_id") or "").strip()
            h_title = str(hit.get("title") or "").strip()
            h_raw_title = str(hit.get("raw_title") or "").strip()
            h_author = str(hit.get("author") or "").strip()
            h_fmt = str(hit.get("edition_format") or "").strip()
            if not h_gid or not h_gid.isdigit() or not h_title:
                continue
            if _is_derivative_book(h_title, h_fmt, clean_title, raw_title=h_raw_title):
                continue
            if not is_isbn_search:
                t_sim = _gr_title_similarity(clean_title, h_title, author=clean_author)
                if t_sim < 0.72:
                    continue
                if clean_author:
                    a_sim = _gr_author_match_score(clean_author, h_author)
                    if a_sim < 0.55:
                        continue
                else:
                    a_sim = 0.7
            else:
                if clean_title:
                    t_sim = _gr_title_similarity(clean_title, h_title, author=clean_author)
                    if t_sim < 0.55:
                        continue
                else:
                    t_sim = 1.0
                if clean_author and h_author:
                    a_sim = _gr_author_match_score(clean_author, h_author)
                else:
                    a_sim = 0.8
            cnt = max(0, int(hit.get("ratings_count") or 0))
            is_audio = any(kw in f"{h_title} {h_raw_title} {h_fmt}".lower() for kw in ("audiobook", "audible", "audio cd"))
            gid_boost = 0.15 if (gid_num and h_gid == gid_num) else 0.0
            score = (
                t_sim * 0.65
                + a_sim * 0.35
                + gid_boost
                + (0.05 if not is_audio else 0.0)
                + min(0.05, math.log10(cnt + 1) * 0.008)
            )
            scored.append((score, hit))

        if not scored:
            return None
        scored.sort(key=lambda pair: pair[0], reverse=True)
        best = scored[0][1]
        best_gid = str(best.get("goodreads_book_id") or "").strip()
        best_avg = sanitize_goodreads_rating(best.get("avg_rating"))
        best_cnt = max(0, int(best.get("ratings_count") or 0))
        if best_avg is not None:
            return _result(out_gid=best_gid, avg_rating=best_avg, ratings_count=best_cnt, checked=True)

        if not allow_page_fetch:
            return None

        # Fetch book page once to extract JSON-LD/DOM rating
        try:
            b_resp = await client.get(
                f"https://www.goodreads.com/book/show/{best_gid}",
                headers=headers,
                follow_redirects=True,
                timeout=6.0,
            )
            if _is_gr_rate_limited(b_resp):
                return _result(rate_limited=True)
            if b_resp.status_code == 200 and b_resp.text:
                b_info = parse_book_page_html(b_resp.text, fallback_book_id=best_gid)
                b_avg = sanitize_goodreads_rating(b_info.get("avg_rating"))
                b_cnt = max(best_cnt, int(b_info.get("ratings_count") or 0))
                b_gid = str(b_info.get("goodreads_book_id") or best_gid).strip()
                return _result(
                    out_gid=b_gid,
                    avg_rating=b_avg,
                    ratings_count=b_cnt,
                    checked=(b_avg is not None or bool(b_info.get("title"))),
                )
        except Exception:
            pass
        return None

    # Primary Path: Public JSON /book/auto_complete (bypasses AWS WAF 202 on HTML routes)
    ac_queries: list[tuple[str, bool]] = []
    seen_q: set[str] = set()
    for q_text, is_isbn in (
        (valid_isbn13, True),
        (clean_title, False),
        (f"{clean_title} {clean_author}".strip() if (clean_title and clean_author) else "", False),
        (short_title, False),
    ):
        q_clean = str(q_text or "").strip()
        q_key = f"{int(is_isbn)}:{q_clean.lower()}"
        if q_clean and q_key not in seen_q:
            seen_q.add(q_key)
            ac_queries.append((q_clean, is_isbn))

    for q_text, is_isbn in ac_queries:
        try:
            resp = await client.get(
                "https://www.goodreads.com/book/auto_complete",
                params={"format": "json", "q": q_text},
                headers=headers,
                follow_redirects=True,
                timeout=6.0,
            )
            if _is_gr_rate_limited(resp):
                ac_rate_limited = True
                break
            if resp.status_code == 200:
                ac_succeeded_200 = True
                had_authoritative_200 = True
                try:
                    payload = resp.json()
                except Exception:
                    continue
                hits = _parse_goodreads_autocomplete_json(payload)
                matched = await _match_search_hits(hits, is_isbn_search=is_isbn, allow_page_fetch=False)
                if matched is not None and matched.get("avg_rating") is not None:
                    return matched
            elif resp.status_code >= 500:
                had_transient_error = True
        except Exception:
            had_transient_error = True

    if ac_rate_limited:
        return _result(rate_limited=True)

    # Fallback Path: HTML /book/show/{gid} and /search?q=...
    # Step 1: Direct book page when numeric goodreads_id is known
    if gid_num:
        try:
            resp = await client.get(
                f"https://www.goodreads.com/book/show/{gid_num}",
                headers=headers,
                follow_redirects=True,
                timeout=6.0,
            )
            if _is_gr_rate_limited(resp):
                if ac_succeeded_200:
                    return _result(checked=(had_authoritative_200 and not had_transient_error), rate_limited=False)
                return _result(rate_limited=True)
            if resp.status_code == 200 and resp.text:
                info = parse_book_page_html(resp.text, fallback_book_id=gid_num)
                avg = sanitize_goodreads_rating(info.get("avg_rating"))
                cnt = max(0, int(info.get("ratings_count") or 0))
                out_gid = str(info.get("goodreads_book_id") or gid_num).strip()
                if avg is not None:
                    return _result(out_gid=out_gid, avg_rating=avg, ratings_count=cnt, checked=True)
                if info.get("title"):
                    had_authoritative_200 = True
            elif resp.status_code >= 500:
                had_transient_error = True
        except Exception:
            had_transient_error = True

    # Step 2: ISBN-13 HTML search when no rating found yet
    if valid_isbn13:
        try:
            resp = await client.get(
                f"https://www.goodreads.com/search?q={quote_plus(valid_isbn13)}",
                headers=headers,
                follow_redirects=True,
                timeout=6.0,
            )
            if _is_gr_rate_limited(resp):
                if ac_succeeded_200:
                    return _result(checked=(had_authoritative_200 and not had_transient_error), rate_limited=False)
                return _result(rate_limited=True)
            if resp.status_code == 200 and resp.text:
                had_authoritative_200 = True
                if "/book/show/" in str(resp.url):
                    m_url = re.search(r"/book/show/(\d+)", str(resp.url))
                    info = parse_book_page_html(resp.text, fallback_book_id=m_url.group(1) if m_url else "")
                    parsed_isbn, _ = normalize_isbn(str(info.get("isbn13") or ""))
                    parsed_title = str(info.get("title") or "")
                    parsed_author = str(info.get("author") or "")
                    if parsed_isbn and parsed_isbn == valid_isbn13:
                        isbn_match_ok = True
                    elif parsed_isbn and parsed_isbn != valid_isbn13:
                        t_ok = bool(clean_title) and (_gr_title_similarity(clean_title, parsed_title, author=clean_author) >= 0.72)
                        a_ok = (not clean_author) or (_gr_author_match_score(clean_author, parsed_author) >= 0.55)
                        isbn_match_ok = t_ok and a_ok
                    else:
                        isbn_match_ok = (not clean_title) or (_gr_title_similarity(clean_title, parsed_title, author=clean_author) >= 0.55)
                    if isbn_match_ok:
                        avg = sanitize_goodreads_rating(info.get("avg_rating"))
                        if avg is not None:
                            return _result(
                                out_gid=str(info.get("goodreads_book_id") or ""),
                                avg_rating=avg,
                                ratings_count=int(info.get("ratings_count") or 0),
                                checked=True,
                            )
                else:
                    hits = parse_search_results_html(resp.text)
                    matched = await _match_search_hits(hits, is_isbn_search=True)
                    if matched is not None:
                        if matched.get("rate_limited") and ac_succeeded_200:
                            return _result(checked=(had_authoritative_200 and not had_transient_error), rate_limited=False)
                        return matched
            elif resp.status_code >= 500:
                had_transient_error = True
        except Exception:
            had_transient_error = True

    # Step 3: Title + Author HTML search when no rating found yet
    if clean_title:
        query = f"{clean_title} {clean_author}".strip()
        try:
            resp = await client.get(
                f"https://www.goodreads.com/search?q={quote_plus(query)}",
                headers=headers,
                follow_redirects=True,
                timeout=6.0,
            )
            if _is_gr_rate_limited(resp):
                if ac_succeeded_200:
                    return _result(checked=(had_authoritative_200 and not had_transient_error), rate_limited=False)
                return _result(rate_limited=True)
            if resp.status_code == 200 and resp.text:
                had_authoritative_200 = True
                if "/book/show/" in str(resp.url):
                    m_url = re.search(r"/book/show/(\d+)", str(resp.url))
                    info = parse_book_page_html(resp.text, fallback_book_id=m_url.group(1) if m_url else "")
                    parsed_title = str(info.get("title") or "")
                    parsed_author = str(info.get("author") or "")
                    t_ok = _gr_title_similarity(clean_title, parsed_title, author=clean_author) >= 0.72
                    a_ok = (not clean_author) or (_gr_author_match_score(clean_author, parsed_author) >= 0.55)
                    if t_ok and a_ok:
                        avg = sanitize_goodreads_rating(info.get("avg_rating"))
                        return _result(
                            out_gid=str(info.get("goodreads_book_id") or ""),
                            avg_rating=avg,
                            ratings_count=int(info.get("ratings_count") or 0),
                            checked=True,
                        )
                else:
                    hits = parse_search_results_html(resp.text)
                    matched = await _match_search_hits(hits, is_isbn_search=False)
                    if matched is not None:
                        if matched.get("rate_limited") and ac_succeeded_200:
                            return _result(checked=(had_authoritative_200 and not had_transient_error), rate_limited=False)
                        return matched
            elif resp.status_code >= 500:
                had_transient_error = True
        except Exception:
            had_transient_error = True

    return _result(checked=(had_authoritative_200 and not had_transient_error), rate_limited=False)


async def fetch_goodreads_book_context(
    client: httpx.AsyncClient,
    goodreads_id: str,
) -> dict[str, Any]:
    """Fetch public Goodreads book page metadata, tags, similar books, and contrast reviews."""
    gid = str(goodreads_id or "").strip()
    if not gid or not gid.isdigit():
        return {}
    try:
        resp = await client.get(
            f"https://www.goodreads.com/book/show/{gid}",
            headers={"User-Agent": BROWSER_USER_AGENT},
            follow_redirects=True,
            timeout=6.0,
        )
        if _is_gr_rate_limited(resp) or resp.status_code != 200 or not resp.text:
            return {}
        return parse_book_page_discovery_context(resp.text, current_book_id=gid)
    except Exception:
        return {}


# ---------------------------------------------------------------------
# Hallucination Verification Gate
# ---------------------------------------------------------------------


async def verify_book_candidate_externally(
    title: str,
    author: str,
    cfg: dict[str, Any],
    *,
    client: Optional[httpx.AsyncClient] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Optional[dict[str, Any]]:
    """
    Strictly verify an LLM-seeded book title against OpenLibrary (and Hardcover if configured).
    Returns verified metadata dict, or None if unverified (rejects hallucinated titles 100%).
    """
    clean_title = (title or "").strip()
    clean_author = (author or "").strip()
    if not clean_title or not clean_author:
        return None

    own_client = client is None
    if own_client:
        kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
        if transport is not None:
            kwargs["transport"] = transport
        client = httpx.AsyncClient(**kwargs)

    try:
        ol = await fetch_openlibrary_book(
            client,
            clean_title,
            clean_author,
            strict_match=True,
            preferred_languages=cfg.get("preferred_languages"),
        )
        if ol and ol.get("openlibrary_key"):
            return {
                "title": ol.get("title") or clean_title,
                "author": ol.get("author") or clean_author,
                "openlibrary_key": ol["openlibrary_key"],
                "isbn13": ol.get("isbn13", ""),
                "pages": ol.get("pages", 0),
                "pub_year": ol.get("pub_year"),
                "language": ol.get("language", ""),
                "cover_url": ol.get("cover_url", ""),
                "raw_context": {
                    "description": ol.get("description", ""),
                    "subjects": ol.get("subjects", []),
                },
            }

        hc_token = str(cfg.get("hardcover_api_token") or "").strip()
        if hc_token:
            hc = await fetch_hardcover_book(client, hc_token, clean_title, clean_author, strict_match=True)
            if hc and hc.get("hardcover_id"):
                return {
                    "title": hc.get("title") or clean_title,
                    "author": hc.get("author") or clean_author,
                    "hardcover_id": hc["hardcover_id"],
                    "pages": hc.get("pages", 0),
                    "pub_year": hc.get("pub_year"),
                    "cover_url": hc.get("cover_url", ""),
                    "raw_context": {
                        "description": hc.get("description", ""),
                        "moods": hc.get("moods", []),
                        "tags": hc.get("tags", []),
                    },
                }
        return None
    finally:
        if own_client:
            await client.aclose()


# ---------------------------------------------------------------------
# Lag A: AuthorProfile
# ---------------------------------------------------------------------


async def ensure_author_profile(
    db: Database,
    author_name: str,
    cfg: dict[str, Any],
    *,
    client: Optional[httpx.AsyncClient] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> Optional[dict[str, Any]]:
    """Return cached AuthorProfile or generate & cache it once per author."""
    clean_author = (author_name or "").strip()
    if not clean_author:
        return None
    cached = get_author_profile(db, clean_author)
    if cached and cached.get("profile"):
        return cached

    if llm_caller is None and not str(cfg.get("llm_api_key") or "").strip():
        return None

    own_client = client is None
    if own_client:
        kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
        if transport is not None:
            kwargs["transport"] = transport
        client = httpx.AsyncClient(**kwargs)

    try:
        wiki_intro = await fetch_wikipedia_author_intro(client, clean_author)
        system_prompt = (
            "Du laver en ultrakort, nøgtern forfatterprofil til litteratur-filtrering.\n"
            "Returnér KUN et enkelt gyldigt JSON-objekt:\n"
            "{\n"
            '  "writing_style": "kort beskrivelse af sprog og stil (maks 160 tegn)",\n'
            '  "typical_themes": ["2-5 typiske temaer"],\n'
            '  "research_depth": "low|medium|high",\n'
            '  "melodrama_risk": "low|medium|high",\n'
            '  "short_summary": "1-2 nøgterne sætninger (maks 320 tegn)"\n'
            "}"
        )
        user_payload = {"author": clean_author, "wikipedia_intro": wiki_intro}
        raw = await call_json_llm(
            cfg,
            system_prompt=system_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False),
            temperature=0.1,
            max_tokens=2048,
            transport=transport,
            llm_caller=llm_caller,
        )
        profile = AuthorProfile.model_validate({
            "writing_style": str(raw.get("writing_style") or "").strip()[:160],
            "typical_themes": [str(t).strip() for t in (raw.get("typical_themes") or []) if str(t).strip()][:6] or ["fiction"],
            "research_depth": str(raw.get("research_depth") or "medium").strip().lower(),
            "melodrama_risk": str(raw.get("melodrama_risk") or "low").strip().lower(),
            "short_summary": str(raw.get("short_summary") or "").strip()[:320],
        })
        return upsert_author_profile(db, clean_author, profile.model_dump())
    except LLMRateLimitError:
        raise
    except Exception as exc:
        logger.warning("Could not generate AuthorProfile for %s: %r", clean_author, exc)
        return None
    finally:
        if own_client:
            await client.aclose()


def score_author_fit(
    author_profile_record: Optional[dict[str, Any]],
    taste_summary: Optional[dict[str, Any]],
) -> float:
    """Lightweight Trin 0 priority score for ordering/filtering authors before Lag B."""
    if not author_profile_record or not author_profile_record.get("profile"):
        return 0.0
    ap = author_profile_record["profile"]
    score = 0.0
    if not taste_summary:
        return score
    summary_low = (taste_summary.get("core_summary") or "").lower()
    dislikes_low = " ".join(
        str(h.get("statement") or "").lower()
        for h in (taste_summary.get("hypotheses") or [])
        if h.get("polarity") == "dislike" and h.get("status") != "rejected"
    )
    if ap.get("melodrama_risk") == "high" and ("melodrama" in dislikes_low or "melodrama" in summary_low):
        score -= 2.0
    if ap.get("research_depth") == "high" and any(w in summary_low for w in ("research", "faglig", "håndværk", "historisk", "dybde")):
        score += 1.5
    themes = [str(t).lower() for t in (ap.get("typical_themes") or [])]
    for t in themes:
        if len(t) >= 4 and t in summary_low:
            score += 0.5
    return score


# ---------------------------------------------------------------------
# Lag B: BookProfile
# ---------------------------------------------------------------------


async def gather_book_raw_context(
    candidate: dict[str, Any],
    cfg: dict[str, Any],
    *,
    client: Optional[httpx.AsyncClient] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Collect compact ~800-1200 token context package + metadata upgrades for a book."""
    own_client = client is None
    if own_client:
        kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
        if transport is not None:
            kwargs["transport"] = transport
        client = httpx.AsyncClient(**kwargs)

    ctx: dict[str, Any] = dict(candidate.get("raw_context") or {})
    meta_updates: dict[str, Any] = {}
    title = str(candidate.get("title") or "")
    author = str(candidate.get("author") or "")
    isbn13 = str(candidate.get("isbn13") or "")
    gr_id = str(candidate.get("goodreads_id") or "")

    try:
        ol = await fetch_openlibrary_book(
            client,
            title,
            author,
            isbn13=isbn13,
            preferred_languages=cfg.get("preferred_languages"),
        )
        if ol:
            for k in ("openlibrary_key", "pages", "pub_year", "language", "cover_url", "isbn13"):
                if ol.get(k):
                    meta_updates[k] = ol[k]
            if ol.get("description") and not ctx.get("description"):
                ctx["description"] = ol["description"]
            if ol.get("subjects"):
                existing_tags = list(ctx.get("tags") or [])
                ctx["tags"] = list(dict.fromkeys(existing_tags + list(ol["subjects"])))[:10]

        hc_token = str(cfg.get("hardcover_api_token") or "").strip()
        if hc_token:
            hc = await fetch_hardcover_book(client, hc_token, title, author)
            if hc:
                for k in ("hardcover_id", "pages", "pub_year", "cover_url"):
                    if hc.get(k):
                        meta_updates[k] = hc[k]
                if hc.get("description") and not ctx.get("description"):
                    ctx["description"] = hc["description"]
                if hc.get("moods"):
                    ctx["moods"] = hc["moods"]
                if hc.get("tags"):
                    existing_tags = list(ctx.get("tags") or [])
                    ctx["tags"] = list(dict.fromkeys(existing_tags + list(hc["tags"])))[:10]

        if gr_id and gr_id.isdigit():
            gr_ctx = await fetch_goodreads_book_context(client, gr_id)
            if gr_ctx:
                if gr_ctx.get("description") and not ctx.get("description"):
                    ctx["description"] = gr_ctx["description"]
                if gr_ctx.get("tags"):
                    existing_tags = list(ctx.get("tags") or [])
                    ctx["tags"] = list(dict.fromkeys(gr_ctx["tags"] + existing_tags))[:10]
                if gr_ctx.get("positive_reviews"):
                    ctx["positive_reviews"] = gr_ctx["positive_reviews"][:2]
                if gr_ctx.get("critical_reviews"):
                    ctx["critical_reviews"] = gr_ctx["critical_reviews"][:2]
                if gr_ctx.get("similar_books"):
                    ctx["similar_books"] = gr_ctx["similar_books"][:10]
                gr_avg = sanitize_goodreads_rating(gr_ctx.get("avg_rating"))
                if gr_avg is not None:
                    meta_updates["goodreads_rating"] = gr_avg
                    meta_updates["goodreads_rating_checked_at"] = utc_now_iso()
                    if int(gr_ctx.get("ratings_count") or 0) > 0:
                        meta_updates["goodreads_ratings_count"] = int(gr_ctx["ratings_count"])

        # Fallback public Goodreads rating lookup when still missing and not freshly checked
        global _GR_RATING_BACKOFF_UNTIL
        existing_gr_rating = sanitize_goodreads_rating(
            meta_updates.get("goodreads_rating") or candidate.get("goodreads_rating")
        )
        already_checked = is_goodreads_rating_check_fresh(
            str(candidate.get("goodreads_rating_checked_at") or ""),
            has_rating=(existing_gr_rating is not None),
        )
        backoff_open = transport is None and time.monotonic() < _GR_RATING_BACKOFF_UNTIL
        if existing_gr_rating is None and not already_checked and not backoff_open:
            gr_res = await fetch_goodreads_rating_for_book(
                client,
                goodreads_id=gr_id,
                isbn13=str(meta_updates.get("isbn13") or isbn13 or ""),
                title=title,
                author=author,
            )
            if gr_res.get("rate_limited"):
                if transport is None:
                    _GR_RATING_BACKOFF_UNTIL = time.monotonic() + GOODREADS_RATING_BACKOFF_SECONDS
            else:
                if gr_res.get("avg_rating") is not None:
                    meta_updates["goodreads_rating"] = gr_res["avg_rating"]
                    if int(gr_res.get("ratings_count") or 0) > 0:
                        meta_updates["goodreads_ratings_count"] = int(gr_res["ratings_count"])
                if gr_res.get("goodreads_id"):
                    meta_updates["goodreads_id"] = str(gr_res["goodreads_id"])
                if gr_res.get("checked"):
                    meta_updates["goodreads_rating_checked_at"] = utc_now_iso()

        if not ctx.get("wikipedia_extract"):
            wiki = await fetch_wikipedia_book_sections(client, title, author)
            if wiki:
                ctx["wikipedia_extract"] = wiki

        if not meta_updates.get("language") and not candidate.get("language"):
            from ordpresse.services.discovery.signals import infer_language_hint

            hint = infer_language_hint(title, str(ctx.get("description") or ctx.get("wikipedia_extract") or ""))
            if hint:
                meta_updates["language"] = hint

        return ctx, meta_updates
    finally:
        if own_client:
            await client.aclose()


def _validate_book_profile_dict(raw: dict[str, Any]) -> dict[str, Any]:
    themes = [str(x).strip() for x in (raw.get("primary_themes") or []) if str(x).strip()][:6]
    if len(themes) < 2:
        themes = (themes + ["litteratur", "tema"])[:2]
    strengths = [str(x).strip() for x in (raw.get("strengths") or []) if str(x).strip()][:4]
    if not strengths:
        strengths = ["Solid fortælling og formidling"]
    criticisms = [str(x).strip() for x in (raw.get("common_criticisms") or []) if str(x).strip()][:4]
    if not criticisms:
        criticisms = ["Ikke alle læsere matcher tempo/tone"]
    validated = BookProfile.model_validate({
        "primary_driver": str(raw.get("primary_driver") or "plot").strip().lower(),
        "realism_level": str(raw.get("realism_level") or "contemporary_realistic").strip().lower(),
        "pacing": str(raw.get("pacing") or "steady").strip().lower(),
        "prose_style": str(raw.get("prose_style") or "").strip()[:120],
        "primary_themes": themes,
        "strengths": strengths,
        "common_criticisms": criticisms,
        "summary_of_appeal": str(raw.get("summary_of_appeal") or "").strip()[:350],
    })
    return validated.model_dump()


async def _profile_batch_in_one_call(
    db: Database,
    batch_items: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    cfg: dict[str, Any],
    *,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
) -> list[dict[str, Any]]:
    """Profile up to ~10 books in a single LLM call (huge Free Tier quota saver)."""
    if not batch_items:
        return []
    packages: list[dict[str, Any]] = []
    for idx, (cand, ctx, meta_updates) in enumerate(batch_items, start=1):
        packages.append({
            "index": idx,
            "title": cand.get("title"),
            "author": cand.get("author"),
            "pages": meta_updates.get("pages") or cand.get("pages") or None,
            "pub_year": meta_updates.get("pub_year") or cand.get("pub_year") or None,
            "blurb": str(ctx.get("description") or "")[:450],
            "tags": (ctx.get("tags") or ctx.get("subjects") or [])[:8],
            "moods": (ctx.get("moods") or [])[:6],
            "wikipedia_notes": str(ctx.get("wikipedia_extract") or "")[:500],
            "positive_5star_reviews": (ctx.get("positive_reviews") or [])[:2],
            "critical_2_3star_reviews": (ctx.get("critical_reviews") or [])[:2],
        })

    system_prompt = (
        "Du laver nøgterne, kondenserede bogprofiler for ALLE bøger i listen ud fra metadata, blurb, Wikipedia og anmeldelser.\n"
        "Returnér KUN et enkelt gyldigt JSON-objekt:\n"
        "{\n"
        '  "profiles": [\n'
        "    {\n"
        '      "index": 1,\n'
        '      "primary_driver": "plot|character|ideas_craft|worldbuilding|atmosphere",\n'
        '      "realism_level": "grounded_historical|contemporary_realistic|hard_speculative|soft_speculative|fantastical",\n'
        '      "pacing": "slow_burn|steady|fast",\n'
        '      "prose_style": "kort karakteristik (maks 120 tegn)",\n'
        '      "primary_themes": ["2-6 temaer"],\n'
        '      "strengths": ["2-4 konkrete grunde til at læsere elsker bogen"],\n'
        '      "common_criticisms": ["2-4 typiske grunde til at læsere står af"],\n'
        '      "summary_of_appeal": "1-2 nøgterne sætninger (maks 350 tegn)"\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    raw_profiles: list[dict[str, Any]] = []
    try:
        raw = await call_json_llm(
            cfg,
            system_prompt=system_prompt,
            user_prompt=json.dumps({"books": packages}, ensure_ascii=False),
            temperature=0.1,
            max_tokens=4096,
            transport=transport,
            llm_caller=llm_caller,
        )
        items = raw.get("profiles")
        if isinstance(items, list):
            raw_profiles = [p for p in items if isinstance(p, dict)]
    except LLMRateLimitError:
        # Persist gathered raw context before propagating rate-limit fast-fail
        for cand, ctx, meta_updates in batch_items:
            update_candidate_context_and_profile(
                db, int(cand["id"]), raw_context=ctx, profile=None, extra_meta=meta_updates
            )
        raise
    except JSONParseError as exc:
        raw_profiles = extract_partial_json_array_objects(exc.raw_content, array_key="profiles")
        logger.warning("Batch BookProfile JSON truncated; salvaged %d/%d items.", len(raw_profiles), len(batch_items))
    except Exception as exc:
        logger.warning("Batch BookProfile generation failed (%d books): %r", len(batch_items), exc)

    by_idx: dict[int, dict[str, Any]] = {}
    for p in raw_profiles:
        try:
            idx = int(p.get("index"))
            by_idx[idx] = _validate_book_profile_dict(p)
        except Exception:
            continue

    results: list[dict[str, Any]] = []
    for idx, (cand, ctx, meta_updates) in enumerate(batch_items, start=1):
        prof = by_idx.get(idx)
        updated = update_candidate_context_and_profile(
            db,
            int(cand["id"]),
            raw_context=ctx,
            profile=prof,
            extra_meta=meta_updates,
        )
        results.append(updated or cand)
    return results


async def ensure_book_profile(
    db: Database,
    candidate: dict[str, Any],
    cfg: dict[str, Any],
    *,
    client: Optional[httpx.AsyncClient] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
    fetch_external: bool = True,
) -> dict[str, Any]:
    """Ensure candidate has raw context and (when LLM configured) a validated BookProfile."""
    if candidate.get("profile"):
        return candidate

    ctx = dict(candidate.get("raw_context") or {})
    meta_updates: dict[str, Any] = {}
    if fetch_external and not (ctx.get("description") or ctx.get("wikipedia_extract") or ctx.get("positive_reviews")):
        ctx, meta_updates = await gather_book_raw_context(
            candidate, cfg, client=client, transport=transport
        )

    profile_dict: Optional[dict[str, Any]] = None
    if llm_caller is not None or str(cfg.get("llm_api_key") or "").strip():
        compact_package = {
            "title": candidate.get("title"),
            "author": candidate.get("author"),
            "pages": meta_updates.get("pages") or candidate.get("pages") or None,
            "pub_year": meta_updates.get("pub_year") or candidate.get("pub_year") or None,
            "blurb": str(ctx.get("description") or "")[:700],
            "tags": (ctx.get("tags") or ctx.get("subjects") or [])[:10],
            "moods": (ctx.get("moods") or [])[:6],
            "wikipedia_notes": str(ctx.get("wikipedia_extract") or "")[:900],
            "positive_5star_reviews": (ctx.get("positive_reviews") or [])[:2],
            "critical_2_3star_reviews": (ctx.get("critical_reviews") or [])[:2],
        }
        system_prompt = (
            "Du laver en nøgtern, kondenseret bogprofil ud fra metadata, blurb, Wikipedia og kontrast-anmeldelser.\n"
            "Brug især 2-3★ anmeldelser til at afsløre typiske kritikpunkter og dealbreakers.\n"
            "Returnér KUN et enkelt gyldigt JSON-objekt med nøglerne:\n"
            "{\n"
            '  "primary_driver": "plot|character|ideas_craft|worldbuilding|atmosphere",\n'
            '  "realism_level": "grounded_historical|contemporary_realistic|hard_speculative|soft_speculative|fantastical",\n'
            '  "pacing": "slow_burn|steady|fast",\n'
            '  "prose_style": "kort karakteristik (maks 120 tegn)",\n'
            '  "primary_themes": ["2-6 temaer"],\n'
            '  "strengths": ["2-4 konkrete grunde til at læsere elsker bogen"],\n'
            '  "common_criticisms": ["2-4 typiske grunde til at læsere står af"],\n'
            '  "summary_of_appeal": "1-2 nøgterne sætninger (maks 350 tegn)"\n'
            "}"
        )
        try:
            raw = await call_json_llm(
                cfg,
                system_prompt=system_prompt,
                user_prompt=json.dumps(compact_package, ensure_ascii=False),
                temperature=0.1,
                max_tokens=3072,
                transport=transport,
                llm_caller=llm_caller,
            )
            profile_dict = _validate_book_profile_dict(raw)
        except LLMRateLimitError:
            update_candidate_context_and_profile(
                db,
                int(candidate["id"]),
                raw_context=ctx,
                profile=None,
                extra_meta=meta_updates,
            )
            raise
        except Exception as exc:
            logger.warning("BookProfile generation failed for '%s': %r", candidate.get("title"), exc)

    updated = update_candidate_context_and_profile(
        db,
        int(candidate["id"]),
        raw_context=ctx,
        profile=profile_dict,
        extra_meta=meta_updates,
    )
    return updated or candidate


async def profile_candidates_concurrently(
    db: Database,
    candidates: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    concurrency: int = 4,
    batch_size: int = 10,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    llm_caller: Optional[LLMCaller] = None,
    fetch_external: bool = True,
) -> list[dict[str, Any]]:
    """Profile candidates concurrently, batching up to batch_size books per LLM call."""
    if not candidates:
        return []
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport

    llm_ready = llm_caller is not None or bool(str(cfg.get("llm_api_key") or "").strip())
    use_batch = (llm_caller is None) and llm_ready and batch_size > 1

    async with httpx.AsyncClient(**kwargs) as client:
        if not use_batch:
            async def _one(cand: dict[str, Any]) -> dict[str, Any]:
                if cand.get("profile"):
                    return cand
                async with sem:
                    return await ensure_book_profile(
                        db,
                        cand,
                        cfg,
                        client=client,
                        transport=transport,
                        llm_caller=llm_caller,
                        fetch_external=fetch_external,
                    )

            return list(await asyncio.gather(*(_one(c) for c in candidates)))

        # Step 1: gather free external raw context concurrently (0 LLM calls)
        out_by_id: dict[int, dict[str, Any]] = {}
        unprofiled_prepared: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []

        async def _prep(cand: dict[str, Any]) -> Optional[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
            if cand.get("profile"):
                out_by_id[int(cand["id"])] = cand
                return None
            ctx = dict(cand.get("raw_context") or {})
            meta_updates: dict[str, Any] = {}
            if fetch_external and not (ctx.get("description") or ctx.get("wikipedia_extract") or ctx.get("positive_reviews")):
                async with sem:
                    ctx, meta_updates = await gather_book_raw_context(
                        cand, cfg, client=client, transport=transport
                    )
            return (cand, ctx, meta_updates)

        prepped = await asyncio.gather(*(_prep(c) for c in candidates))
        for item in prepped:
            if item is not None:
                unprofiled_prepared.append(item)

        # Step 2: batch LLM profiling (up to batch_size books per call) with immediate 429 fast-fail
        # Also used for length 1 so freshly gathered (ctx, meta_updates) are preserved and saved!
        for start in range(0, len(unprofiled_prepared), batch_size):
            chunk = unprofiled_prepared[start : start + batch_size]
            batch_res = await _profile_batch_in_one_call(
                db, chunk, cfg, transport=transport, llm_caller=None
            )
            for updated in batch_res:
                out_by_id[int(updated["id"])] = updated

        return [out_by_id.get(int(c["id"]), c) for c in candidates]


async def enrich_candidates_goodreads_ratings(
    db: Database,
    candidate_ids: list[int],
    *,
    force: bool = False,
    concurrency: int = 3,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> dict[str, Any]:
    """Hydrate missing Goodreads average ratings for a bounded list of candidate IDs."""
    global _GR_RATING_BACKOFF_UNTIL
    dedup_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in candidate_ids or []:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if cid > 0 and cid not in seen:
            seen.add(cid)
            dedup_ids.append(cid)
        if len(dedup_ids) >= 25:
            break

    if not dedup_ids:
        return {"ratings": {}, "fetched": 0, "rate_limited": False}

    wtr_rating_index = _build_wtr_rating_index(db)
    ratings_out: dict[str, dict[str, Any]] = {}
    to_fetch: list[dict[str, Any]] = []

    def _entry_from_cand(c: dict[str, Any]) -> dict[str, Any]:
        gid = str(c.get("goodreads_id") or "").strip()
        avg = sanitize_goodreads_rating(c.get("goodreads_rating"))
        cnt = max(0, int(c.get("goodreads_ratings_count") or 0))
        chk_at = str(c.get("goodreads_rating_checked_at") or "")
        return {
            "goodreads_rating": avg,
            "goodreads_ratings_count": cnt,
            "goodreads_id": gid,
            "goodreads_url": build_goodreads_url(gid),
            "goodreads_rating_checked": bool(
                avg is not None or is_goodreads_rating_check_fresh(chk_at, has_rating=False)
            ),
        }

    for cid in dedup_ids:
        cand = get_book_candidate(db, cid)
        if cand is None:
            continue
        if cand.get("goodreads_rating") is None:
            wtr_hit = _lookup_wtr_rating(cand, wtr_rating_index)
            if wtr_hit is not None:
                updated = update_candidate_goodreads_rating(
                    db,
                    cid,
                    rating=wtr_hit["avg_rating"],
                    ratings_count=int(wtr_hit.get("ratings_count") or 0),
                    goodreads_id=str(wtr_hit.get("goodreads_id") or ""),
                    checked_at=utc_now_iso(),
                )
                cand = updated or cand
        entry = _entry_from_cand(cand)
        ratings_out[str(cid)] = entry

        has_fresh_rating = (
            cand.get("goodreads_rating") is not None
            and is_goodreads_rating_check_fresh(
                str(cand.get("goodreads_rating_checked_at") or ""),
                has_rating=True,
            )
        )
        has_fresh_miss = (
            cand.get("goodreads_rating") is None
            and is_goodreads_rating_check_fresh(
                str(cand.get("goodreads_rating_checked_at") or ""),
                has_rating=False,
            )
        )
        if not force and (cand.get("goodreads_rating") is not None or has_fresh_rating or has_fresh_miss):
            continue
        to_fetch.append(cand)

    if not to_fetch:
        return {"ratings": ratings_out, "fetched": 0, "rate_limited": False}

    if transport is None and time.monotonic() < _GR_RATING_BACKOFF_UNTIL:
        return {"ratings": ratings_out, "fetched": 0, "rate_limited": True}

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    stop_event = asyncio.Event()
    fetched_count = 0
    rate_limited = False

    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(8.0, connect=5.0), "follow_redirects": True}
    if transport is not None:
        kwargs["transport"] = transport

    async with httpx.AsyncClient(**kwargs) as client:
        async def _lookup_one(cand: dict[str, Any]) -> None:
            nonlocal fetched_count, rate_limited
            if stop_event.is_set():
                return
            async with sem:
                if stop_event.is_set():
                    return
                res = await fetch_goodreads_rating_for_book(
                    client,
                    goodreads_id=str(cand.get("goodreads_id") or ""),
                    isbn13=str(cand.get("isbn13") or ""),
                    title=str(cand.get("title") or ""),
                    author=str(cand.get("author") or ""),
                )
                if res.get("rate_limited"):
                    rate_limited = True
                    stop_event.set()
                    if transport is None:
                        _GR_RATING_BACKOFF_UNTIL = time.monotonic() + GOODREADS_RATING_BACKOFF_SECONDS
                    return
                cid = int(cand["id"])
                if res.get("checked") or res.get("avg_rating") is not None:
                    updated = update_candidate_goodreads_rating(
                        db,
                        cid,
                        rating=res.get("avg_rating"),
                        ratings_count=int(res.get("ratings_count") or 0),
                        goodreads_id=str(res.get("goodreads_id") or ""),
                        checked_at=utc_now_iso(),
                    )
                    if updated is not None:
                        ratings_out[str(cid)] = _entry_from_cand(updated)
                        if res.get("avg_rating") is not None:
                            fetched_count += 1

        await asyncio.gather(*(_lookup_one(c) for c in to_fetch))

    return {"ratings": ratings_out, "fetched": fetched_count, "rate_limited": rate_limited}
