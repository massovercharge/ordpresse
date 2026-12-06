"""OPDS 1.2 Catalog and local book archive management for Ordpresse."""

import html
import os
from pathlib import Path
import re
from typing import Any, Optional
from datetime import datetime, timezone
from urllib.parse import quote

from ordpresse.db import Database

DEFAULT_BOOKS_DIR = Path(os.getenv("ORDPRESSE_DATA_DIR", "data")) / "books"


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


_XML_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_AUTHOR_ROLE_RE = re.compile(
    r"\s*\((?:aut|ill|ccp|edt|trl|author|illustrator)\)",
    re.IGNORECASE,
)
_GENERATIONAL_SUFFIXES = {"jr.", "jr", "sr.", "sr", "ii", "iii", "iv"}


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


def generate_opds_feed(
    books: list[dict[str, Any]],
    base_url: str,
    api_key: Optional[str] = None,
) -> str:
    """
    Generate an OPDS 1.2 compliant Atom XML catalog.
    If api_key is provided, all entry acquisition links will carry it,
    allowing zero-prompt one-click downloads in CrossPoint OPDS browser.
    """
    clean_base = base_url.rstrip("/")
    safe_base = _xml_clean(clean_base)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    encoded_key = quote(api_key, safe="") if api_key else ""
    key_qs = f"?api_key={encoded_key}" if encoded_key else ""
    self_href = _xml_clean(f"{clean_base}/opds{key_qs}")
    articles_href = _xml_clean(f"{clean_base}/opds/articles{key_qs}")

    formats_by_key: dict[tuple[str, str], set[str]] = {}
    for b in books:
        key = (
            str(b.get("title") or "").strip().lower(),
            str(b.get("author") or "").strip().lower(),
        )
        fmt_val = str(b.get("format") or "epub").strip().lower()
        formats_by_key.setdefault(key, set()).add(fmt_val)

    entries_xml = []
    for b in books:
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

        _mime_map = {
            "epub": "application/epub+zip",
            "pdf": "application/pdf",
            "cbz": "application/vnd.comicbook+zip",
            "cbr": "application/vnd.comicbook-rar",
        }
        mime_type = _mime_map.get(fmt, "application/octet-stream")

        dl_href = _xml_clean(f"{clean_base}/opds/download/{quote(raw_md5, safe='')}{key_qs}")

        book_date = str(b.get("downloaded_at") or now_iso)
        if not book_date.endswith("Z") and "+" not in book_date:
            book_date += "Z"
        book_date_clean = _xml_clean(book_date)

        summary = _xml_clean(f"{raw_title} af {b.get('author', '')} ({fmt.upper()} - {size_str})")

        entry = f"""  <entry>
    <title>{title}</title>
    <id>urn:ordpresse:book:{md5}</id>
    <author><name>{author}</name></author>
    <updated>{book_date_clean}</updated>
    <summary type="text">{summary}</summary>
    <content type="text">{summary}</content>
    <link rel="http://opds-spec.org/acquisition" href="{dl_href}" type="{mime_type}"/>
  </entry>"""
        entries_xml.append(entry)

    feed_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:dc="http://purl.org/dc/terms/"
      xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>urn:ordpresse:opds:catalog</id>
  <title>Ordpresse Bibliotek</title>
  <subtitle>Personligt bogarkiv til KOReader og CrossPoint</subtitle>
  <updated>{now_iso}</updated>
  <author>
    <name>Ordpresse</name>
    <uri>{safe_base}</uri>
  </author>
  <link rel="self" href="{self_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  <link rel="start" href="{self_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  <link rel="subsection" href="{articles_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition" title="[Avis] Læs Senere (Artikler)"/>
{chr(10).join(entries_xml)}
</feed>"""
    return feed_xml


def generate_articles_opds_feed(
    articles: list[dict[str, Any]],
    base_url: str,
    api_key: Optional[str] = None,
) -> str:
    """Generate an OPDS 1.2 Acquisition Feed for Web-to-EPUB 'Læs Senere' articles."""
    clean_base = base_url.rstrip("/")
    safe_base = _xml_clean(clean_base)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    encoded_key = quote(api_key, safe="") if api_key else ""
    key_qs = f"?api_key={encoded_key}" if encoded_key else ""
    self_href = _xml_clean(f"{clean_base}/opds/articles{key_qs}")
    start_href = _xml_clean(f"{clean_base}/opds{key_qs}")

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

    feed_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:dc="http://purl.org/dc/terms/"
      xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>urn:ordpresse:opds:articles</id>
  <title>[Avis] Læs Senere (Artikler)</title>
  <subtitle>Gemte web-artikler vasket til E-Ink EPUB via Den Danske Ordpresse</subtitle>
  <updated>{now_iso}</updated>
  <author>
    <name>Ordpresse</name>
    <uri>{safe_base}</uri>
  </author>
  <link rel="self" href="{self_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
  <link rel="start" href="{start_href}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>
{chr(10).join(entries_xml)}
</feed>"""
    return feed_xml
