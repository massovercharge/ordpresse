"""OPDS 1.2 Catalog and local book archive management for Ordpresse."""

from datetime import datetime, timezone
import html
import os
from pathlib import Path
import re
from typing import Any, Optional
from urllib.parse import quote, urlencode

DEFAULT_BOOKS_DIR = Path(os.getenv("ORDPRESSE_DATA_DIR", "data")) / "books"

OPDS_DEFAULT_PAGE_SIZE = 25
OPDS_MAX_PAGE_SIZE = 100
OPDS_ROOT_RECENT_LIMIT = 5

_DANISH_ALPHABET_ORDER = "abcdefghijklmnopqrstuvwxyzæøå"
_DANISH_RANK = {ch: idx + 1 for idx, ch in enumerate(_DANISH_ALPHABET_ORDER)}
_DANISH_LETTERS_SET = set(_DANISH_ALPHABET_ORDER)

_XML_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_AUTHOR_ROLE_RE = re.compile(
    r"\s*\((?:aut|ill|ccp|edt|trl|author|illustrator)\)",
    re.IGNORECASE,
)
_GENERATIONAL_SUFFIXES = {"jr.", "jr", "sr.", "sr", "ii", "iii", "iv"}

_OPDS_MIME_MAP = {
    "epub": "application/epub+zip",
    "pdf": "application/pdf",
    "cbz": "application/vnd.comicbook+zip",
    "cbr": "application/vnd.comicbook-rar",
}


def get_books_dir() -> Path:
    """Return the absolute path to the persistent books storage directory."""
    d = Path(os.getenv("ORDPRESSE_DATA_DIR", "data")) / "books"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_articles_dir() -> Path:
    """Return the absolute path to the persistent Web-to-EPUB articles directory."""
    d = get_books_dir() / "articles"
    d.mkdir(parents=True, exist_ok=True)
    return d


def normalize_book_title(title: str) -> str:
    """Clean underscores and excessive whitespace from a book title."""
    cleaned = re.sub(r"\s+", " ", (title or "").replace("_", " ")).strip()
    return cleaned or "Ukendt titel"


def normalize_author_name(author: str) -> str:
    """Normalize author name: clean underscores/roles and flip single 'Last, First'."""
    cleaned = _AUTHOR_ROLE_RE.sub("", (author or "").replace("_", " "))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(",;").strip()
    if not cleaned or cleaned.lower() in (
        "ukendt",
        "unknown",
        "ukendt forfatter",
        "unknown author",
    ):
        return "Ukendt forfatter"

    lowered = cleaned.lower()
    if ";" not in cleaned and "&" not in cleaned and " og " not in lowered and cleaned.count(",") == 1:
        last_part, first_part = [p.strip() for p in cleaned.split(",", 1)]
        if last_part and first_part and first_part.lower() not in _GENERATIONAL_SUFFIXES:
            cleaned = f"{first_part} {last_part}"

    return cleaned


def _xml_clean(val: Any) -> str:
    """Strip XML 1.0 forbidden control characters and escape HTML/XML entities (including quotes)."""
    text = _XML_CONTROL_CHARS_RE.sub("", str(val if val is not None else ""))
    return html.escape(text, quote=True)


def canonical_filename(title: str, author: str, ext: str = "epub") -> str:
    """
    Produce a deterministic, filesystem-safe filename shared between
    Kindle KOReader (Anna Fetch) and CrossPoint OS.
    Max 60 chars for title, 40 for author, no special filesystem characters.
    """
    raw_title = re.sub(r"\s+", "_", (title or "Book").strip())
    clean_title = re.sub(r"[^\w.-]", "", raw_title)[:60].strip("._")
    raw_author = re.sub(r"\s+", "_", (author or "").strip())
    clean_author = re.sub(r"[^\w.-]", "", raw_author)[:40].strip("._")
    clean_ext = re.sub(r"[^a-z0-9]", "", (ext or "").lstrip(".").lower()) or "epub"
    if not clean_title:
        clean_title = "Book"
    if clean_author:
        base = f"{clean_title}_{clean_author}".strip("._")
    else:
        base = clean_title.strip("._")
    if not base:
        base = "Book"
    return f"{base}.{clean_ext}"


def format_size_human(size_bytes: int) -> str:
    """Convert bytes to human-readable size string (e.g. '3.1 MB', '800 KB')."""
    if not size_bytes or size_bytes <= 0:
        return "0 KB"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes // 1024} KB"


def danish_sort_key(text: str) -> tuple[tuple[int, int, str], ...]:
    """Return a sort key following Danish alphabetical order (A-Z, Æ, Ø, Å)."""
    s = re.sub(r"\s+", " ", (text or "").strip()).lower()
    out: list[tuple[int, int, str]] = []
    for ch in s:
        if ch in _DANISH_RANK:
            out.append((1, _DANISH_RANK[ch], ch))
        elif ch.isdigit():
            out.append((0, ord(ch), ch))
        else:
            out.append((2, ord(ch), ch))
    return tuple(out)


def letter_bucket(text: str) -> str:
    """Return the uppercase Danish initial letter bucket (A-Z, Æ, Ø, Å) or '#'."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "#"
    first = cleaned[0].lower()
    if first in _DANISH_LETTERS_SET:
        return first.upper()
    return "#"


def compute_formats_by_key(books: list[dict[str, Any]]) -> dict[tuple[str, str], set[str]]:
    """Compute distinct formats per normalized (title, author) across the whole archive."""
    formats_by_key: dict[tuple[str, str], set[str]] = {}
    for b in books:
        key = (
            str(b.get("title") or "").strip().lower(),
            str(b.get("author") or "").strip().lower(),
        )
        fmt_val = str(b.get("format") or "epub").strip().lower()
        formats_by_key.setdefault(key, set()).add(fmt_val)
    return formats_by_key


def build_opds_url(
    base_url: str,
    path: str,
    params: Optional[dict[str, Any]] = None,
    api_key: Optional[str] = None,
) -> str:
    """Build an OPDS URL with safely encoded query params, preserving api_key when present."""
    clean_base = base_url.rstrip("/")
    query_items: dict[str, str] = {}
    if params:
        for k, v in params.items():
            if v is not None and str(v) != "":
                query_items[str(k)] = str(v)
    if api_key:
        query_items["api_key"] = api_key
    if not query_items:
        return f"{clean_base}{path}"
    return f"{clean_base}{path}?{urlencode(query_items)}"


def _build_search_template_url(base_url: str, api_key: Optional[str] = None) -> str:
    """Build OPDS search template URL with literal (unencoded) {searchTerms} placeholder."""
    clean_base = base_url.rstrip("/")
    if api_key:
        encoded_key = quote(api_key, safe="")
        return f"{clean_base}/opds/search?q={{searchTerms}}&api_key={encoded_key}"
    return f"{clean_base}/opds/search?q={{searchTerms}}"


def paginate_items(
    items: list[Any],
    page: int = 1,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
) -> tuple[list[Any], int, int, int]:
    """Slice items into a bounded page, returning (page_items, page, per_page, total_count)."""
    total = len(items)
    safe_per_page = max(1, min(OPDS_MAX_PAGE_SIZE, int(per_page or OPDS_DEFAULT_PAGE_SIZE)))
    max_page = max(1, (total + safe_per_page - 1) // safe_per_page) if total > 0 else 1
    safe_page = max(1, min(max_page, int(page or 1)))
    start = (safe_page - 1) * safe_per_page
    end = start + safe_per_page
    return items[start:end], safe_page, safe_per_page, total


def filter_books_by_query(books: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Case-insensitive multi-token search across title, author, filename, and format."""
    norm_q = re.sub(r"\s+", " ", (query or "").strip()).lower()
    if not norm_q:
        return list(books)
    tokens = [tok for tok in norm_q.split(" ") if tok]
    scored: list[tuple[tuple[int, Any], dict[str, Any]]] = []
    for b in books:
        title = str(b.get("title") or "").strip().lower()
        author = str(b.get("author") or "").strip().lower()
        filename = str(b.get("filename") or "").strip().lower()
        fmt = str(b.get("format") or "").strip().lower()
        haystack = f"{title} {author} {filename} {fmt}"
        if not all(tok in haystack for tok in tokens):
            continue
        if title == norm_q or author == norm_q:
            rank = 0
        elif all(tok in title for tok in tokens):
            rank = 1
        elif all(tok in author for tok in tokens):
            rank = 2
        else:
            rank = 3
        scored.append(((rank, danish_sort_key(title)), b))
    scored.sort(key=lambda pair: pair[0])
    return [b for _, b in scored]


def _render_search_links(clean_base: str, api_key: Optional[str]) -> str:
    search_template = _xml_clean(_build_search_template_url(clean_base, api_key))
    opensearch_href = _xml_clean(build_opds_url(clean_base, "/opds/opensearch.xml", api_key=api_key))
    return (
        f'  <link rel="search" type="application/atom+xml" title="Søg i biblioteket" href="{search_template}"/>\n'
        f'  <link rel="search" type="application/opensearchdescription+xml" title="Søg i Ordpresse Bibliotek" href="{opensearch_href}"/>'
    )


def _render_pagination_links(
    clean_base: str,
    self_path: str,
    page: int,
    per_page: int,
    total_count: int,
    extra_params: Optional[dict[str, Any]],
    api_key: Optional[str],
    feed_kind: str = "acquisition",
) -> tuple[str, str]:
    feed_mime = f"application/atom+xml;profile=opds-catalog;kind={feed_kind}"
    base_params = dict(extra_params or {})
    if per_page != OPDS_DEFAULT_PAGE_SIZE:
        base_params["per_page"] = per_page

    start_index = ((page - 1) * per_page) + 1 if total_count > 0 else 0
    meta_xml = (
        f"  <opensearch:totalResults>{total_count}</opensearch:totalResults>\n"
        f"  <opensearch:startIndex>{start_index}</opensearch:startIndex>\n"
        f"  <opensearch:itemsPerPage>{per_page}</opensearch:itemsPerPage>"
    )

    links: list[str] = []
    first_params = dict(base_params)
    first_params["page"] = 1
    links.append(
        f'  <link rel="first" href="{_xml_clean(build_opds_url(clean_base, self_path, first_params, api_key))}" type="{feed_mime}"/>'
    )
    if page > 1:
        prev_params = dict(base_params)
        prev_params["page"] = page - 1
        links.append(
            f'  <link rel="previous" href="{_xml_clean(build_opds_url(clean_base, self_path, prev_params, api_key))}" type="{feed_mime}"/>'
        )
    if page * per_page < total_count:
        next_params = dict(base_params)
        next_params["page"] = page + 1
        links.append(
            f'  <link rel="next" href="{_xml_clean(build_opds_url(clean_base, self_path, next_params, api_key))}" type="{feed_mime}"/>'
        )
    return meta_xml, "\n".join(links)


def _render_nav_entry_xml(nav: dict[str, Any], now_iso: str) -> str:
    title = _xml_clean(nav.get("title", ""))
    entry_id = _xml_clean(nav.get("id", "urn:ordpresse:nav:item"))
    href = _xml_clean(nav.get("href", ""))
    summary = _xml_clean(nav.get("summary") or nav.get("title", ""))
    kind = str(nav.get("kind") or "acquisition")
    feed_mime = f"application/atom+xml;profile=opds-catalog;kind={kind}"
    return f"""  <entry>
    <title>{title}</title>
    <id>{entry_id}</id>
    <updated>{now_iso}</updated>
    <content type="text">{summary}</content>
    <link rel="subsection" href="{href}" type="{feed_mime}"/>
  </entry>"""


def _render_book_entry_xml(
    b: dict[str, Any],
    clean_base: str,
    api_key: Optional[str],
    now_iso: str,
    formats_by_key: dict[tuple[str, str], set[str]],
) -> str:
    raw_md5 = str(b.get("md5", "") or "")
    md5 = _xml_clean(raw_md5)
    raw_title = str(b.get("title") or "Ukendt titel").strip()
    raw_author = str(b.get("author") or "Ukendt forfatter").strip()
    fmt = str(b.get("format", "epub") or "epub").strip().lower()
    key = (raw_title.lower(), raw_author.lower())
    tag = f"[{fmt.upper()}]"
    if (fmt != "epub" or len(formats_by_key.get(key, set())) > 1) and not raw_title.upper().startswith(tag):
        display_title = f"{tag} {raw_title}"
    else:
        display_title = raw_title
    title = _xml_clean(display_title)
    author = _xml_clean(raw_author)
    size_str = format_size_human(b.get("size_bytes", 0))
    mime_type = _OPDS_MIME_MAP.get(fmt, "application/octet-stream")

    key_qs = f"?api_key={quote(api_key, safe='')}" if api_key else ""
    dl_href = _xml_clean(f"{clean_base}/opds/download/{quote(raw_md5, safe='')}{key_qs}")
    cover_href = _xml_clean(f"{clean_base}/opds/cover/{quote(raw_md5, safe='')}{key_qs}")

    book_date = str(b.get("downloaded_at") or now_iso)
    if not book_date.endswith("Z") and "+" not in book_date:
        book_date += "Z"
    book_date_clean = _xml_clean(book_date)

    progress_pct = b.get("_progress_pct")
    progress_prefix = f"{int(progress_pct)} % læst · " if progress_pct is not None else ""
    summary = _xml_clean(f"{progress_prefix}{raw_title} af {raw_author} ({fmt.upper()} - {size_str})")

    return f"""  <entry>
    <title>{title}</title>
    <id>urn:ordpresse:book:{md5}</id>
    <author><name>{author}</name></author>
    <updated>{book_date_clean}</updated>
    <summary type="text">{summary}</summary>
    <content type="text">{summary}</content>
    <link rel="http://opds-spec.org/acquisition" href="{dl_href}" type="{mime_type}"/>
    <link rel="http://opds-spec.org/image/thumbnail" href="{cover_href}" type="image/jpeg"/>
    <link rel="http://opds-spec.org/image" href="{cover_href}" type="image/jpeg"/>
  </entry>"""


def generate_opensearch_xml(base_url: str, api_key: Optional[str] = None) -> str:
    """Generate an OpenSearch 1.1 descriptor XML for native OPDS search."""
    template = _xml_clean(_build_search_template_url(base_url, api_key))
    return f"""<?xml version="1.0" encoding="utf-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
  <ShortName>Ordpresse Bibliotek</ShortName>
  <Description>Søg efter bøger på titel, forfatter eller filformat i dit lokale Ordpresse bogarkiv</Description>
  <InputEncoding>UTF-8</InputEncoding>
  <OutputEncoding>UTF-8</OutputEncoding>
  <Url type="application/atom+xml" template="{template}"/>
</OpenSearchDescription>"""


def generate_opds_feed(
    books: list[dict[str, Any]],
    base_url: str,
    api_key: Optional[str] = None,
    *,
    title: str = "Ordpresse Bibliotek",
    subtitle: str = "Personligt bogarkiv til KOReader og CrossPoint",
    feed_id: str = "urn:ordpresse:opds:catalog",
    self_path: str = "/opds",
    page: Optional[int] = None,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
    total_count: Optional[int] = None,
    extra_params: Optional[dict[str, Any]] = None,
    nav_entries: Optional[list[dict[str, Any]]] = None,
    include_articles_link: bool = True,
    feed_kind: str = "acquisition",
    formats_by_key: Optional[dict[tuple[str, str], set[str]]] = None,
) -> str:
    """
    Generate an OPDS 1.2 compliant Atom XML acquisition catalog.
    Supports optional navigation entries, OpenSearch links, cover thumbnails,
    and pagination while preserving full backward compatibility.
    """
    clean_base = base_url.rstrip("/")
    safe_base = _xml_clean(clean_base)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    self_params = dict(extra_params or {})
    if page is not None:
        self_params["page"] = page
        if per_page != OPDS_DEFAULT_PAGE_SIZE:
            self_params["per_page"] = per_page

    self_href = _xml_clean(build_opds_url(clean_base, self_path, self_params or None, api_key))
    start_href = _xml_clean(build_opds_url(clean_base, "/opds", api_key=api_key))
    articles_href = _xml_clean(build_opds_url(clean_base, "/opds/articles", api_key=api_key))
    feed_mime = f"application/atom+xml;profile=opds-catalog;kind={feed_kind}"
    search_links_xml = _render_search_links(clean_base, api_key)

    ns_extra = '\n      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"' if page is not None else ""
    pagination_meta = ""
    pagination_links = ""
    if page is not None:
        resolved_total = len(books) if total_count is None else int(total_count)
        pagination_meta, pagination_links = _render_pagination_links(
            clean_base,
            self_path,
            page,
            per_page,
            resolved_total,
            extra_params,
            api_key,
            feed_kind=feed_kind,
        )

    all_formats = formats_by_key if formats_by_key is not None else compute_formats_by_key(books)

    entries_xml: list[str] = []
    if nav_entries:
        for nav in nav_entries:
            entries_xml.append(_render_nav_entry_xml(nav, now_iso))
    for b in books:
        entries_xml.append(_render_book_entry_xml(b, clean_base, api_key, now_iso, all_formats))

    articles_link_xml = (
        f'\n  <link rel="subsection" href="{articles_href}" '
        'type="application/atom+xml;profile=opds-catalog;kind=acquisition" title="[Avis] Læs Senere (Artikler)"/>'
        if include_articles_link
        else ""
    )
    meta_block = f"\n{pagination_meta}" if pagination_meta else ""
    pg_links_block = f"\n{pagination_links}" if pagination_links else ""
    entries_block = f"\n{chr(10).join(entries_xml)}" if entries_xml else ""

    return f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:dc="http://purl.org/dc/terms/"
      xmlns:opds="http://opds-spec.org/2010/catalog"{ns_extra}>
  <id>{_xml_clean(feed_id)}</id>
  <title>{_xml_clean(title)}</title>
  <subtitle>{_xml_clean(subtitle)}</subtitle>
  <updated>{now_iso}</updated>
  <author>
    <name>Ordpresse</name>
    <uri>{safe_base}</uri>
  </author>{meta_block}
  <link rel="self" href="{self_href}" type="{feed_mime}"/>
  <link rel="start" href="{start_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
{search_links_xml}{pg_links_block}{articles_link_xml}{entries_block}
</feed>"""


def generate_opds_navigation_feed(
    entries: list[dict[str, Any]],
    base_url: str,
    api_key: Optional[str] = None,
    *,
    title: str,
    subtitle: str,
    feed_id: str,
    self_path: str,
    page: Optional[int] = None,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
    total_count: Optional[int] = None,
    extra_params: Optional[dict[str, Any]] = None,
) -> str:
    """Generate an OPDS 1.2 Navigation Feed containing subsection links."""
    return generate_opds_feed(
        [],
        base_url=base_url,
        api_key=api_key,
        title=title,
        subtitle=subtitle,
        feed_id=feed_id,
        self_path=self_path,
        page=page,
        per_page=per_page,
        total_count=len(entries) if total_count is None else total_count,
        extra_params=extra_params,
        nav_entries=entries,
        include_articles_link=False,
        feed_kind="navigation",
    )


def generate_opds_root_feed(
    books: list[dict[str, Any]],
    base_url: str,
    api_key: Optional[str] = None,
    *,
    reading_books: Optional[list[dict[str, Any]]] = None,
    articles_count: int = 0,
    recent_limit: int = OPDS_ROOT_RECENT_LIMIT,
) -> str:
    """
    Generate the smart root OPDS catalog:
    concise navigation folders (Continue reading, Recent, All A-Å, Authors, Letters,
    Formats, Articles) followed by the N most recently added books for 1-tap access.
    """
    clean_base = base_url.rstrip("/")
    total = len(books)
    reading_list = reading_books or []

    author_set = {
        normalize_author_name(str(b.get("author") or ""))
        for b in books
        if str(b.get("author") or "").strip()
    }
    fmt_counts: dict[str, int] = {}
    for b in books:
        fmt = str(b.get("format") or "epub").strip().lower()
        fmt_counts[fmt] = fmt_counts.get(fmt, 0) + 1

    nav_entries: list[dict[str, Any]] = []
    if reading_list:
        nav_entries.append({
            "id": "urn:ordpresse:nav:reading",
            "title": f"[Læser] Fortsæt læsning ({len(reading_list)})",
            "summary": "Bøger i gang på CrossPoint eller KOReader",
            "href": build_opds_url(clean_base, "/opds/reading", api_key=api_key),
            "kind": "acquisition",
        })

    nav_entries.append({
        "id": "urn:ordpresse:nav:recent",
        "title": f"[Ny] Senest tilføjet ({total})",
        "summary": "Alle arkiverede bøger sorteret nyeste først",
        "href": build_opds_url(clean_base, "/opds/recent", api_key=api_key),
        "kind": "acquisition",
    })
    nav_entries.append({
        "id": "urn:ordpresse:nav:all",
        "title": f"[A-Å] Alle bøger A-Å ({total})",
        "summary": "Alle arkiverede bøger sorteret alfabetisk efter titel",
        "href": build_opds_url(clean_base, "/opds/all", api_key=api_key),
        "kind": "acquisition",
    })
    if author_set:
        nav_entries.append({
            "id": "urn:ordpresse:nav:authors",
            "title": f"[Forfatter] Efter forfatter ({len(author_set)})",
            "summary": "Gennemse biblioteket grupperet efter forfatter",
            "href": build_opds_url(clean_base, "/opds/authors", api_key=api_key),
            "kind": "navigation",
        })
    if total > 10:
        nav_entries.append({
            "id": "urn:ordpresse:nav:letters",
            "title": "[Bogstav] Efter forbogstav (A-Å)",
            "summary": "Spring direkte til bogtitler fra A til Å",
            "href": build_opds_url(clean_base, "/opds/letters", api_key=api_key),
            "kind": "navigation",
        })
    if len(fmt_counts) > 1:
        fmt_summary = ", ".join(k.upper() for k in sorted(fmt_counts.keys()))
        nav_entries.append({
            "id": "urn:ordpresse:nav:formats",
            "title": f"[Format] Efter format ({fmt_summary})",
            "summary": "Filtrér arkivet efter filformat",
            "href": build_opds_url(clean_base, "/opds/formats", api_key=api_key),
            "kind": "navigation",
        })

    art_label = "artikel" if articles_count == 1 else "artikler"
    nav_entries.append({
        "id": "urn:ordpresse:nav:articles",
        "title": f"[Avis] Læs Senere ({articles_count} {art_label})",
        "summary": "Gemte web-artikler vasket til E-Ink EPUB",
        "href": build_opds_url(clean_base, "/opds/articles", api_key=api_key),
        "kind": "acquisition",
    })

    all_formats = compute_formats_by_key(books)
    recent_slice = books[: max(0, int(recent_limit))]
    return generate_opds_feed(
        recent_slice,
        base_url=clean_base,
        api_key=api_key,
        title="Ordpresse Bibliotek",
        subtitle=f"{total} bøger i dit personlige bogarkiv til KOReader og CrossPoint",
        feed_id="urn:ordpresse:opds:catalog",
        self_path="/opds",
        nav_entries=nav_entries,
        include_articles_link=False,
        formats_by_key=all_formats,
    )


def generate_articles_opds_feed(
    articles: list[dict[str, Any]],
    base_url: str,
    api_key: Optional[str] = None,
    *,
    page: Optional[int] = None,
    per_page: int = OPDS_DEFAULT_PAGE_SIZE,
    total_count: Optional[int] = None,
) -> str:
    """Generate an OPDS 1.2 Acquisition Feed for Web-to-EPUB 'Læs Senere' articles."""
    clean_base = base_url.rstrip("/")
    safe_base = _xml_clean(clean_base)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    self_params: dict[str, Any] = {}
    if page is not None:
        self_params["page"] = page
        if per_page != OPDS_DEFAULT_PAGE_SIZE:
            self_params["per_page"] = per_page

    self_href = _xml_clean(build_opds_url(clean_base, "/opds/articles", self_params or None, api_key))
    start_href = _xml_clean(build_opds_url(clean_base, "/opds", api_key=api_key))
    search_links_xml = _render_search_links(clean_base, api_key)

    ns_extra = '\n      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"' if page is not None else ""
    pagination_meta = ""
    pagination_links = ""
    if page is not None:
        resolved_total = len(articles) if total_count is None else int(total_count)
        pagination_meta, pagination_links = _render_pagination_links(
            clean_base,
            "/opds/articles",
            page,
            per_page,
            resolved_total,
            None,
            api_key,
            feed_kind="acquisition",
        )

    encoded_key = quote(api_key, safe="") if api_key else ""
    key_qs = f"?api_key={encoded_key}" if encoded_key else ""

    entries_xml = []
    for art in articles:
        raw_md5 = str(art.get("md5", "") or "")
        md5 = _xml_clean(raw_md5)
        title = _xml_clean(art.get("title", "Web-artikel"))
        author = _xml_clean(art.get("author", "Web-artikel"))
        size_str = format_size_human(art.get("size_bytes", 0))
        dl_href = _xml_clean(f"{clean_base}/opds/articles/download/{quote(raw_md5, safe='')}{key_qs}")

        art_date = str(art.get("created_at") or now_iso)
        if not art_date.endswith("Z") and "+" not in art_date:
            art_date += "Z"
        art_date_clean = _xml_clean(art_date)

        status_tag = "[Læst] " if art.get("is_read") else ""
        summary = _xml_clean(f"{status_tag}{art.get('title', '')} af {art.get('author', '')} (EPUB - {size_str})")

        entry = f"""  <entry>
    <title>{_xml_clean(status_tag)}{title}</title>
    <id>urn:ordpresse:article:{md5}</id>
    <author><name>{author}</name></author>
    <updated>{art_date_clean}</updated>
    <summary type="text">{summary}</summary>
    <content type="text">{summary}</content>
    <link rel="http://opds-spec.org/acquisition" href="{dl_href}" type="application/epub+zip"/>
  </entry>"""
        entries_xml.append(entry)

    meta_block = f"\n{pagination_meta}" if pagination_meta else ""
    pg_links_block = f"\n{pagination_links}" if pagination_links else ""
    entries_block = f"\n{chr(10).join(entries_xml)}" if entries_xml else ""

    return f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:dc="http://purl.org/dc/terms/"
      xmlns:opds="http://opds-spec.org/2010/catalog"{ns_extra}>
  <id>urn:ordpresse:opds:articles</id>
  <title>[Avis] Læs Senere (Artikler)</title>
  <subtitle>Gemte web-artikler vasket til E-Ink EPUB via Den Danske Ordpresse</subtitle>
  <updated>{now_iso}</updated>
  <author>
    <name>Ordpresse</name>
    <uri>{safe_base}</uri>
  </author>{meta_block}
  <link rel="self" href="{self_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  <link rel="start" href="{start_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
{search_links_xml}{pg_links_block}{entries_block}
</feed>"""
