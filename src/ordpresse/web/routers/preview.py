"""Router for dictionary lookup preview (Canonical 3-Layer E-Ink display)."""

import html as html_lib
import logging
import re
from typing import Optional
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from ordpresse.config import OUTPUT_DIR
from ordpresse.db import Database
from ordpresse.formatter import normalize_pos, render_canonical_html
from ordpresse.models import CanonicalEntry, SenseItem
from ordpresse.orthography import synthesize_compound_entry
from ordpresse.scrapers import HistoricalScraper
from ordpresse.sources.nordic_1800s import get_nordic_1800s_entry

logger = logging.getLogger(__name__)

router = APIRouter()

_DANGEROUS_TAGS = {
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "form",
    "input",
    "button",
    "textarea",
    "svg",
    "math",
    "link",
    "meta",
    "base",
}
_DANGEROUS_STYLE_RE = re.compile(r"(expression\s*\(|url\s*\(|javascript:|vbscript:|-moz-binding)", re.IGNORECASE)


def sanitize_dictionary_html(raw_html: str) -> str:
    """Strip executable tags, event handlers, and unsafe URI schemes from dictionary HTML."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup.find_all(_DANGEROUS_TAGS):
        tag.decompose()
    for tag in soup.find_all(True):
        attrs = dict(tag.attrs)
        for attr_name, attr_val in attrs.items():
            lower_attr = attr_name.lower()
            if lower_attr.startswith("on"):
                del tag.attrs[attr_name]
                continue
            if lower_attr in ("href", "src", "action", "formaction", "xlink:href"):
                val_str = " ".join(attr_val) if isinstance(attr_val, list) else str(attr_val)
                scheme = (urlsplit(val_str.strip()).scheme or "").lower()
                if scheme not in ("http", "https"):
                    del tag.attrs[attr_name]
                continue
            if lower_attr == "style":
                val_str = " ".join(attr_val) if isinstance(attr_val, list) else str(attr_val)
                if _DANGEROUS_STYLE_RE.search(val_str):
                    del tag.attrs[attr_name]
    return str(soup)


@router.get("/api/preview")
def preview_lookup(request: Request, q: str, format: Optional[str] = None):
    """Preview a dictionary lookup, returning rendered canonical E-Ink HTML."""
    word = q.strip().lower()
    if not word:
        raise HTTPException(status_code=400, detail="Mangler søgeord 'q'")

    # 1. First, check the most recently compiled StarDict binary in OUTPUT_DIR
    ifo_candidates = sorted(
        list(OUTPUT_DIR.glob("build_*/ordpresse.ifo")) + list(OUTPUT_DIR.glob("ordpresse.ifo")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for ifo in ifo_candidates:
        try:
            from ordpresse.stardict_reader import StarDictReader
            reader = StarDictReader(ifo)
            entry = reader.lookup_entry(word)
            if entry:
                hw, html = entry
                html = sanitize_dictionary_html(html)
                if format == "html":
                    return HTMLResponse(content=html)
                resolution = f"Bøjningsopslag: {q} → {hw}" if q.strip().lower() != hw.strip().lower() else f"Direkte opslag: {hw}"
                return {
                    "word": q,
                    "headword": hw,
                    "found": True,
                    "html": html,
                    "source": "stardict_binary",
                    "resolution": resolution,
                }
        except Exception as e:
            logger.debug(f"Reader failed on {ifo}: {e}")

    # 2. Fallback to curated Nordic 1800s vocabulary (35+ Moberg and 19th c. terms)
    nordic = get_nordic_1800s_entry(word)
    if nordic:
        html = sanitize_dictionary_html(render_canonical_html(nordic))
        if format == "html":
            return HTMLResponse(content=html)
        resolution = f"Bøjningsopslag: {q} → {nordic.headword}" if q.strip().lower() != nordic.headword.strip().lower() else f"Direkte opslag: {nordic.headword}"
        return {
            "word": q,
            "headword": nordic.headword,
            "found": True,
            "html": html,
            "source": "nordic_1800s",
            "resolution": resolution,
        }

    # 3. Fallback to Modern COR-SEM in Database
    with Database() as db:
        if db.datasets_path.exists():
            cor_defs = db.lookup_cor_lemma_definitions(word)
            if cor_defs:
                lemma = cor_defs[0]["lemma"].lower()
                poses = []
                for d in cor_defs:
                    p = normalize_pos(d.get("pos", ""))
                    if p and p not in poses:
                        poses.append(p)
                pos_display = " / ".join(poses) if poses else normalize_pos(cor_defs[0].get("pos", ""))

                modern_senses = [
                    SenseItem(
                        definition=f"({normalize_pos(d.get('pos', ''))}) {d['definition']}" if len(poses) > 1 and d.get("pos") else d["definition"],
                        quote=d.get("examples").split("|")[0].strip() if d.get("examples") else None,
                        source_tag="COR-SEM",
                    )
                    for d in cor_defs[:4]
                ]
                cor_infs = db.lookup_cor_inflections(lemma, poses[0] if len(poses) == 1 else None)
                canonical = CanonicalEntry(
                    headword=lemma,
                    pos=pos_display,
                    inflections=set(cor_infs + [word]),
                    summary_hook="",
                    modern_senses=modern_senses,
                    sources_used=["COR-SEM"],
                )
                html = sanitize_dictionary_html(render_canonical_html(canonical))
                if format == "html":
                    return HTMLResponse(content=html)
                resolution = f"Bøjningsopslag: {q} → {lemma}" if q.strip().lower() != lemma.strip().lower() else f"Direkte opslag: {lemma}"
                return {
                    "word": q,
                    "headword": lemma,
                    "found": True,
                    "html": html,
                    "source": "cor_sem",
                    "resolution": resolution,
                }

        # 4. Fallback to morphological compound synthesis (dernedefra, uefterrettelig)
        synth = synthesize_compound_entry(word, db)
        if synth:
            html = sanitize_dictionary_html(render_canonical_html(synth))
            if format == "html":
                return HTMLResponse(content=html)
            resolution = f"Morfologisk opslag: {q} → {synth.headword}" if q.strip().lower() != synth.headword.strip().lower() else f"Direkte opslag: {synth.headword}"
            return {
                "word": q,
                "headword": synth.headword,
                "found": True,
                "html": html,
                "source": "morphology",
                "resolution": resolution,
            }

        # 5. Fallback to Scraper
        scraper = HistoricalScraper(db)
        res = scraper.fetch_word_definition(word, allow_remote=True)
        if res:
            html = sanitize_dictionary_html(res["html_content"])
            if format == "html":
                return HTMLResponse(content=html)
            resolution = f"Opslag ({res.get('source', 'ODS')}): {res['headword']}"
            return {
                "word": q,
                "headword": res["headword"],
                "found": True,
                "html": html,
                "source": res.get("source", "scraper"),
                "resolution": resolution,
            }

    safe_q = html_lib.escape(q, quote=True)
    fallback_html = f"<div style='color:#666;font-style:italic;'>Ingen definition fundet for »{safe_q}«.</div>"
    if format == "html":
        return HTMLResponse(content=fallback_html)
    return {
        "word": q,
        "headword": word,
        "found": False,
        "html": fallback_html,
        "source": "none",
        "resolution": f"Ingen match fundet for »{q}«",
    }

