"""SQLite repository helpers for the Opdag book discovery engine."""

from __future__ import annotations

from datetime import datetime, timezone
from difflib import SequenceMatcher
import json
import math
import os
import re
import sqlite3
from typing import Any, Optional
import unicodedata

from ordpresse.db import Database


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


GOODREADS_RATING_MISS_TTL_DAYS = 7
GOODREADS_RATING_HIT_TTL_DAYS = 30


def sanitize_goodreads_rating(val: Any) -> Optional[float]:
    """Return a finite rating strictly within (0.0, 5.0], rounded to 2 decimals, or None."""
    if isinstance(val, bool) or val is None:
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval) or fval <= 0.0 or fval > 5.0:
        return None
    return round(fval, 2)


def is_goodreads_rating_check_fresh(checked_at: str, *, has_rating: bool) -> bool:
    """Return True if the last Goodreads rating lookup timestamp is still within TTL."""
    raw = str(checked_at or "").strip()
    if not raw:
        return False
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    age_days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
    ttl = GOODREADS_RATING_HIT_TTL_DAYS if has_rating else GOODREADS_RATING_MISS_TTL_DAYS
    return age_days < ttl


def build_goodreads_url(goodreads_id: str) -> str:
    """Return canonical public Goodreads book URL iff goodreads_id is strictly numeric."""
    gid = str(goodreads_id or "").strip()
    if gid and gid.isdigit():
        return f"https://www.goodreads.com/book/show/{gid}"
    return ""


def normalize_author_key(author: str) -> str:
    raw = re.sub(r"\s+", " ", (author or "").strip().lower())
    raw = re.sub(r"[^a-z0-9æøåäöü ]+", " ", raw)
    return re.sub(r"\s+", " ", raw).strip()


_LEADING_ARTICLES_RE = re.compile(
    r"^(?:the|a|an|en|et|den|det|de|la|le|les|el|los|las|der|die|das)\s+",
    re.IGNORECASE,
)


def _strip_diacritics_keep_danish(text: str) -> str:
    out_chars: list[str] = []
    for ch in (text or "").lower():
        if ch in ("æ", "ø", "å"):
            out_chars.append(ch)
        else:
            decomp = unicodedata.normalize("NFKD", ch)
            out_chars.append("".join(c for c in decomp if not unicodedata.combining(c)))
    return "".join(out_chars)


_GENERIC_SUBTITLE_RE = re.compile(
    r"^(?:(?:a\s+)?(?:novel|thriller|memoir|biography|history|story|tale|romance|mystery|fantasy|sci\s*fi|roman|novelle|fortaelling|spændingsroman|krimi|annotated|illustrated|unabridged|revised|anniversary|special|deluxe|expanded|collectors?|complete|edition|book\s*(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b|vol(?:ume)?\.?\s*\d+|bind\s*\d+|del\s*\d+|part\s*\d+)|(?:18|19|20)\d{2}(?:\s+edition)?|\d+(?:st|nd|rd|th)\s+edition)(?:\s+.*)?$",
    re.IGNORECASE,
)


def _fold_text(value: str) -> str:
    s = (value or "").lower()
    s = s.replace("æ", "ae").replace("ø", "o").replace("å", "a").replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _split_title_subtitle(title: str) -> tuple[str, str]:
    """Strip parenthetical/bracket tags and split into (main_title, subtitle)."""
    raw = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(title or "").strip())
    parts = re.split(r"\s*(?::|\s[—–-]\s)\s*", raw, maxsplit=1)
    main = parts[0].strip() if parts else ""
    sub = parts[1].strip() if len(parts) > 1 else ""
    return main, sub


def _has_distinct_subtitle(subtitle: str) -> bool:
    folded = _fold_text(subtitle)
    if not folded:
        return False
    return _GENERIC_SUBTITLE_RE.match(folded) is None


def canonical_title_variants(title: str) -> list[str]:
    raw = (title or "").strip()
    if not raw:
        return []
    parts = [raw]
    if " / " in raw:
        parts.extend(p.strip() for p in raw.split(" / ") if p.strip())
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        cleaned = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", p)
        if ":" in cleaned:
            main, sub = cleaned.split(":", 1)
            s = f"{main.strip()} {sub.strip()}" if _has_distinct_subtitle(sub.strip()) else main.strip()
        else:
            s = cleaned
        s = _strip_diacritics_keep_danish(s)
        s = re.sub(r"[^a-z0-9æøå]+", " ", s).strip()
        s = _LEADING_ARTICLES_RE.sub("", s).strip()
        if len(s) >= 2 and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def canonical_author_lastname(author: str) -> str:
    norm = _strip_diacritics_keep_danish(author)
    norm = re.sub(r"[^a-z0-9æøå]+", " ", norm).strip()
    tokens = [t for t in norm.split() if len(t) > 1]
    if not tokens:
        return ""
    particles = {"de", "del", "della", "da", "di", "van", "von", "af", "av", "y"}
    for idx, tok in enumerate(tokens):
        if idx >= 2 and tok in particles:
            return tokens[idx - 1]
    return tokens[-1]


def canonical_work_keys(title: str, author: str = "") -> set[str]:
    variants = canonical_title_variants(title)
    if not variants:
        return set()
    last = canonical_author_lastname(author)
    keys: set[str] = set()
    for v in variants:
        if last:
            keys.add(f"{v}::{last}")
        else:
            keys.add(v)
    return keys


def normalize_lang_code(raw: str) -> str:
    s = (raw or "").strip().lower()
    mapping = {
        "da": "da",
        "dan": "da",
        "danish": "da",
        "dansk": "da",
        "en": "en",
        "eng": "en",
        "english": "en",
        "engelsk": "en",
        "no": "no",
        "nb": "no",
        "nn": "no",
        "nor": "no",
        "norwegian": "no",
        "norsk": "no",
        "sv": "sv",
        "swe": "sv",
        "swedish": "sv",
        "svensk": "sv",
        "de": "de",
        "deu": "de",
        "ger": "de",
        "german": "de",
        "tysk": "de",
        "fr": "fr",
        "fra": "fr",
        "fre": "fr",
        "french": "fr",
        "es": "es",
        "spa": "es",
        "spanish": "es",
    }
    return mapping.get(s, s[:8] if s else "")


def _parse_json_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except (json.JSONDecodeError, TypeError):
        pass
    return []


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, dict):
            return parsed
    except (json.JSONDecodeError, TypeError):
        pass
    return {}


DEFAULT_PREFERRED_LANGUAGES = ["da", "en"]
SUPPORTED_DISCOVERY_LANGUAGES = ["da", "en", "no", "sv", "de", "fr", "es"]
LANGUAGE_LABELS_DA = {
    "da": "dansk",
    "en": "engelsk",
    "no": "norsk",
    "sv": "svensk",
    "de": "tysk",
    "fr": "fransk",
    "es": "spansk",
}

_EN_GUARD_RE = re.compile(r"\b(?:the|of|and|with|from|into|that|this)\b", re.IGNORECASE)
_DA_STOPWORDS = frozenset({
    "og", "det", "den", "til", "fra", "på", "af", "som", "med",
    "om", "en", "et", "ikke", "ved", "over", "under",
})
_ES_PHRASE_RE = re.compile(
    r"\b(?:en el|de los|de las|en la|por el|para el|el amor|la tierra|la mano|la reina|los herederos|esclava de la|catedral del)\b",
    re.IGNORECASE,
)
_ES_ARTICLE_RE = re.compile(r"^(?:los|las|la|el)\s+", re.IGNORECASE)
_ES_WORDS = frozenset({
    "de", "del", "y", "en", "con", "por", "para", "una", "guerra", "amor",
    "tierra", "reina", "mano", "descalza", "libertad", "esclava", "catedral",
    "medico", "médico", "herederos", "fatima", "fátima",
})
_FR_PHRASE_RE = re.compile(
    r"\b(?:de la|au centre|du monde|des mers|des terres|dans le|dans la|sur la|notre dame|cinq semaines|en ballon|à la)\b",
    re.IGNORECASE,
)
_FR_WORDS = frozenset({
    "le", "la", "les", "au", "des", "une", "dans", "avec", "sur",
    "cinq", "semaines", "terre", "lune", "ballon", "voyage", "centre", "treize",
})
_IT_PHRASE_RE = re.compile(r"\b(?:cattedrale|della|delle|degli|nella|nel)\b", re.IGNORECASE)
_IT_WORDS = frozenset({"cattedrale", "mare", "della", "delle", "degli", "nella", "nel", "il", "lo", "gli", "di"})
_DE_ARTICLE_RE = re.compile(r"^(?:der|die|das)\s+", re.IGNORECASE)
_DE_WORDS = frozenset({
    "der", "die", "das", "und", "ein", "eine", "von", "für", "über",
    "nicht", "prozess", "verwandlung", "geschichte", "buch", "welt",
    "leben", "liebe", "zeit", "stadt", "krieg", "tod",
})
_DE_STRONG_WORDS = _DE_WORDS - {"der", "die"}
_SV_WORDS = frozenset({"och", "att", "från", "är", "inte", "för", "historia", "svenska"})
_EN_STRONG_WORDS = frozenset({
    "the", "of", "and", "with", "from", "into", "that", "this",
    "his", "her", "their", "about", "through", "between", "without", "against",
    "journey", "chronicles", "history", "story", "world", "earth", "sea",
    "king", "queen", "man", "women", "house", "last", "great", "little", "new", "old",
})


def normalize_preferred_languages(items: list[str] | None) -> list[str]:
    """Normalize a list of preferred reading languages against SUPPORTED_DISCOVERY_LANGUAGES."""
    out: list[str] = []
    seen: set[str] = set()
    for it in items or []:
        norm = normalize_lang_code(str(it or ""))
        if norm in SUPPORTED_DISCOVERY_LANGUAGES and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out or list(DEFAULT_PREFERRED_LANGUAGES)


def validate_preferred_languages_input(items: list[str]) -> list[str]:
    """Strictly validate user-supplied preferred_languages, rejecting empty/unsupported values."""
    out: list[str] = []
    seen: set[str] = set()
    for it in items or []:
        norm = normalize_lang_code(str(it or ""))
        if norm in SUPPORTED_DISCOVERY_LANGUAGES and norm not in seen:
            seen.add(norm)
            out.append(norm)
    if not out:
        raise ValueError("Vælg mindst ét understøttet læsesprog.")
    return out


def detect_title_language_hint(title: str) -> str:
    """Strict, low-false-positive title language hint for filtering foreign editions."""
    clean = (title or "").strip()
    if len(clean) < 4:
        return ""
    low = clean.lower()
    tokens = re.findall(r"[a-zæøåäöüàáâãçéèêëíìîïñóòôõúùûýß]+", low)
    if not tokens:
        return ""
    tok_set = set(tokens)
    has_en_guard = bool(_EN_GUARD_RE.search(low))

    # 1. Danish
    if not has_en_guard and (
        any(ch in low for ch in ("æ", "ø", "å")) or len(tok_set & _DA_STOPWORDS) >= 2
    ):
        return "da"

    # 2. Spanish (checked BEFORE French so 'Los herederos de la tierra' classifies as 'es')
    if any(ch in low for ch in ("¡", "¿")) or (not has_en_guard and "ñ" in low):
        return "es"
    if not has_en_guard and (
        bool(_ES_PHRASE_RE.search(low))
        or (bool(_ES_ARTICLE_RE.match(low)) and len(tok_set & _ES_WORDS) >= 1)
    ):
        return "es"

    # 3. Italian
    if not has_en_guard and ("cattedrale" in tok_set or (bool(_IT_PHRASE_RE.search(low)) and len(tok_set & _IT_WORDS) >= 2)):
        return "it"

    # 4. French
    if not has_en_guard and ("quatrevingt" in low or any(ch in low for ch in ("ç", "œ"))):
        return "fr"
    if not has_en_guard and (
        "à" in low
        or bool(_FR_PHRASE_RE.search(low))
        or len(tok_set & _FR_WORDS) >= 2
    ):
        return "fr"

    # 5. German
    if not has_en_guard and "ß" in low:
        return "de"
    if not has_en_guard and (
        (bool(_DE_ARTICLE_RE.match(low)) and len(tok_set & _DE_STRONG_WORDS) >= 1)
        or (len(tok_set & _DE_WORDS) >= 2 and len(tok_set & _DE_STRONG_WORDS) >= 1)
    ):
        return "de"

    # 6. Swedish
    if not has_en_guard and (
        "svenska" in tok_set
        or (any(ch in low for ch in ("ä", "ö")) and len(tok_set & _SV_WORDS) >= 1)
        or len(tok_set & _SV_WORDS) >= 2
    ):
        return "sv"

    # 7. English fallback (for Danish-only or non-English-only users)
    if has_en_guard and (len(tok_set & _EN_STRONG_WORDS) >= 2 or (re.match(r"^the\s+", low) and len(tokens) >= 2)):
        return "en"
    if (
        not any(ch in low for ch in ("æ", "ø", "å", "ä", "ö", "ü", "ß", "ñ", "ç", "à"))
        and len(tok_set & _EN_STRONG_WORDS) >= 2
    ):
        return "en"

    return ""


def is_candidate_language_allowed(cand: dict[str, Any], allowed_langs: set[str]) -> bool:
    """Return False if a candidate's explicit language or title language hint falls outside allowed_langs."""
    if not allowed_langs:
        return True
    explicit = normalize_lang_code(str(cand.get("language") or ""))
    if explicit and explicit not in allowed_langs:
        return False
    title_hint = detect_title_language_hint(str(cand.get("title") or ""))
    if title_hint and title_hint not in allowed_langs:
        return False
    return True


def matches_explicit_language_filter(cand: dict[str, Any], lang_filter: str) -> bool:
    """Match a candidate against an explicit single-language filter (e.g. 'da' or 'en')."""
    target = normalize_lang_code(lang_filter)
    if not target:
        return True
    explicit = normalize_lang_code(str(cand.get("language") or ""))
    title_hint = detect_title_language_hint(str(cand.get("title") or ""))
    if title_hint and title_hint != target:
        return False
    if explicit:
        return explicit == target
    return title_hint == target


def _clean_string_list(items: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for it in items or []:
        val = str(it).strip()
        if not val:
            continue
        low = val.lower()
        if low not in seen:
            seen.add(low)
            out.append(val)
    return out


# ---------------------------------------------------------------------
# Discovery Config
# ---------------------------------------------------------------------


def get_discovery_config(db: Database, *, include_secrets: bool = True) -> dict[str, Any]:
    row = db.cache_conn.execute("SELECT * FROM discovery_config WHERE id = 1").fetchone()
    db_base = str(row["llm_api_base_url"]).strip() if row else ""
    db_key = str(row["llm_api_key"]).strip() if row else ""
    db_model = str(row["llm_model"]).strip() if row else ""
    db_hc = str(row["hardcover_api_token"]).strip() if row else ""
    llm_disabled = bool(row["llm_disabled"]) if (row and "llm_disabled" in row.keys()) else False
    hardcover_disabled = bool(row["hardcover_disabled"]) if (row and "hardcover_disabled" in row.keys()) else False
    time_decay = bool(row["enable_time_decay_beta"]) if row else False
    blocked_authors = _parse_json_list(row["blocked_authors_json"]) if row else []
    blocked_genres = _parse_json_list(row["blocked_genres_json"]) if row else []
    if row and "preferred_languages_json" in row.keys():
        preferred_languages = normalize_preferred_languages(_parse_json_list(row["preferred_languages_json"]))
    else:
        preferred_languages = list(DEFAULT_PREFERRED_LANGUAGES)
    valid_feeds = ("for_you", "tbr", "hunt")
    if row and "auto_fetch_enabled" in row.keys():
        af_enabled = bool(row["auto_fetch_enabled"])
    else:
        af_enabled = False
    if row and "auto_fetch_min_score" in row.keys():
        af_min_score = float(row["auto_fetch_min_score"] or 85.0)
    else:
        af_min_score = 85.0
    if row and "auto_fetch_max_per_run" in row.keys():
        af_max_per_run = max(1, min(10, int(row["auto_fetch_max_per_run"] or 2)))
    else:
        af_max_per_run = 2
    if row and "auto_fetch_feeds_json" in row.keys():
        raw_feeds = _parse_json_list(row["auto_fetch_feeds_json"])
        af_feeds = [f for f in raw_feeds if f in valid_feeds]
    else:
        af_feeds = list(valid_feeds)
    if row and "auto_fetch_format" in row.keys():
        raw_fmt = str(row["auto_fetch_format"] or "epub").strip().lower()
        af_format = raw_fmt if raw_fmt in ("epub", "epub_or_pdf") else "epub"
    else:
        af_format = "epub"
    updated_at = str(row["updated_at"]) if row else ""

    env_base = os.getenv("ORDPRESSE_LLM_BASE_URL", "").strip()
    env_key = (os.getenv("ORDPRESSE_LLM_API_KEY", "") or os.getenv("OPENAI_API_KEY", "")).strip()
    env_model = os.getenv("ORDPRESSE_LLM_MODEL", "").strip()
    env_hc = os.getenv("HARDCOVER_API_TOKEN", "").strip()

    eff_base = db_base or env_base or "https://api.openai.com/v1"
    if llm_disabled:
        eff_key = ""
        llm_key_source = "disabled"
    elif db_key:
        eff_key = db_key
        llm_key_source = "db"
    elif env_key:
        eff_key = env_key
        llm_key_source = "env"
    else:
        eff_key = ""
        llm_key_source = "none"

    eff_model = db_model or env_model or "gpt-4o-mini"
    if hardcover_disabled:
        eff_hc = ""
        hc_source = "disabled"
    elif db_hc:
        eff_hc = db_hc
        hc_source = "db"
    elif env_hc:
        eff_hc = env_hc
        hc_source = "env"
    else:
        eff_hc = ""
        hc_source = "none"

    cfg: dict[str, Any] = {
        "llm_api_base_url": eff_base,
        "llm_model": eff_model,
        "llm_configured": bool(eff_key),
        "llm_disabled": llm_disabled,
        "llm_key_source": llm_key_source,
        "hardcover_configured": bool(eff_hc),
        "hardcover_disabled": hardcover_disabled,
        "hardcover_token_source": hc_source,
        "enable_time_decay_beta": time_decay,
        "blocked_authors": blocked_authors,
        "blocked_genres": blocked_genres,
        "preferred_languages": preferred_languages,
        "auto_fetch_enabled": af_enabled,
        "auto_fetch_min_score": af_min_score,
        "auto_fetch_max_per_run": af_max_per_run,
        "auto_fetch_feeds": af_feeds,
        "auto_fetch_format": af_format,
        "updated_at": updated_at,
    }
    if include_secrets:
        cfg["llm_api_key"] = eff_key
        cfg["hardcover_api_token"] = eff_hc
    else:
        cfg["llm_api_key_masked"] = (
            f"{eff_key[:4]}...{eff_key[-4:]}" if len(eff_key) > 10 else ("***" if eff_key else "")
        )
        cfg["hardcover_token_masked"] = (
            f"{eff_hc[:4]}...{eff_hc[-4:]}" if len(eff_hc) > 10 else ("***" if eff_hc else "")
        )
    return cfg


def save_discovery_config(db: Database, **fields: Any) -> dict[str, Any]:
    now = utc_now_iso()
    with db._write_lock:
        existing = db.cache_conn.execute("SELECT * FROM discovery_config WHERE id = 1").fetchone()
        base_url = str(existing["llm_api_base_url"]) if existing else "https://api.openai.com/v1"
        api_key = str(existing["llm_api_key"]) if existing else ""
        model = str(existing["llm_model"]) if existing else "gpt-4o-mini"
        hc_token = str(existing["hardcover_api_token"]) if existing else ""
        llm_disabled = int(existing["llm_disabled"]) if (existing and "llm_disabled" in existing.keys()) else 0
        hardcover_disabled = int(existing["hardcover_disabled"]) if (existing and "hardcover_disabled" in existing.keys()) else 0
        time_decay = int(existing["enable_time_decay_beta"]) if existing else 0
        blocked_authors = _parse_json_list(existing["blocked_authors_json"]) if existing else []
        blocked_genres = _parse_json_list(existing["blocked_genres_json"]) if existing else []
        if existing and "preferred_languages_json" in existing.keys():
            preferred_languages = normalize_preferred_languages(_parse_json_list(existing["preferred_languages_json"]))
        else:
            preferred_languages = list(DEFAULT_PREFERRED_LANGUAGES)
        prev_preferred_langs = list(preferred_languages)
        valid_feeds = ("for_you", "tbr", "hunt")
        af_enabled = int(existing["auto_fetch_enabled"]) if (existing and "auto_fetch_enabled" in existing.keys()) else 0
        af_min_score = float(existing["auto_fetch_min_score"] or 85.0) if (existing and "auto_fetch_min_score" in existing.keys()) else 85.0
        af_max_per_run = max(1, min(10, int(existing["auto_fetch_max_per_run"] or 2))) if (existing and "auto_fetch_max_per_run" in existing.keys()) else 2
        if existing and "auto_fetch_feeds_json" in existing.keys():
            af_feeds = [f for f in _parse_json_list(existing["auto_fetch_feeds_json"]) if f in valid_feeds]
        else:
            af_feeds = list(valid_feeds)
        af_format = str(existing["auto_fetch_format"] or "epub").strip().lower() if (existing and "auto_fetch_format" in existing.keys()) else "epub"
        if af_format not in ("epub", "epub_or_pdf"):
            af_format = "epub"

        if "llm_api_base_url" in fields and fields["llm_api_base_url"] is not None:
            base_url = str(fields["llm_api_base_url"]).strip() or "https://api.openai.com/v1"
        if "llm_api_key" in fields and fields["llm_api_key"] is not None:
            api_key = str(fields["llm_api_key"]).strip()
            if api_key:
                llm_disabled = 0
        if "llm_disabled" in fields and fields["llm_disabled"] is not None:
            llm_disabled = 1 if fields["llm_disabled"] else 0
        if "llm_model" in fields and fields["llm_model"] is not None:
            model = str(fields["llm_model"]).strip() or "gpt-4o-mini"
        if "hardcover_api_token" in fields and fields["hardcover_api_token"] is not None:
            hc_token = str(fields["hardcover_api_token"]).strip()
            if hc_token:
                hardcover_disabled = 0
        if "hardcover_disabled" in fields and fields["hardcover_disabled"] is not None:
            hardcover_disabled = 1 if fields["hardcover_disabled"] else 0
        if "enable_time_decay_beta" in fields and fields["enable_time_decay_beta"] is not None:
            time_decay = 1 if fields["enable_time_decay_beta"] else 0
        if "blocked_authors" in fields and fields["blocked_authors"] is not None:
            blocked_authors = _clean_string_list(fields["blocked_authors"])
        if "blocked_genres" in fields and fields["blocked_genres"] is not None:
            blocked_genres = _clean_string_list(fields["blocked_genres"])
        if "preferred_languages" in fields and fields["preferred_languages"] is not None:
            preferred_languages = normalize_preferred_languages(fields["preferred_languages"])
        if "auto_fetch_enabled" in fields and fields["auto_fetch_enabled"] is not None:
            af_enabled = 1 if fields["auto_fetch_enabled"] else 0
        if "auto_fetch_min_score" in fields and fields["auto_fetch_min_score"] is not None:
            af_min_score = max(50.0, min(100.0, float(fields["auto_fetch_min_score"])))
        if "auto_fetch_max_per_run" in fields and fields["auto_fetch_max_per_run"] is not None:
            af_max_per_run = max(1, min(10, int(fields["auto_fetch_max_per_run"])))
        if "auto_fetch_feeds" in fields and fields["auto_fetch_feeds"] is not None:
            af_feeds = [f for f in _clean_string_list(fields["auto_fetch_feeds"]) if f in valid_feeds]
        if "auto_fetch_format" in fields and fields["auto_fetch_format"] is not None:
            cand_fmt = str(fields["auto_fetch_format"]).strip().lower()
            if cand_fmt in ("epub", "epub_or_pdf"):
                af_format = cand_fmt

        with db.cache_conn:
            db.cache_conn.execute(
                """
                INSERT INTO discovery_config (
                    id, llm_api_base_url, llm_api_key, llm_model, hardcover_api_token,
                    llm_disabled, hardcover_disabled, enable_time_decay_beta,
                    blocked_authors_json, blocked_genres_json, preferred_languages_json,
                    auto_fetch_enabled, auto_fetch_min_score, auto_fetch_max_per_run,
                    auto_fetch_feeds_json, auto_fetch_format, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    llm_api_base_url = excluded.llm_api_base_url,
                    llm_api_key = excluded.llm_api_key,
                    llm_model = excluded.llm_model,
                    hardcover_api_token = excluded.hardcover_api_token,
                    llm_disabled = excluded.llm_disabled,
                    hardcover_disabled = excluded.hardcover_disabled,
                    enable_time_decay_beta = excluded.enable_time_decay_beta,
                    blocked_authors_json = excluded.blocked_authors_json,
                    blocked_genres_json = excluded.blocked_genres_json,
                    preferred_languages_json = excluded.preferred_languages_json,
                    auto_fetch_enabled = excluded.auto_fetch_enabled,
                    auto_fetch_min_score = excluded.auto_fetch_min_score,
                    auto_fetch_max_per_run = excluded.auto_fetch_max_per_run,
                    auto_fetch_feeds_json = excluded.auto_fetch_feeds_json,
                    auto_fetch_format = excluded.auto_fetch_format,
                    updated_at = excluded.updated_at
                """,
                (
                    base_url,
                    api_key,
                    model,
                    hc_token,
                    llm_disabled,
                    hardcover_disabled,
                    time_decay,
                    json.dumps(blocked_authors, ensure_ascii=False),
                    json.dumps(blocked_genres, ensure_ascii=False),
                    json.dumps(preferred_languages, ensure_ascii=False),
                    af_enabled,
                    af_min_score,
                    af_max_per_run,
                    json.dumps(af_feeds, ensure_ascii=False),
                    af_format,
                    now,
                ),
            )
            if set(preferred_languages) - set(prev_preferred_langs):
                prev_set = set(prev_preferred_langs)
                new_set = set(preferred_languages)
                low_rows = db.cache_conn.execute(
                    "SELECT id, title, language, raw_context_json FROM book_candidates WHERE raw_context_json LIKE '%low_score_excluded_at%'"
                ).fetchall()
                for lr in low_rows:
                    cand_stub = {"title": str(lr["title"] or ""), "language": str(lr["language"] or "")}
                    if is_candidate_language_allowed(cand_stub, prev_set) or not is_candidate_language_allowed(cand_stub, new_set):
                        continue
                    ctx = _parse_json_dict(lr["raw_context_json"])
                    if "low_score_excluded_at" in ctx:
                        ctx.pop("low_score_excluded_at", None)
                        db.cache_conn.execute(
                            "UPDATE book_candidates SET raw_context_json = ?, updated_at = ? WHERE id = ?",
                            (json.dumps(ctx, ensure_ascii=False), now, int(lr["id"])),
                        )
    return get_discovery_config(db, include_secrets=True)


# ---------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------


def _signal_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "signal_key": str(row["signal_key"]),
        "goodreads_id": str(row["goodreads_id"] or ""),
        "title": str(row["title"] or ""),
        "author": str(row["author"] or ""),
        "normalized_key": str(row["normalized_key"] or ""),
        "signal_type": str(row["signal_type"]),
        "weight": float(row["weight"] or 0.0),
        "rating": int(row["rating"] or 0),
        "review_text": str(row["review_text"] or ""),
        "source": str(row["source"] or ""),
        "dnf_overridden": bool(row["dnf_overridden"]),
        "progress_pct": float(row["progress_pct"] or 0.0),
        "signal_date": str(row["signal_date"] or ""),
        "candidate_id": row["candidate_id"],
        "updated_at": str(row["updated_at"] or ""),
    }


def upsert_signal(
    db: Database,
    *,
    signal_key: str,
    title: str,
    author: str = "",
    goodreads_id: str = "",
    signal_type: str,
    weight: float = 1.0,
    rating: int = 0,
    review_text: str = "",
    source: str = "",
    progress_pct: float = 0.0,
    signal_date: str = "",
    candidate_id: Optional[int] = None,
    dnf_overridden: Optional[bool] = None,
    updated_at: Optional[str] = None,
) -> dict[str, Any]:
    norm_key = db.normalize_book_key(title, author)
    now = updated_at or utc_now_iso()
    with db._write_lock:
        existing = db.cache_conn.execute(
            "SELECT * FROM discovery_signals WHERE signal_key = ?",
            (signal_key,),
        ).fetchone()
        eff_overridden = (
            (1 if dnf_overridden else 0)
            if dnf_overridden is not None
            else (int(existing["dnf_overridden"]) if existing else 0)
        )
        eff_cand_id = candidate_id if candidate_id is not None else (existing["candidate_id"] if existing else None)
        eff_review = (review_text if review_text else (str(existing["review_text"] or "") if existing else "")).strip()[:2000]
        eff_date = signal_date or (str(existing["signal_date"] or "") if existing else "")
        eff_rating = int(rating or 0) if int(rating or 0) > 0 else (int(existing["rating"] or 0) if existing else 0)
        eff_pct = float(progress_pct or 0.0) if float(progress_pct or 0.0) > 0 else (float(existing["progress_pct"] or 0.0) if existing else 0.0)
        if existing is not None:
            changed = (
                str(existing["signal_type"]) != signal_type
                or abs(float(existing["weight"] or 0.0) - float(weight)) > 1e-6
                or int(existing["rating"] or 0) != eff_rating
                or str(existing["review_text"] or "") != eff_review
                or int(existing["dnf_overridden"] or 0) != eff_overridden
                or str(existing["signal_date"] or "") != eff_date
            )
            eff_updated_at = now if changed else str(existing["updated_at"] or now)
        else:
            eff_updated_at = now
        with db.cache_conn:
            db.cache_conn.execute(
                """
                INSERT INTO discovery_signals (
                    signal_key, goodreads_id, title, author, normalized_key,
                    signal_type, weight, rating, review_text, source,
                    dnf_overridden, progress_pct, signal_date, candidate_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(signal_key) DO UPDATE SET
                    goodreads_id = COALESCE(NULLIF(excluded.goodreads_id, ''), discovery_signals.goodreads_id),
                    title = excluded.title,
                    author = COALESCE(NULLIF(excluded.author, ''), discovery_signals.author),
                    normalized_key = COALESCE(NULLIF(excluded.normalized_key, ''), discovery_signals.normalized_key),
                    signal_type = excluded.signal_type,
                    weight = excluded.weight,
                    rating = CASE WHEN excluded.rating > 0 THEN excluded.rating ELSE discovery_signals.rating END,
                    review_text = excluded.review_text,
                    source = excluded.source,
                    dnf_overridden = excluded.dnf_overridden,
                    progress_pct = CASE WHEN excluded.progress_pct > 0 THEN excluded.progress_pct ELSE discovery_signals.progress_pct END,
                    signal_date = excluded.signal_date,
                    candidate_id = COALESCE(excluded.candidate_id, discovery_signals.candidate_id),
                    updated_at = excluded.updated_at
                """,
                (
                    signal_key,
                    str(goodreads_id or ""),
                    title.strip(),
                    author.strip(),
                    norm_key,
                    signal_type,
                    float(weight),
                    eff_rating,
                    eff_review,
                    source,
                    eff_overridden,
                    eff_pct,
                    eff_date,
                    eff_cand_id,
                    eff_updated_at,
                ),
            )
        row = db.cache_conn.execute(
            "SELECT * FROM discovery_signals WHERE signal_key = ?",
            (signal_key,),
        ).fetchone()
    assert row is not None
    return _signal_row_to_dict(row)


def list_signals(
    db: Database,
    *,
    signal_types: Optional[list[str]] = None,
    include_overridden_dnf: bool = True,
    limit: int = 500,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if signal_types:
        placeholders = ",".join("?" for _ in signal_types)
        clauses.append(f"signal_type IN ({placeholders})")
        params.extend(signal_types)
    if not include_overridden_dnf:
        clauses.append("NOT (signal_type = 'dnf' AND dnf_overridden = 1)")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    rows = db.cache_conn.execute(
        f"SELECT * FROM discovery_signals {where_sql} ORDER BY updated_at DESC, signal_key ASC LIMIT ?",
        params,
    ).fetchall()
    return [_signal_row_to_dict(r) for r in rows]


def set_signal_dnf_override(db: Database, signal_key: str, overridden: bool) -> Optional[dict[str, Any]]:
    now = utc_now_iso()
    with db._write_lock:
        existing = db.cache_conn.execute(
            "SELECT * FROM discovery_signals WHERE signal_key = ?",
            (signal_key,),
        ).fetchone()
        if existing is None:
            return None
        with db.cache_conn:
            db.cache_conn.execute(
                "UPDATE discovery_signals SET dnf_overridden = ?, updated_at = ? WHERE signal_key = ?",
                (1 if overridden else 0, now, signal_key),
            )
        row = db.cache_conn.execute(
            "SELECT * FROM discovery_signals WHERE signal_key = ?",
            (signal_key,),
        ).fetchone()
    return _signal_row_to_dict(row) if row else None


def get_excluded_book_keys(db: Database) -> tuple[set[str], set[str]]:
    """Return (goodreads_ids, normalized_keys) for read, active, DNF, or dismissed books."""
    gr_ids: set[str] = set()
    norm_keys: set[str] = set()

    for r in db.cache_conn.execute(
        "SELECT goodreads_id, normalized_key, signal_type, dnf_overridden FROM discovery_signals"
    ).fetchall():
        if r["signal_type"] == "dnf" and int(r["dnf_overridden"] or 0) == 1:
            continue
        if r["goodreads_id"]:
            gr_ids.add(str(r["goodreads_id"]).strip())
        if r["normalized_key"]:
            norm_keys.add(str(r["normalized_key"]).strip())

    for r in db.cache_conn.execute(
        """
        SELECT goodreads_book_id, normalized_key, title, author, last_synced_shelf
        FROM goodreads_book_mappings
        WHERE last_synced_shelf IN ('read', 'currently-reading') OR status = 'ignored'
        """
    ).fetchall():
        if r["goodreads_book_id"]:
            gr_ids.add(str(r["goodreads_book_id"]).strip())
        nk = str(r["normalized_key"] or "").strip() or db.normalize_book_key(r["title"], r["author"])
        if nk:
            norm_keys.add(nk)

    for r in db.cache_conn.execute(
        "SELECT title, authors, percentage, status FROM crosspoint_snapshots WHERE percentage >= 5.0 OR status IN ('finished', 'completed', 'read')"
    ).fetchall():
        nk = db.normalize_book_key(r["title"], r["authors"])
        if nk:
            norm_keys.add(nk)

    for r in db.cache_conn.execute(
        "SELECT title, author, normalized_key, percentage FROM reading_progress WHERE percentage >= 5.0"
    ).fetchall():
        nk = str(r["normalized_key"] or "").strip() or db.normalize_book_key(r["title"], r["author"])
        if nk:
            norm_keys.add(nk)

    return gr_ids, norm_keys


def get_exclusion_index(db: Database) -> dict[str, Any]:
    """Return rich cross-edition exclusion index and deduplicated list of already-read/active books."""
    gr_ids: set[str] = set()
    hc_ids: set[str] = set()
    ol_keys: set[str] = set()
    norm_keys: set[str] = set()
    canon_keys: set[str] = set()
    read_books: list[dict[str, str]] = []
    seen_read: set[str] = set()

    def _add_read_entry(title: str, author: str) -> None:
        t = str(title or "").strip()
        a = str(author or "").strip()
        if not t:
            return
        ck = canonical_work_keys(t, a)
        canon_keys.update(ck)
        dedup_k = next(iter(sorted(ck)), t.lower())
        if dedup_k not in seen_read:
            seen_read.add(dedup_k)
            read_books.append({"title": t, "author": a})

    for r in db.cache_conn.execute(
        """
        SELECT s.goodreads_id, s.normalized_key, s.title, s.author, s.signal_type, s.dnf_overridden,
               c.hardcover_id, c.openlibrary_key
        FROM discovery_signals s
        LEFT JOIN book_candidates c ON c.id = s.candidate_id
        ORDER BY CASE s.signal_type
            WHEN 'favorite' THEN 0
            WHEN 'like' THEN 1
            WHEN 'dismissed' THEN 2
            ELSE 3
        END, s.updated_at DESC, s.signal_key ASC
        """
    ).fetchall():
        if r["signal_type"] == "dnf" and int(r["dnf_overridden"] or 0) == 1:
            continue
        if r["goodreads_id"]:
            gr_ids.add(str(r["goodreads_id"]).strip())
        if r["hardcover_id"]:
            hc_ids.add(str(r["hardcover_id"]).strip())
        if r["openlibrary_key"]:
            ol_keys.add(str(r["openlibrary_key"]).strip())
        if r["normalized_key"]:
            norm_keys.add(str(r["normalized_key"]).strip())
        _add_read_entry(str(r["title"] or ""), str(r["author"] or ""))

    for r in db.cache_conn.execute(
        """
        SELECT goodreads_book_id, normalized_key, title, author, last_synced_shelf
        FROM goodreads_book_mappings
        WHERE last_synced_shelf IN ('read', 'currently-reading') OR status = 'ignored'
        """
    ).fetchall():
        if r["goodreads_book_id"]:
            gr_ids.add(str(r["goodreads_book_id"]).strip())
        nk = str(r["normalized_key"] or "").strip() or db.normalize_book_key(r["title"], r["author"])
        if nk:
            norm_keys.add(nk)
        _add_read_entry(str(r["title"] or ""), str(r["author"] or ""))

    for r in db.cache_conn.execute(
        "SELECT title, authors, percentage, status FROM crosspoint_snapshots WHERE percentage >= 5.0 OR status IN ('finished', 'completed', 'read')"
    ).fetchall():
        nk = db.normalize_book_key(r["title"], r["authors"])
        if nk:
            norm_keys.add(nk)
        _add_read_entry(str(r["title"] or ""), str(r["authors"] or ""))

    for r in db.cache_conn.execute(
        "SELECT title, author, normalized_key, percentage FROM reading_progress WHERE percentage >= 5.0"
    ).fetchall():
        nk = str(r["normalized_key"] or "").strip() or db.normalize_book_key(r["title"], r["author"])
        if nk:
            norm_keys.add(nk)
        _add_read_entry(str(r["title"] or ""), str(r["author"] or ""))

    return {
        "goodreads_ids": gr_ids,
        "hardcover_ids": hc_ids,
        "openlibrary_keys": ol_keys,
        "normalized_keys": norm_keys,
        "canonical_keys": canon_keys,
        "read_books": read_books[:250],
    }


def is_candidate_excluded(cand: dict[str, Any], excl_index: dict[str, Any]) -> bool:
    """Check whether a candidate matches any excluded book by external ID, normalized key, or canonical work key."""
    gr_id = str(cand.get("goodreads_id") or "").strip()
    if gr_id and gr_id in excl_index["goodreads_ids"]:
        return True
    hc_id = str(cand.get("hardcover_id") or "").strip()
    if hc_id and hc_id in excl_index["hardcover_ids"]:
        return True
    ol_key = str(cand.get("openlibrary_key") or "").strip()
    if ol_key and ol_key in excl_index["openlibrary_keys"]:
        return True
    nk = str(cand.get("normalized_key") or "").strip()
    if nk and nk in excl_index["normalized_keys"]:
        return True
    c_keys = canonical_work_keys(str(cand.get("title") or ""), str(cand.get("author") or ""))
    if c_keys and (c_keys & excl_index["canonical_keys"]):
        return True
    return False


def purge_low_score_recommendations(db: Database, feed_type: str, min_score: float) -> int:
    """Delete recommendations for a feed scoring below min_score; returns number of rows removed."""
    with db._write_lock:
        with db.cache_conn:
            cur = db.cache_conn.execute(
                "DELETE FROM book_recommendations WHERE feed_type = ? AND rerank_score < ?",
                (feed_type, float(min_score)),
            )
            return int(cur.rowcount or 0)


def delete_recommendation_for_candidate(db: Database, feed_type: str, candidate_id: int) -> None:
    """Remove a single candidate from book_recommendations for the given feed."""
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                "DELETE FROM book_recommendations WHERE feed_type = ? AND candidate_id = ?",
                (feed_type, int(candidate_id)),
            )


def get_signal_counts(db: Database) -> dict[str, int]:
    rows = db.cache_conn.execute(
        """
        SELECT signal_type, dnf_overridden, COUNT(*) AS c
        FROM discovery_signals
        GROUP BY signal_type, dnf_overridden
        """
    ).fetchall()
    counts = {
        "favorite": 0,
        "like": 0,
        "neutral": 0,
        "dislike": 0,
        "dnf": 0,
        "dismissed": 0,
    }
    for r in rows:
        stype = str(r["signal_type"])
        if stype == "dnf" and int(r["dnf_overridden"] or 0) == 1:
            continue
        if stype in counts:
            counts[stype] += int(r["c"] or 0)
    cal_count = int(db.cache_conn.execute("SELECT COUNT(*) AS c FROM calibration_responses").fetchone()["c"] or 0)
    counts["calibration"] = cal_count
    return counts


# ---------------------------------------------------------------------
# Author & Book Profiles / Candidates
# ---------------------------------------------------------------------


def get_author_profile(db: Database, author_name_or_key: str) -> Optional[dict[str, Any]]:
    akey = normalize_author_key(author_name_or_key)
    if not akey:
        return None
    row = db.cache_conn.execute(
        "SELECT * FROM author_profiles WHERE author_key = ?",
        (akey,),
    ).fetchone()
    if row is None:
        return None
    return {
        "author_key": str(row["author_key"]),
        "author_name": str(row["author_name"]),
        "profile": _parse_json_dict(row["profile_json"]),
        "updated_at": str(row["updated_at"]),
    }


def upsert_author_profile(
    db: Database,
    author_name: str,
    profile_dict: dict[str, Any],
) -> dict[str, Any]:
    akey = normalize_author_key(author_name)
    now = utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                """
                INSERT INTO author_profiles (author_key, author_name, profile_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(author_key) DO UPDATE SET
                    author_name = excluded.author_name,
                    profile_json = excluded.profile_json,
                    updated_at = excluded.updated_at
                """,
                (akey, author_name.strip(), json.dumps(profile_dict, ensure_ascii=False), now),
            )
    return {
        "author_key": akey,
        "author_name": author_name.strip(),
        "profile": profile_dict,
        "updated_at": now,
    }


def _candidate_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = set(row.keys())
    raw_rating = row["goodreads_rating"] if "goodreads_rating" in keys else None
    raw_cnt = row["goodreads_ratings_count"] if "goodreads_ratings_count" in keys else 0
    raw_chk = row["goodreads_rating_checked_at"] if "goodreads_rating_checked_at" in keys else ""
    try:
        ratings_count = max(0, int(raw_cnt or 0))
    except (TypeError, ValueError):
        ratings_count = 0
    return {
        "id": int(row["id"]),
        "goodreads_id": str(row["goodreads_id"] or "") if row["goodreads_id"] else "",
        "hardcover_id": str(row["hardcover_id"] or ""),
        "openlibrary_key": str(row["openlibrary_key"] or ""),
        "isbn13": str(row["isbn13"] or ""),
        "normalized_key": str(row["normalized_key"] or ""),
        "title": str(row["title"] or ""),
        "author": str(row["author"] or ""),
        "language": str(row["language"] or ""),
        "pages": int(row["pages"] or 0),
        "pub_year": int(row["pub_year"]) if row["pub_year"] is not None else None,
        "cover_url": str(row["cover_url"] or ""),
        "source": str(row["source"] or "cf"),
        "goodreads_rating": sanitize_goodreads_rating(raw_rating),
        "goodreads_ratings_count": ratings_count,
        "goodreads_rating_checked_at": str(raw_chk or ""),
        "raw_context": _parse_json_dict(row["raw_context_json"]),
        "profile": _parse_json_dict(row["profile_json"]) if row["profile_json"] else None,
        "created_at": str(row["created_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def upsert_book_candidate(db: Database, data: dict[str, Any]) -> dict[str, Any]:
    title = str(data.get("title") or "").strip()
    if not title:
        raise ValueError("Book candidate title cannot be empty")
    author = str(data.get("author") or "").strip()
    norm_key = db.normalize_book_key(title, author)
    gr_id = str(data.get("goodreads_id") or "").strip() or None
    hc_id = str(data.get("hardcover_id") or "").strip()
    ol_key = str(data.get("openlibrary_key") or "").strip()
    isbn13 = str(data.get("isbn13") or "").strip()
    lang = normalize_lang_code(str(data.get("language") or ""))
    try:
        pages = max(0, int(data.get("pages") or 0))
    except (TypeError, ValueError):
        pages = 0
    pub_year_raw = data.get("pub_year")
    pub_year: Optional[int] = None
    if pub_year_raw not in (None, "", 0, "0"):
        m_yr = re.search(r"(1[0-9]{3}|20[0-9]{2})", str(pub_year_raw))
        if m_yr:
            pub_year = int(m_yr.group(1))
    cover_url = str(data.get("cover_url") or "").strip()
    source = str(data.get("source") or "cf").strip()
    gr_rating = sanitize_goodreads_rating(data.get("goodreads_rating"))
    try:
        gr_ratings_count = max(0, int(data.get("goodreads_ratings_count") or 0))
    except (TypeError, ValueError):
        gr_ratings_count = 0
    gr_checked_at = str(data.get("goodreads_rating_checked_at") or "").strip()
    raw_ctx = data.get("raw_context") if isinstance(data.get("raw_context"), dict) else None
    profile = data.get("profile") if isinstance(data.get("profile"), dict) else None
    now = utc_now_iso()

    with db._write_lock:
        existing = None
        if gr_id:
            existing = db.cache_conn.execute(
                "SELECT * FROM book_candidates WHERE goodreads_id = ?", (gr_id,)
            ).fetchone()
        if existing is None and ol_key:
            existing = db.cache_conn.execute(
                "SELECT * FROM book_candidates WHERE openlibrary_key = ? LIMIT 1", (ol_key,)
            ).fetchone()
        if existing is None and hc_id:
            existing = db.cache_conn.execute(
                "SELECT * FROM book_candidates WHERE hardcover_id = ? LIMIT 1", (hc_id,)
            ).fetchone()
        if existing is None and norm_key:
            existing = db.cache_conn.execute(
                "SELECT * FROM book_candidates WHERE normalized_key = ? LIMIT 1", (norm_key,)
            ).fetchone()

        if existing is not None:
            existing_id = int(existing["id"])
            # Prevent UNIQUE constraint violation on goodreads_id when merging across sources
            safe_gr_id: Optional[str] = gr_id
            if gr_id and not existing["goodreads_id"]:
                other = db.cache_conn.execute(
                    "SELECT id FROM book_candidates WHERE goodreads_id = ? AND id != ?",
                    (gr_id, existing_id),
                ).fetchone()
                if other is not None:
                    safe_gr_id = None
            merged_ctx = _parse_json_dict(existing["raw_context_json"])
            if raw_ctx:
                merged_ctx.update({k: v for k, v in raw_ctx.items() if v not in (None, "", [], {})})
            eff_profile_json = (
                json.dumps(profile, ensure_ascii=False)
                if profile
                else str(existing["profile_json"] or "")
            )
            eff_source = str(existing["source"] or source)
            if source == "tbr":
                eff_source = "tbr"
            with db.cache_conn:
                db.cache_conn.execute(
                    """
                    UPDATE book_candidates SET
                        goodreads_id = COALESCE(goodreads_id, ?),
                        hardcover_id = CASE WHEN ? != '' THEN ? ELSE hardcover_id END,
                        openlibrary_key = CASE WHEN ? != '' THEN ? ELSE openlibrary_key END,
                        isbn13 = CASE WHEN ? != '' THEN ? ELSE isbn13 END,
                        normalized_key = CASE WHEN normalized_key = '' THEN ? ELSE normalized_key END,
                        author = CASE WHEN author = '' THEN ? ELSE author END,
                        language = CASE WHEN language = '' OR (length(language) > 2 AND ? IN ('da', 'en', 'no', 'sv', 'de', 'fr', 'es')) THEN ? ELSE language END,
                        pages = CASE WHEN pages = 0 THEN ? ELSE pages END,
                        pub_year = COALESCE(pub_year, ?),
                        cover_url = CASE WHEN cover_url = '' THEN ? ELSE cover_url END,
                        source = ?,
                        goodreads_rating = COALESCE(?, goodreads_rating),
                        goodreads_ratings_count = CASE WHEN ? > 0 THEN ? ELSE goodreads_ratings_count END,
                        goodreads_rating_checked_at = CASE WHEN ? != '' THEN ? ELSE goodreads_rating_checked_at END,
                        raw_context_json = ?,
                        profile_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        safe_gr_id,
                        hc_id,
                        hc_id,
                        ol_key,
                        ol_key,
                        isbn13,
                        isbn13,
                        norm_key,
                        author,
                        lang,
                        lang,
                        pages,
                        pub_year,
                        cover_url,
                        eff_source,
                        gr_rating,
                        gr_ratings_count,
                        gr_ratings_count,
                        gr_checked_at,
                        gr_checked_at,
                        json.dumps(merged_ctx, ensure_ascii=False),
                        eff_profile_json,
                        now,
                        existing_id,
                    ),
                )
            row = db.cache_conn.execute(
                "SELECT * FROM book_candidates WHERE id = ?", (existing_id,)
            ).fetchone()
        else:
            with db.cache_conn:
                cur = db.cache_conn.execute(
                    """
                    INSERT INTO book_candidates (
                        goodreads_id, hardcover_id, openlibrary_key, isbn13, normalized_key,
                        title, author, language, pages, pub_year, cover_url, source,
                        goodreads_rating, goodreads_ratings_count, goodreads_rating_checked_at,
                        raw_context_json, profile_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        gr_id,
                        hc_id,
                        ol_key,
                        isbn13,
                        norm_key,
                        title,
                        author,
                        lang,
                        pages,
                        pub_year,
                        cover_url,
                        source,
                        gr_rating,
                        gr_ratings_count,
                        gr_checked_at,
                        json.dumps(raw_ctx or {}, ensure_ascii=False),
                        json.dumps(profile, ensure_ascii=False) if profile else "",
                        now,
                        now,
                    ),
                )
                cid = int(cur.lastrowid)
            row = db.cache_conn.execute(
                "SELECT * FROM book_candidates WHERE id = ?", (cid,)
            ).fetchone()
    assert row is not None
    return _candidate_row_to_dict(row)


def get_book_candidate(db: Database, candidate_id: int) -> Optional[dict[str, Any]]:
    row = db.cache_conn.execute(
        "SELECT * FROM book_candidates WHERE id = ?", (int(candidate_id),)
    ).fetchone()
    return _candidate_row_to_dict(row) if row else None


def update_candidate_context_and_profile(
    db: Database,
    candidate_id: int,
    *,
    raw_context: Optional[dict[str, Any]] = None,
    profile: Optional[dict[str, Any]] = None,
    extra_meta: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    now = utc_now_iso()
    with db._write_lock:
        existing = db.cache_conn.execute(
            "SELECT * FROM book_candidates WHERE id = ?", (int(candidate_id),)
        ).fetchone()
        if existing is None:
            return None
        merged_ctx = _parse_json_dict(existing["raw_context_json"])
        if raw_context:
            merged_ctx.update({k: v for k, v in raw_context.items() if v not in (None, "", [], {})})
        eff_profile_json = (
            json.dumps(profile, ensure_ascii=False)
            if profile is not None
            else str(existing["profile_json"] or "")
        )
        lang = str(existing["language"] or "")
        pages = int(existing["pages"] or 0)
        pub_year = existing["pub_year"]
        cover_url = str(existing["cover_url"] or "")
        ol_key = str(existing["openlibrary_key"] or "")
        hc_id = str(existing["hardcover_id"] or "")
        isbn13 = str(existing["isbn13"] or "")
        gr_id = str(existing["goodreads_id"] or "") if existing["goodreads_id"] else ""
        gr_rating = sanitize_goodreads_rating(existing["goodreads_rating"])
        gr_ratings_count = max(0, int(existing["goodreads_ratings_count"] or 0))
        gr_checked_at = str(existing["goodreads_rating_checked_at"] or "")
        if extra_meta:
            new_lang = normalize_lang_code(str(extra_meta.get("language") or ""))
            if new_lang and (not lang or (len(lang) > 2 and new_lang in SUPPORTED_DISCOVERY_LANGUAGES)):
                lang = new_lang
            if pages == 0 and extra_meta.get("pages"):
                try:
                    pages = max(0, int(extra_meta["pages"]))
                except (TypeError, ValueError):
                    pass
            if pub_year is None and extra_meta.get("pub_year"):
                m_yr = re.search(r"(1[0-9]{3}|20[0-9]{2})", str(extra_meta["pub_year"]))
                if m_yr:
                    pub_year = int(m_yr.group(1))
            if not cover_url and extra_meta.get("cover_url"):
                cover_url = str(extra_meta["cover_url"]).strip()
            if not ol_key and extra_meta.get("openlibrary_key"):
                ol_key = str(extra_meta["openlibrary_key"]).strip()
            if not hc_id and extra_meta.get("hardcover_id"):
                hc_id = str(extra_meta["hardcover_id"]).strip()
            if not isbn13 and extra_meta.get("isbn13"):
                isbn13 = str(extra_meta["isbn13"]).strip()
            cand_gr_id = str(extra_meta.get("goodreads_id") or "").strip()
            if not gr_id and cand_gr_id and cand_gr_id.isdigit():
                other = db.cache_conn.execute(
                    "SELECT id FROM book_candidates WHERE goodreads_id = ? AND id != ?",
                    (cand_gr_id, int(candidate_id)),
                ).fetchone()
                if other is None:
                    gr_id = cand_gr_id
            new_gr_rating = sanitize_goodreads_rating(extra_meta.get("goodreads_rating"))
            if new_gr_rating is not None:
                gr_rating = new_gr_rating
            if extra_meta.get("goodreads_ratings_count"):
                try:
                    new_cnt = max(0, int(extra_meta["goodreads_ratings_count"]))
                    if new_cnt > 0:
                        gr_ratings_count = new_cnt
                except (TypeError, ValueError):
                    pass
            if extra_meta.get("goodreads_rating_checked_at"):
                gr_checked_at = str(extra_meta["goodreads_rating_checked_at"]).strip()

        with db.cache_conn:
            db.cache_conn.execute(
                """
                UPDATE book_candidates SET
                    raw_context_json = ?,
                    profile_json = ?,
                    language = ?,
                    pages = ?,
                    pub_year = ?,
                    cover_url = ?,
                    openlibrary_key = ?,
                    hardcover_id = ?,
                    isbn13 = ?,
                    goodreads_id = ?,
                    goodreads_rating = ?,
                    goodreads_ratings_count = ?,
                    goodreads_rating_checked_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(merged_ctx, ensure_ascii=False),
                    eff_profile_json,
                    lang,
                    pages,
                    pub_year,
                    cover_url,
                    ol_key,
                    hc_id,
                    isbn13,
                    gr_id or None,
                    gr_rating,
                    gr_ratings_count,
                    gr_checked_at,
                    now,
                    int(candidate_id),
                ),
            )
        row = db.cache_conn.execute(
            "SELECT * FROM book_candidates WHERE id = ?", (int(candidate_id),)
        ).fetchone()
    return _candidate_row_to_dict(row) if row else None


def update_candidate_goodreads_rating(
    db: Database,
    candidate_id: int,
    *,
    rating: Optional[float] = None,
    ratings_count: int = 0,
    goodreads_id: str = "",
    checked_at: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Atomically persist Goodreads average rating metadata onto a book_candidates row."""
    clean_rating = sanitize_goodreads_rating(rating)
    try:
        clean_cnt = max(0, int(ratings_count or 0))
    except (TypeError, ValueError):
        clean_cnt = 0
    clean_gid = str(goodreads_id or "").strip()
    eff_checked = str(checked_at).strip() if checked_at is not None else utc_now_iso()
    now = utc_now_iso()

    with db._write_lock:
        existing = db.cache_conn.execute(
            "SELECT id, goodreads_id, goodreads_rating, goodreads_ratings_count FROM book_candidates WHERE id = ?",
            (int(candidate_id),),
        ).fetchone()
        if existing is None:
            return None
        safe_gid: Optional[str] = None
        if clean_gid and clean_gid.isdigit() and not existing["goodreads_id"]:
            other = db.cache_conn.execute(
                "SELECT id FROM book_candidates WHERE goodreads_id = ? AND id != ?",
                (clean_gid, int(candidate_id)),
            ).fetchone()
            if other is None:
                safe_gid = clean_gid
        with db.cache_conn:
            db.cache_conn.execute(
                """
                UPDATE book_candidates SET
                    goodreads_id = COALESCE(goodreads_id, ?),
                    goodreads_rating = COALESCE(?, goodreads_rating),
                    goodreads_ratings_count = CASE WHEN ? > 0 THEN ? ELSE goodreads_ratings_count END,
                    goodreads_rating_checked_at = CASE WHEN ? != '' THEN ? ELSE goodreads_rating_checked_at END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    safe_gid,
                    clean_rating,
                    clean_cnt,
                    clean_cnt,
                    eff_checked,
                    eff_checked,
                    now,
                    int(candidate_id),
                ),
            )
        row = db.cache_conn.execute(
            "SELECT * FROM book_candidates WHERE id = ?", (int(candidate_id),)
        ).fetchone()
    return _candidate_row_to_dict(row) if row else None


def _build_wtr_rating_index(db: Database) -> dict[str, dict[str, dict[str, Any]]]:
    """Build a zero-HTTP lookup index of Goodreads ratings from cached Want-to-Read rows."""
    by_gid: dict[str, dict[str, Any]] = {}
    by_isbn: dict[str, dict[str, Any]] = {}
    by_norm: dict[str, dict[str, Any]] = {}
    rows = db.cache_conn.execute(
        """
        SELECT goodreads_book_id, isbn13, norm_key, avg_rating, ratings_count
        FROM goodreads_want_to_read
        WHERE avg_rating IS NOT NULL AND avg_rating > 0
        """
    ).fetchall()
    for r in rows:
        rating = sanitize_goodreads_rating(r["avg_rating"])
        if rating is None:
            continue
        gid = str(r["goodreads_book_id"] or "").strip()
        isbn = str(r["isbn13"] or "").strip()
        nk = str(r["norm_key"] or "").strip()
        entry = {
            "goodreads_id": gid if gid.isdigit() else "",
            "avg_rating": rating,
            "ratings_count": max(0, int(r["ratings_count"] or 0)),
        }
        if gid and gid.isdigit() and gid not in by_gid:
            by_gid[gid] = entry
        if isbn and isbn not in by_isbn:
            by_isbn[isbn] = entry
        if nk and nk not in by_norm:
            by_norm[nk] = entry
    return {"by_gid": by_gid, "by_isbn": by_isbn, "by_norm": by_norm}


def _lookup_wtr_rating(cand: dict[str, Any], wtr_rating_index: dict[str, dict[str, dict[str, Any]]]) -> Optional[dict[str, Any]]:
    gid = str(cand.get("goodreads_id") or "").strip()
    if gid and gid in wtr_rating_index["by_gid"]:
        return wtr_rating_index["by_gid"][gid]
    isbn = str(cand.get("isbn13") or "").strip()
    if isbn and isbn in wtr_rating_index["by_isbn"]:
        return wtr_rating_index["by_isbn"][isbn]
    nk = str(cand.get("normalized_key") or "").strip()
    if nk and nk in wtr_rating_index["by_norm"]:
        return wtr_rating_index["by_norm"][nk]
    return None


def _hydrate_feed_item_rating(cand: dict[str, Any], wtr_rating_index: dict[str, dict[str, dict[str, Any]]]) -> None:
    """Attach Goodreads rating, URL, and checked flag to a feed item (zero HTTP)."""
    if cand.get("goodreads_rating") is None:
        wtr_hit = _lookup_wtr_rating(cand, wtr_rating_index)
        if wtr_hit is not None:
            cand["goodreads_rating"] = wtr_hit["avg_rating"]
            if int(cand.get("goodreads_ratings_count") or 0) <= 0 and int(wtr_hit.get("ratings_count") or 0) > 0:
                cand["goodreads_ratings_count"] = int(wtr_hit["ratings_count"])
            if not cand.get("goodreads_id") and wtr_hit.get("goodreads_id"):
                cand["goodreads_id"] = str(wtr_hit["goodreads_id"])
    cand["goodreads_url"] = build_goodreads_url(str(cand.get("goodreads_id") or ""))
    cand["goodreads_rating_checked"] = bool(
        cand.get("goodreads_rating") is not None
        or is_goodreads_rating_check_fresh(str(cand.get("goodreads_rating_checked_at") or ""), has_rating=False)
    )


def list_book_candidates(
    db: Database,
    *,
    source: Optional[str] = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    if source:
        rows = db.cache_conn.execute(
            "SELECT * FROM book_candidates WHERE source = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
            (source, int(limit)),
        ).fetchall()
    else:
        rows = db.cache_conn.execute(
            "SELECT * FROM book_candidates ORDER BY updated_at DESC, id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [_candidate_row_to_dict(r) for r in rows]


# ---------------------------------------------------------------------
# Taste Summary & Calibration
# ---------------------------------------------------------------------


def get_taste_summary(db: Database) -> Optional[dict[str, Any]]:
    row = db.cache_conn.execute("SELECT * FROM user_taste_summary WHERE id = 1").fetchone()
    if row is None:
        return None
    try:
        hyps = json.loads(row["hypotheses_json"] or "[]")
        if not isinstance(hyps, list):
            hyps = []
    except (json.JSONDecodeError, TypeError):
        hyps = []
    return {
        "core_summary": str(row["core_summary"] or ""),
        "hypotheses": [h for h in hyps if isinstance(h, dict) and h.get("id") and h.get("statement")],
        "time_decay_enabled": bool(row["time_decay_enabled"]),
        "signals_count_at_gen": int(row["signals_count_at_gen"] or 0),
        "generated_at": str(row["generated_at"] or ""),
    }


def save_taste_summary(
    db: Database,
    *,
    core_summary: str,
    hypotheses: list[dict[str, Any]],
    time_decay_enabled: bool,
    signals_count_at_gen: int,
    generated_at: Optional[str] = None,
) -> dict[str, Any]:
    now = generated_at or utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                """
                INSERT INTO user_taste_summary (
                    id, core_summary, hypotheses_json, time_decay_enabled, signals_count_at_gen, generated_at
                ) VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    core_summary = excluded.core_summary,
                    hypotheses_json = excluded.hypotheses_json,
                    time_decay_enabled = excluded.time_decay_enabled,
                    signals_count_at_gen = excluded.signals_count_at_gen,
                    generated_at = excluded.generated_at
                """,
                (
                    core_summary,
                    json.dumps(hypotheses, ensure_ascii=False),
                    1 if time_decay_enabled else 0,
                    int(signals_count_at_gen),
                    now,
                ),
            )
    return get_taste_summary(db) or {}


def insert_calibration_responses(db: Database, items: list[dict[str, Any]]) -> list[int]:
    now = utc_now_iso()
    ids: list[int] = []
    with db._write_lock:
        with db.cache_conn:
            for item in items:
                cur = db.cache_conn.execute(
                    """
                    INSERT INTO calibration_responses (
                        tested_axis, premise_a, premise_b, choice, optional_note, created_at, compressed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        str(item["tested_axis"]).strip()[:120],
                        str(item["premise_a"]).strip()[:320],
                        str(item["premise_b"]).strip()[:320],
                        str(item["choice"]).strip(),
                        (str(item["optional_note"]).strip()[:240] if item.get("optional_note") else None),
                        str(item.get("created_at") or now),
                    ),
                )
                ids.append(int(cur.lastrowid))
    return ids


def list_calibration_responses(
    db: Database,
    *,
    uncompressed_only: bool = False,
    limit: int = 30,
) -> list[dict[str, Any]]:
    where_sql = "WHERE compressed_at IS NULL" if uncompressed_only else ""
    rows = db.cache_conn.execute(
        f"SELECT * FROM calibration_responses {where_sql} ORDER BY created_at DESC, id DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "tested_axis": str(r["tested_axis"]),
            "premise_a": str(r["premise_a"]),
            "premise_b": str(r["premise_b"]),
            "choice": str(r["choice"]),
            "optional_note": r["optional_note"],
            "created_at": str(r["created_at"]),
            "compressed_at": r["compressed_at"],
        }
        for r in rows
    ]


def mark_calibrations_compressed(db: Database, now_iso: Optional[str] = None) -> None:
    ts = now_iso or utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                "UPDATE calibration_responses SET compressed_at = ? WHERE compressed_at IS NULL",
                (ts,),
            )


# ---------------------------------------------------------------------
# Recommendations & Blocking Filters
# ---------------------------------------------------------------------


def _is_candidate_blocked(
    cand: dict[str, Any],
    blocked_authors: set[str],
    blocked_genres: set[str],
) -> bool:
    if blocked_authors:
        author_low = (cand.get("author") or "").strip().lower()
        if author_low and any(ba in author_low for ba in blocked_authors):
            return True
    if blocked_genres:
        raw_ctx = cand.get("raw_context") or {}
        profile = cand.get("profile") or {}
        tags: list[str] = []
        for field in ("tags", "subjects", "moods", "shelves"):
            val = raw_ctx.get(field)
            if isinstance(val, list):
                tags.extend(str(x).lower() for x in val)
        for field in ("primary_themes",):
            val = profile.get(field)
            if isinstance(val, list):
                tags.extend(str(x).lower() for x in val)
        if any(bg in t for bg in blocked_genres for t in tags):
            return True
    return False


def replace_or_upsert_recommendations(
    db: Database,
    feed_type: str,
    rows: list[dict[str, Any]],
    *,
    replace: bool = True,
) -> None:
    now = utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            if replace:
                db.cache_conn.execute(
                    "DELETE FROM book_recommendations WHERE feed_type = ?",
                    (feed_type,),
                )
            for r in rows:
                db.cache_conn.execute(
                    """
                    INSERT INTO book_recommendations (
                        candidate_id, feed_type, rerank_score, reasoning,
                        match_reason, is_wildcard_rescue, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(candidate_id, feed_type) DO UPDATE SET
                        rerank_score = excluded.rerank_score,
                        reasoning = excluded.reasoning,
                        match_reason = excluded.match_reason,
                        is_wildcard_rescue = excluded.is_wildcard_rescue,
                        updated_at = excluded.updated_at
                    """,
                    (
                        int(r["candidate_id"]),
                        feed_type,
                        float(r.get("rerank_score") or 0.0),
                        str(r.get("reasoning") or "")[:300],
                        str(r.get("match_reason") or "")[:240],
                        1 if r.get("is_wildcard_rescue") else 0,
                        now,
                    ),
                )


def get_ranked_candidate_ids(
    db: Database,
    feed_type: str,
    *,
    llm_only: bool = False,
) -> set[int]:
    """Return candidate IDs already present in book_recommendations for the given feed."""
    if llm_only:
        rows = db.cache_conn.execute(
            "SELECT candidate_id FROM book_recommendations WHERE feed_type = ? AND match_reason NOT LIKE 'Metadata-forslag%'",
            (feed_type,),
        ).fetchall()
    else:
        rows = db.cache_conn.execute(
            "SELECT candidate_id FROM book_recommendations WHERE feed_type = ?",
            (feed_type,),
        ).fetchall()
    return {int(r[0]) for r in rows}


def get_ranked_candidate_titles(
    db: Database,
    feed_type: str,
    *,
    limit: int = 80,
) -> list[str]:
    """Return titles already ranked in book_recommendations for the given feed (most recent first)."""
    rows = db.cache_conn.execute(
        """
        SELECT c.title
        FROM book_recommendations r
        JOIN book_candidates c ON c.id = r.candidate_id
        WHERE r.feed_type = ?
        ORDER BY r.updated_at DESC
        LIMIT ?
        """,
        (feed_type, int(limit)),
    ).fetchall()
    return [str(r[0]).strip() for r in rows if r[0] and str(r[0]).strip()]


def delete_stale_tbr_recommendations(db: Database, valid_candidate_ids: set[int]) -> None:
    """Remove TBR recommendations whose candidate IDs are no longer in the eligible TBR pool."""
    with db._write_lock:
        with db.cache_conn:
            if not valid_candidate_ids:
                db.cache_conn.execute("DELETE FROM book_recommendations WHERE feed_type = 'tbr'")
                return
            placeholders = ",".join("?" for _ in valid_candidate_ids)
            db.cache_conn.execute(
                f"DELETE FROM book_recommendations WHERE feed_type = 'tbr' AND candidate_id NOT IN ({placeholders})",
                list(valid_candidate_ids),
            )


def list_non_signal_candidates(db: Database, *, limit: int = 1000) -> list[dict[str, Any]]:
    """Return hunt/CF/TBR/LLM-seed candidates without signal rows crowding them out."""
    rows = db.cache_conn.execute(
        "SELECT * FROM book_candidates WHERE source != 'signal' ORDER BY updated_at DESC, id DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    return [_candidate_row_to_dict(r) for r in rows]


def promote_candidate_to_tbr(
    db: Database,
    candidate_id: int,
    goodreads_id: str = "",
    hardcover_id: str = "",
) -> Optional[dict[str, Any]]:
    """Mark an existing candidate as source='tbr' (and attach numeric goodreads_id / hardcover_id if safe)."""
    now = utc_now_iso()
    clean_gr = str(goodreads_id or "").strip() if str(goodreads_id or "").isdigit() else ""
    clean_hc = str(hardcover_id or "").strip() if str(hardcover_id or "").isdigit() else ""
    with db._write_lock:
        existing = db.cache_conn.execute(
            "SELECT * FROM book_candidates WHERE id = ?", (int(candidate_id),)
        ).fetchone()
        if existing is None:
            return None
        safe_gr: Optional[str] = None
        if clean_gr and not existing["goodreads_id"]:
            other = db.cache_conn.execute(
                "SELECT id FROM book_candidates WHERE goodreads_id = ? AND id != ?",
                (clean_gr, int(candidate_id)),
            ).fetchone()
            if other is None:
                safe_gr = clean_gr
        with db.cache_conn:
            db.cache_conn.execute(
                """
                UPDATE book_candidates SET
                    source = 'tbr',
                    goodreads_id = COALESCE(goodreads_id, ?),
                    hardcover_id = CASE WHEN ? != '' THEN ? ELSE hardcover_id END,
                    updated_at = ?
                WHERE id = ?
                """,
                (safe_gr, clean_hc, clean_hc, now, int(candidate_id)),
            )
        row = db.cache_conn.execute(
            "SELECT * FROM book_candidates WHERE id = ?", (int(candidate_id),)
        ).fetchone()
    return _candidate_row_to_dict(row) if row else None


_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an|den|det|de|en|et)\s+", re.IGNORECASE)
_EDITION_SUFFIX_RE = re.compile(
    r"\s+\b(?:illustrated|anniversary|revised|unabridged|complete|special|deluxe|collectors?|expanded|new|\d+(?:st|nd|rd|th))?\s*edition\b$|\s+\bunabridged\b$",
    re.IGNORECASE,
)
_ROMAN_MAP = {
    "i": 1,
    "ii": 2,
    "iii": 3,
    "iv": 4,
    "v": 5,
    "vi": 6,
    "vii": 7,
    "viii": 8,
    "ix": 9,
    "x": 10,
    "xi": 11,
    "xii": 12,
}
_ARABIC_ORD_RE = re.compile(r"\b(\d+)\b")
_ROMAN_WORD_RE = re.compile(r"\b(ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii)\b", re.IGNORECASE)
_ROMAN_ONE_RE = re.compile(
    r"(?:\b(?:part|book|vol|volume|bind|del)\s+i\b|\bi\s*$)",
    re.IGNORECASE,
)
_PAREN_VOL_RE = re.compile(
    r"[\(\[]\s*(?:book|vol(?:ume)?\.?|part|bind|del|#)\s*(\d+|i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_UNKNOWN_AUTHORS = {"", "ukendt", "ukendt forfatter", "unknown", "unknown author"}


def _extract_title_ordinals(title: str) -> list[int]:
    """Extract Arabic numbers and Roman volume numerals so 'Foundation I' != 'Foundation II'."""
    main, sub = _split_title_subtitle(title)
    text = f"{main} {sub}".strip() if _has_distinct_subtitle(sub) else main
    # Strip edition numbers like "1st Edition", "2nd Edition" and trailing year when preceded by words
    text = re.sub(r"\b\d+(?:st|nd|rd|th)\s+edition\b", "", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<=\w)\s+(?:18|19|20)\d{2}\s*$", "", text)
    tokens: list[tuple[int, int]] = []
    for m in _ARABIC_ORD_RE.finditer(text):
        tokens.append((m.start(), int(m.group(1))))
    for m in _ROMAN_WORD_RE.finditer(text):
        val = _ROMAN_MAP.get(m.group(1).lower())
        if val is not None:
            tokens.append((m.start(), val))
    for m in _ROMAN_ONE_RE.finditer(text):
        tokens.append((m.start(), 1))
    tokens.sort(key=lambda pair: pair[0])
    ordinals = [val for _, val in tokens]
    for pm in _PAREN_VOL_RE.finditer(str(title or "")):
        raw_num = pm.group(1).lower()
        val = int(raw_num) if raw_num.isdigit() else _ROMAN_MAP.get(raw_num)
        if val is not None and val not in ordinals:
            ordinals.append(val)
    return ordinals


def _archive_title_norm(title: str) -> str:
    """Normalize a book's main title for edition-/format-independent matching."""
    main, _ = _split_title_subtitle(title)
    if not main:
        return ""
    norm = _fold_text(main)
    norm = _LEADING_ARTICLE_RE.sub("", norm).strip()
    prev = None
    while prev != norm:
        prev = norm
        norm = _EDITION_SUFFIX_RE.sub("", norm).strip()
    return norm


def titles_represent_same_work(title_a: str, title_b: str, *, min_ratio: float = 0.90) -> bool:
    """Strict work-level title comparison without substring shortcuts or series collisions."""
    main_a, sub_a = _split_title_subtitle(title_a)
    main_b, sub_b = _split_title_subtitle(title_b)
    core_a = _archive_title_norm(title_a)
    core_b = _archive_title_norm(title_b)
    if not core_a or not core_b:
        return False

    ord_a = _extract_title_ordinals(title_a)
    ord_b = _extract_title_ordinals(title_b)
    if (ord_a or ord_b) and ord_a != ord_b:
        return False

    distinct_a = _has_distinct_subtitle(sub_a)
    distinct_b = _has_distinct_subtitle(sub_b)
    if distinct_a and distinct_b:
        cmp_a = f"{core_a} {_fold_text(sub_a)}".strip()
        cmp_b = f"{core_b} {_fold_text(sub_b)}".strip()
    else:
        cmp_a = core_a
        cmp_b = core_b

    if cmp_a == cmp_b:
        return True
    return SequenceMatcher(None, cmp_a, cmp_b).ratio() >= min_ratio


def _split_author_parts(raw: str) -> tuple[list[str], str]:
    """Return (first_tokens, surname) handling both 'Last, First' and 'First Last'."""
    s = str(raw or "").strip()
    if not s:
        return [], ""
    if "," in s:
        last_part, first_part = s.split(",", 1)
        last_toks = _fold_text(last_part).split()
        first_toks = _fold_text(first_part).split()
        return first_toks, (last_toks[-1] if last_toks else "")
    toks = _fold_text(s).split()
    if not toks:
        return [], ""
    if len(toks) == 1:
        return [], toks[0]
    return toks[:-1], toks[-1]


def _author_tokens_match(a: str, b: str) -> bool:
    """Strict author matching: prevents 'Brandon Sanderson' matching 'John Sanderson' or 'John Robert Smith' matching 'John Robert Jones'."""
    ta = {t for t in _fold_text(a).split() if len(t) > 1}
    tb = {t for t in _fold_text(b).split() if len(t) > 1}
    if not ta and not tb:
        return False
    if ta and tb and ta == tb:
        return True

    first_a, sur_a = _split_author_parts(a)
    first_b, sur_b = _split_author_parts(b)
    if not sur_a or not sur_b:
        return False
    surname_ok = (sur_a == sur_b) or (len(sur_a) > 1 and sur_a in tb) or (len(sur_b) > 1 and sur_b in ta)
    if not surname_ok:
        return False

    if first_a and first_b:
        if set(first_a) & set(first_b):
            return True
        if first_a[0][:1] and first_a[0][:1] == first_b[0][:1]:
            return True
        return False
    return True


def _is_known_author(author: str) -> bool:
    return _fold_text(author) not in _UNKNOWN_AUTHORS


def build_archive_index(
    db: Database,
    *,
    active_jobs: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Build an edition-/format-agnostic index of downloaded books and optional active download jobs."""
    md5s: set[str] = set()
    norm_keys: set[str] = set()
    entries: list[dict[str, Any]] = []

    rows = db.cache_conn.execute(
        "SELECT md5, title, author, filename, format FROM downloaded_books"
    ).fetchall()
    for r in rows:
        md5 = str(r["md5"] or "").strip().lower()
        title = str(r["title"] or "").strip()
        author = str(r["author"] or "").strip()
        filename = str(r["filename"] or "").strip()
        fmt = str(r["format"] or "").strip().lower()
        nk = db.normalize_book_key(title, author)
        if md5:
            md5s.add(md5)
        if nk:
            norm_keys.add(nk)
        effective_title = title
        if not effective_title and filename:
            effective_title = re.sub(r"\.[a-z0-9]{2,5}$", "", filename, flags=re.IGNORECASE)
        entries.append(
            {
                "md5": md5,
                "title": effective_title,
                "author": author,
                "filename": filename,
                "format": fmt,
                "norm_title": _archive_title_norm(effective_title),
                "source": "archive",
            }
        )

    for j in active_jobs or []:
        if not isinstance(j, dict):
            continue
        if str(j.get("job_type") or "") not in ("download", "convert"):
            continue
        if str(j.get("status") or "") not in ("queued", "running"):
            continue
        md5 = str(j.get("md5") or "").strip().lower()
        title = str(j.get("title") or "").strip()
        author = str(j.get("author") or "").strip()
        fmt = str(j.get("target_format") or "").strip().lower()
        nk = db.normalize_book_key(title, author)
        if md5:
            md5s.add(md5)
        if nk:
            norm_keys.add(nk)
        entries.append(
            {
                "md5": md5,
                "title": title,
                "author": author,
                "filename": "",
                "format": fmt,
                "norm_title": _archive_title_norm(title),
                "source": "active_job",
            }
        )

    return {"md5s": md5s, "norm_keys": norm_keys, "entries": entries}


def find_archive_book_match(
    archive_index: dict[str, Any],
    *,
    md5: str = "",
    title: str = "",
    author: str = "",
) -> Optional[dict[str, Any]]:
    """Return matching archive/active-job entry if any edition/format of the book already exists."""
    clean_md5 = str(md5 or "").strip().lower()
    entries = archive_index.get("entries") or []
    if clean_md5 and clean_md5 in (archive_index.get("md5s") or set()):
        for e in entries:
            if e.get("md5") == clean_md5:
                return e
        return {"md5": clean_md5, "title": title, "author": author, "format": "", "source": "archive"}

    nk = Database.normalize_book_key(title, author)
    if nk and nk in (archive_index.get("norm_keys") or set()):
        for e in entries:
            if Database.normalize_book_key(e.get("title", ""), e.get("author", "")) == nk:
                return e
        return {"md5": "", "title": title, "author": author, "format": "", "source": "archive"}

    na = _archive_title_norm(title)
    if not na:
        return None
    cand_has_author = _is_known_author(author)
    cand_surname = ""
    if cand_has_author:
        _, cand_surname = _split_author_parts(author)

    for e in entries:
        entry_title = str(e.get("title") or "")
        nb = str(e.get("norm_title") or "")
        if not nb:
            continue
        if not titles_represent_same_work(title, entry_title, min_ratio=0.90):
            continue

        entry_author = str(e.get("author") or "")
        entry_has_author = _is_known_author(entry_author)
        if cand_has_author and entry_has_author:
            if _author_tokens_match(author, entry_author):
                return e
        elif cand_has_author and not entry_has_author:
            fn_fold = _fold_text(str(e.get("filename") or ""))
            if (cand_surname and len(cand_surname) > 1 and cand_surname in fn_fold.split()) or (
                na == nb and len(na) >= 12
            ):
                return e
        elif na == nb and len(na) >= 12:
            return e

    return None


def _get_wtr_sets(db: Database) -> tuple[set[str], set[str]]:
    wtr_gr: set[str] = set()
    wtr_norm: set[str] = set()
    for r in db.cache_conn.execute(
        "SELECT goodreads_book_id, norm_key FROM goodreads_want_to_read"
    ).fetchall():
        if r["goodreads_book_id"]:
            wtr_gr.add(str(r["goodreads_book_id"]).strip())
        if r["norm_key"]:
            wtr_norm.add(str(r["norm_key"]).strip())
    for r in db.cache_conn.execute(
        "SELECT goodreads_id, normalized_key FROM book_candidates WHERE source = 'tbr'"
    ).fetchall():
        if r["goodreads_id"]:
            wtr_gr.add(str(r["goodreads_id"]).strip())
        if r["normalized_key"]:
            wtr_norm.add(str(r["normalized_key"]).strip())
    return wtr_gr, wtr_norm


def _get_wtr_and_archive_sets(db: Database) -> tuple[set[str], set[str], set[str]]:
    wtr_gr, wtr_norm = _get_wtr_sets(db)
    arch_norm: set[str] = set()
    for r in db.cache_conn.execute("SELECT title, author FROM downloaded_books").fetchall():
        nk = db.normalize_book_key(r["title"], r["author"])
        if nk:
            arch_norm.add(nk)
    return wtr_gr, wtr_norm, arch_norm


def record_auto_fetch_attempt(
    db: Database,
    *,
    candidate_id: int,
    normalized_key: str,
    feed_source: str,
    score: float,
    status: str,
    md5: str = "",
    job_id: str = "",
    matched_title: str = "",
    matched_author: str = "",
    matched_format: str = "",
    note: str = "",
) -> None:
    now = utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                """
                INSERT INTO discovery_auto_fetches (
                    candidate_id, normalized_key, feed_source, score, status,
                    md5, job_id, matched_title, matched_author, matched_format,
                    note, attempted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(candidate_id) DO UPDATE SET
                    normalized_key = excluded.normalized_key,
                    feed_source = excluded.feed_source,
                    score = excluded.score,
                    status = excluded.status,
                    md5 = excluded.md5,
                    job_id = excluded.job_id,
                    matched_title = excluded.matched_title,
                    matched_author = excluded.matched_author,
                    matched_format = excluded.matched_format,
                    note = excluded.note,
                    attempted_at = excluded.attempted_at
                """,
                (
                    int(candidate_id),
                    str(normalized_key or "").strip(),
                    str(feed_source or "").strip(),
                    float(score or 0.0),
                    str(status or "queued").strip(),
                    str(md5 or "").strip().lower(),
                    str(job_id or "").strip(),
                    str(matched_title or "").strip()[:240],
                    str(matched_author or "").strip()[:160],
                    str(matched_format or "").strip().lower()[:16],
                    str(note or "").strip()[:240],
                    now,
                ),
            )


def get_auto_fetch_map(db: Database) -> dict[int, dict[str, Any]]:
    rows = db.cache_conn.execute("SELECT * FROM discovery_auto_fetches").fetchall()
    return {
        int(r["candidate_id"]): {
            "candidate_id": int(r["candidate_id"]),
            "normalized_key": str(r["normalized_key"] or ""),
            "feed_source": str(r["feed_source"] or ""),
            "score": round(float(r["score"] or 0.0), 1),
            "status": str(r["status"] or ""),
            "md5": str(r["md5"] or ""),
            "job_id": str(r["job_id"] or ""),
            "matched_title": str(r["matched_title"] or ""),
            "matched_author": str(r["matched_author"] or ""),
            "matched_format": str(r["matched_format"] or ""),
            "note": str(r["note"] or ""),
            "attempted_at": str(r["attempted_at"] or ""),
        }
        for r in rows
    }


def get_queued_auto_fetch_norm_keys(db: Database) -> set[str]:
    rows = db.cache_conn.execute(
        "SELECT normalized_key FROM discovery_auto_fetches WHERE status = 'queued' AND normalized_key != ''"
    ).fetchall()
    return {str(r[0]).strip() for r in rows if r[0]}


def list_auto_fetch_history(
    db: Database,
    limit: int = 50,
    *,
    active_jobs: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    archive_index = build_archive_index(db)
    rows = db.cache_conn.execute(
        """
        SELECT a.*, c.title AS candidate_title, c.author AS candidate_author
        FROM discovery_auto_fetches a
        LEFT JOIN book_candidates c ON c.id = a.candidate_id
        ORDER BY a.attempted_at DESC, a.candidate_id DESC
        LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        title = str(r["candidate_title"] or r["matched_title"] or "")
        author = str(r["candidate_author"] or r["matched_author"] or "")
        raw_af = {
            "status": str(r["status"] or ""),
            "md5": str(r["md5"] or ""),
            "job_id": str(r["job_id"] or ""),
        }
        in_archive = find_archive_book_match(
            archive_index,
            md5=raw_af["md5"],
            title=title,
            author=author,
        ) is not None
        eff_status = _reconcile_auto_fetch_status(
            raw_af, in_archive=in_archive, active_jobs=active_jobs
        )
        out.append(
            {
                "candidate_id": int(r["candidate_id"]),
                "title": title,
                "author": author,
                "feed_source": str(r["feed_source"] or ""),
                "score": round(float(r["score"] or 0.0), 1),
                "status": eff_status,
                "md5": raw_af["md5"],
                "job_id": raw_af["job_id"],
                "matched_title": str(r["matched_title"] or ""),
                "matched_author": str(r["matched_author"] or ""),
                "matched_format": str(r["matched_format"] or ""),
                "note": str(r["note"] or ""),
                "attempted_at": str(r["attempted_at"] or ""),
            }
        )
    return out


def update_auto_fetch_by_job_id(
    db: Database,
    job_id: str,
    *,
    status: str,
    note: str = "",
) -> int:
    """Sync background download job completion/failure back to discovery_auto_fetches."""
    clean_job_id = str(job_id or "").strip()
    if not clean_job_id:
        return 0
    now = utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            cur = db.cache_conn.execute(
                """
                UPDATE discovery_auto_fetches
                SET status = ?, note = ?, attempted_at = ?
                WHERE job_id = ?
                """,
                (str(status or "failed").strip(), str(note or "").strip()[:240], now, clean_job_id),
            )
            return int(cur.rowcount or 0)


def _is_job_actively_queued(af: dict[str, Any], active_jobs: Optional[list[dict[str, Any]]]) -> bool:
    if active_jobs is None:
        return True
    job_id = str(af.get("job_id") or "").strip()
    md5 = str(af.get("md5") or "").strip().lower()
    for j in active_jobs:
        if not isinstance(j, dict):
            continue
        if str(j.get("job_type") or "") not in ("download", "convert"):
            continue
        if str(j.get("status") or "") not in ("queued", "running"):
            continue
        if job_id and str(j.get("id") or "").strip() == job_id:
            return True
        if md5 and str(j.get("md5") or "").strip().lower() == md5:
            return True
    return False


def _reconcile_auto_fetch_status(
    af: Optional[dict[str, Any]],
    *,
    in_archive: bool,
    active_jobs: Optional[list[dict[str, Any]]],
) -> str:
    if not af:
        return ""
    raw_status = str(af.get("status") or "").strip()
    if in_archive and raw_status in ("queued", "downloaded"):
        return "downloaded"
    if raw_status == "queued" and active_jobs is not None and not _is_job_actively_queued(af, active_jobs):
        return "failed"
    return raw_status


def clear_auto_fetch_not_found(
    db: Database,
    *,
    active_jobs: Optional[list[dict[str, Any]]] = None,
) -> int:
    archive_index = build_archive_index(db)
    rows = db.cache_conn.execute("SELECT * FROM discovery_auto_fetches").fetchall()
    delete_ids: list[int] = []
    for r in rows:
        st = str(r["status"] or "")
        if st in ("not_found", "error", "failed"):
            delete_ids.append(int(r["candidate_id"]))
        elif st == "queued" and active_jobs is not None:
            af_dict = {"job_id": str(r["job_id"] or ""), "md5": str(r["md5"] or "")}
            in_arch = find_archive_book_match(
                archive_index,
                md5=str(r["md5"] or ""),
                title=str(r["matched_title"] or ""),
                author=str(r["matched_author"] or ""),
            ) is not None
            if not in_arch and not _is_job_actively_queued(af_dict, active_jobs):
                delete_ids.append(int(r["candidate_id"]))
    if not delete_ids:
        return 0
    placeholders = ",".join("?" for _ in delete_ids)
    with db._write_lock:
        with db.cache_conn:
            cur = db.cache_conn.execute(
                f"DELETE FROM discovery_auto_fetches WHERE candidate_id IN ({placeholders})",
                tuple(delete_ids),
            )
            return int(cur.rowcount or 0)


def get_recommendation_feed(
    db: Database,
    feed_type: str,
    *,
    language: Optional[str] = None,
    max_pages: Optional[int] = None,
    limit: int = 60,
    active_jobs: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    cfg = get_discovery_config(db, include_secrets=False)
    blocked_authors = {a.lower() for a in cfg["blocked_authors"]}
    blocked_genres = {g.lower() for g in cfg["blocked_genres"]}
    excl_index = get_exclusion_index(db)
    wtr_gr, wtr_norm = _get_wtr_sets(db)
    wtr_rating_index = _build_wtr_rating_index(db)
    archive_index = build_archive_index(db)
    af_map = get_auto_fetch_map(db)
    lang_filter = normalize_lang_code(language) if language and language.lower() != "all" else ""
    apply_preferred_langs = (
        not lang_filter
        and feed_type == "for_you"
        and (language or "").strip().lower() != "all"
    )
    preferred_set = set(cfg["preferred_languages"]) if apply_preferred_langs else set()

    pref_langs_order = list(cfg["preferred_languages"])
    pref_rank_map = {code: idx for idx, code in enumerate(pref_langs_order)}
    raw_rows = db.cache_conn.execute(
        """
        SELECT r.rerank_score, r.reasoning, r.match_reason, r.is_wildcard_rescue, r.updated_at AS rec_updated_at,
               c.*
        FROM book_recommendations r
        JOIN book_candidates c ON c.id = r.candidate_id
        WHERE r.feed_type = ?
        """,
        (feed_type,),
    ).fetchall()
    rows = sorted(
        raw_rows,
        key=lambda r: (
            -float(r["rerank_score"] or 0.0),
            pref_rank_map.get(normalize_lang_code(str(r["language"] or "")), len(pref_rank_map)),
            0 if r["is_wildcard_rescue"] else 1,
            int(r["id"]),
        ),
    )

    seen_hc: set[str] = set()
    seen_ol: set[str] = set()
    seen_gr: set[str] = set()
    seen_canon: set[str] = set()

    items: list[dict[str, Any]] = []
    for row in rows:
        cand = _candidate_row_to_dict(row)
        gr_id = cand["goodreads_id"]
        hc_id = cand["hardcover_id"]
        ol_key = cand["openlibrary_key"]
        nk = cand["normalized_key"]
        if is_candidate_excluded(cand, excl_index):
            continue
        if _is_candidate_blocked(cand, blocked_authors, blocked_genres):
            continue
        if lang_filter and not matches_explicit_language_filter(cand, lang_filter):
            continue
        if apply_preferred_langs and not is_candidate_language_allowed(cand, preferred_set):
            continue
        if max_pages is not None and max_pages > 0 and cand["pages"] > 0 and cand["pages"] > max_pages:
            continue
        c_keys = canonical_work_keys(cand.get("title", ""), cand.get("author", ""))
        if (
            (hc_id and hc_id in seen_hc)
            or (ol_key and ol_key in seen_ol)
            or (gr_id and gr_id in seen_gr)
            or (c_keys and (c_keys & seen_canon))
        ):
            continue
        if hc_id:
            seen_hc.add(hc_id)
        if ol_key:
            seen_ol.add(ol_key)
        if gr_id:
            seen_gr.add(gr_id)
        if c_keys:
            seen_canon.update(c_keys)
        cand["rerank_score"] = round(float(row["rerank_score"] or 0.0), 1)
        cand["reasoning"] = str(row["reasoning"] or "")
        cand["match_reason"] = str(row["match_reason"] or "")
        cand["is_wildcard_rescue"] = bool(row["is_wildcard_rescue"])
        cand["updated_at"] = str(row["rec_updated_at"] or cand["updated_at"])
        cand["in_want_to_read"] = bool((gr_id and gr_id in wtr_gr) or (nk and nk in wtr_norm))
        _hydrate_feed_item_rating(cand, wtr_rating_index)
        af = af_map.get(int(cand["id"]))
        af_md5 = str(af["md5"]) if af else ""
        cand["in_archive"] = find_archive_book_match(
            archive_index, md5=af_md5, title=cand.get("title", ""), author=cand.get("author", "")
        ) is not None
        cand["auto_fetch_status"] = _reconcile_auto_fetch_status(
            af, in_archive=cand["in_archive"], active_jobs=active_jobs
        )
        cand["auto_fetch_at"] = str(af["attempted_at"]) if af else ""
        cand.pop("raw_context", None)
        items.append(cand)
        if len(items) >= limit:
            break
    return items


# ---------------------------------------------------------------------
# Concept Hunters ("Bog-Jagter")
# ---------------------------------------------------------------------


def _hunt_row_to_dict(db: Database, row: sqlite3.Row) -> dict[str, Any]:
    hunt_id = int(row["id"])
    cfg = get_discovery_config(db, include_secrets=False)
    blocked_authors = {a.lower() for a in cfg["blocked_authors"]}
    blocked_genres = {g.lower() for g in cfg["blocked_genres"]}
    excl_index = get_exclusion_index(db)
    hunt_langs = normalize_preferred_languages(_parse_json_list(row["languages_json"]) or cfg["preferred_languages"])
    hunt_langs_set = set(hunt_langs)
    hunt_lang_rank = {code: idx for idx, code in enumerate(hunt_langs)}
    match_rows = db.cache_conn.execute(
        """
        SELECT m.concept_score, m.combined_score, c.*
        FROM book_hunt_matches m
        JOIN book_candidates c ON c.id = m.candidate_id
        WHERE m.hunt_id = ?
        """,
        (hunt_id,),
    ).fetchall()
    evaluated_count = len(match_rows)
    sorted_match_rows = sorted(
        match_rows,
        key=lambda mr: (
            -float(mr["combined_score"] or 0.0),
            -float(mr["concept_score"] or 0.0),
            hunt_lang_rank.get(normalize_lang_code(str(mr["language"] or "")), len(hunt_lang_rank)),
            int(mr["id"]),
        ),
    )
    seen_hc: set[str] = set()
    seen_ol: set[str] = set()
    seen_gr: set[str] = set()
    seen_canon: set[str] = set()
    match_count = 0
    for mr in sorted_match_rows:
        if float(mr["concept_score"] or 0.0) < 60.0:
            continue
        cand = _candidate_row_to_dict(mr)
        if is_candidate_excluded(cand, excl_index):
            continue
        if _is_candidate_blocked(cand, blocked_authors, blocked_genres):
            continue
        if not is_candidate_language_allowed(cand, hunt_langs_set):
            continue
        hc_id = cand["hardcover_id"]
        ol_key = cand["openlibrary_key"]
        gr_id = cand["goodreads_id"]
        c_keys = canonical_work_keys(cand.get("title", ""), cand.get("author", ""))
        if (
            (hc_id and hc_id in seen_hc)
            or (ol_key and ol_key in seen_ol)
            or (gr_id and gr_id in seen_gr)
            or (c_keys and (c_keys & seen_canon))
        ):
            continue
        if hc_id:
            seen_hc.add(hc_id)
        if ol_key:
            seen_ol.add(ol_key)
        if gr_id:
            seen_gr.add(gr_id)
        if c_keys:
            seen_canon.update(c_keys)
        match_count += 1
    return {
        "id": hunt_id,
        "name": str(row["name"]),
        "description": str(row["description"]),
        "seed_authors": _parse_json_list(row["seed_authors_json"]),
        "seed_shelves": _parse_json_list(row["seed_shelves_json"]),
        "languages": hunt_langs,
        "last_run_at": row["last_run_at"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "match_count": match_count,
        "evaluated_count": evaluated_count,
    }


def list_hunts(db: Database) -> list[dict[str, Any]]:
    rows = db.cache_conn.execute("SELECT * FROM book_hunts ORDER BY id ASC").fetchall()
    return [_hunt_row_to_dict(db, r) for r in rows]


def get_hunt(db: Database, hunt_id: int) -> Optional[dict[str, Any]]:
    row = db.cache_conn.execute("SELECT * FROM book_hunts WHERE id = ?", (int(hunt_id),)).fetchone()
    return _hunt_row_to_dict(db, row) if row else None


def create_hunt(
    db: Database,
    *,
    name: str,
    description: str,
    seed_authors: Optional[list[str]] = None,
    seed_shelves: Optional[list[str]] = None,
    languages: Optional[list[str]] = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    cleaned_langs = [normalize_lang_code(x) for x in (languages or []) if normalize_lang_code(x)]
    if not cleaned_langs:
        cleaned_langs = list(get_discovery_config(db, include_secrets=False)["preferred_languages"])
    langs = normalize_preferred_languages(cleaned_langs)
    with db._write_lock:
        with db.cache_conn:
            cur = db.cache_conn.execute(
                """
                INSERT INTO book_hunts (
                    name, description, seed_authors_json, seed_shelves_json,
                    languages_json, last_run_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    name.strip(),
                    description.strip(),
                    json.dumps(_clean_string_list(seed_authors), ensure_ascii=False),
                    json.dumps(_clean_string_list(seed_shelves), ensure_ascii=False),
                    json.dumps(langs, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            hid = int(cur.lastrowid)
    return get_hunt(db, hid) or {}


def update_hunt(
    db: Database,
    hunt_id: int,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    seed_authors: Optional[list[str]] = None,
    seed_shelves: Optional[list[str]] = None,
    languages: Optional[list[str]] = None,
) -> Optional[dict[str, Any]]:
    now = utc_now_iso()
    with db._write_lock:
        existing = db.cache_conn.execute("SELECT * FROM book_hunts WHERE id = ?", (int(hunt_id),)).fetchone()
        if existing is None:
            return None
        new_name = name.strip() if name is not None else str(existing["name"])
        new_desc = description.strip() if description is not None else str(existing["description"])
        new_authors = (
            _clean_string_list(seed_authors)
            if seed_authors is not None
            else _parse_json_list(existing["seed_authors_json"])
        )
        new_shelves = (
            _clean_string_list(seed_shelves)
            if seed_shelves is not None
            else _parse_json_list(existing["seed_shelves_json"])
        )
        cfg_pref = list(get_discovery_config(db, include_secrets=False)["preferred_languages"])
        if languages is not None:
            cleaned = [normalize_lang_code(x) for x in languages if normalize_lang_code(x)]
            new_langs = normalize_preferred_languages(cleaned if cleaned else cfg_pref)
        else:
            new_langs = normalize_preferred_languages(_parse_json_list(existing["languages_json"]) or cfg_pref)
        desc_changed = new_desc != str(existing["description"])
        with db.cache_conn:
            if desc_changed:
                db.cache_conn.execute("DELETE FROM book_hunt_matches WHERE hunt_id = ?", (int(hunt_id),))
            db.cache_conn.execute(
                """
                UPDATE book_hunts SET
                    name = ?,
                    description = ?,
                    seed_authors_json = ?,
                    seed_shelves_json = ?,
                    languages_json = ?,
                    last_run_at = CASE WHEN ? THEN NULL ELSE last_run_at END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_name,
                    new_desc,
                    json.dumps(new_authors, ensure_ascii=False),
                    json.dumps(new_shelves, ensure_ascii=False),
                    json.dumps(new_langs, ensure_ascii=False),
                    1 if desc_changed else 0,
                    now,
                    int(hunt_id),
                ),
            )
    return get_hunt(db, hunt_id)


def delete_hunt(db: Database, hunt_id: int) -> bool:
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute("DELETE FROM book_hunt_matches WHERE hunt_id = ?", (int(hunt_id),))
            cur = db.cache_conn.execute("DELETE FROM book_hunts WHERE id = ?", (int(hunt_id),))
    return cur.rowcount > 0


def upsert_hunt_match(
    db: Database,
    *,
    hunt_id: int,
    candidate_id: int,
    concept_score: float,
    taste_score: float,
    reasoning: str = "",
    evidence_summary: str = "",
    taste_match_reason: str = "",
) -> None:
    combined = round(0.45 * float(concept_score) + 0.55 * float(taste_score), 2)
    now = utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                """
                INSERT INTO book_hunt_matches (
                    hunt_id, candidate_id, concept_score, taste_score, combined_score,
                    reasoning, evidence_summary, taste_match_reason, evaluated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(hunt_id, candidate_id) DO UPDATE SET
                    concept_score = excluded.concept_score,
                    taste_score = excluded.taste_score,
                    combined_score = excluded.combined_score,
                    reasoning = excluded.reasoning,
                    evidence_summary = excluded.evidence_summary,
                    taste_match_reason = excluded.taste_match_reason,
                    evaluated_at = excluded.evaluated_at
                """,
                (
                    int(hunt_id),
                    int(candidate_id),
                    float(concept_score),
                    float(taste_score),
                    combined,
                    str(reasoning or "")[:300],
                    str(evidence_summary or "")[:240],
                    str(taste_match_reason or "")[:240],
                    now,
                ),
            )


def touch_hunt_last_run(db: Database, hunt_id: int) -> None:
    now = utc_now_iso()
    with db._write_lock:
        with db.cache_conn:
            db.cache_conn.execute(
                "UPDATE book_hunts SET last_run_at = ?, updated_at = ? WHERE id = ?",
                (now, now, int(hunt_id)),
            )


def get_hunt_feed(
    db: Database,
    hunt_id: int,
    *,
    language: Optional[str] = None,
    max_pages: Optional[int] = None,
    min_concept_score: float = 60.0,
    limit: int = 60,
    active_jobs: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    cfg = get_discovery_config(db, include_secrets=False)
    blocked_authors = {a.lower() for a in cfg["blocked_authors"]}
    blocked_genres = {g.lower() for g in cfg["blocked_genres"]}
    excl_index = get_exclusion_index(db)
    wtr_gr, wtr_norm = _get_wtr_sets(db)
    wtr_rating_index = _build_wtr_rating_index(db)
    archive_index = build_archive_index(db)
    af_map = get_auto_fetch_map(db)
    hunt_row = db.cache_conn.execute("SELECT languages_json FROM book_hunts WHERE id = ?", (int(hunt_id),)).fetchone()
    hunt_langs = normalize_preferred_languages(
        (_parse_json_list(hunt_row["languages_json"]) if hunt_row else []) or cfg["preferred_languages"]
    )
    hunt_lang_rank = {code: idx for idx, code in enumerate(hunt_langs)}
    lang_filter = normalize_lang_code(language) if language and language.lower() != "all" else ""
    apply_hunt_langs = not lang_filter and (language or "").strip().lower() != "all"
    hunt_langs_set = set(hunt_langs) if apply_hunt_langs else set()

    raw_rows = db.cache_conn.execute(
        """
        SELECT m.concept_score, m.taste_score, m.combined_score, m.reasoning,
               m.evidence_summary, m.taste_match_reason, m.evaluated_at,
               c.*
        FROM book_hunt_matches m
        JOIN book_candidates c ON c.id = m.candidate_id
        WHERE m.hunt_id = ? AND m.concept_score >= ?
        """,
        (int(hunt_id), float(min_concept_score)),
    ).fetchall()
    rows = sorted(
        raw_rows,
        key=lambda r: (
            -float(r["combined_score"] or 0.0),
            -float(r["concept_score"] or 0.0),
            hunt_lang_rank.get(normalize_lang_code(str(r["language"] or "")), len(hunt_lang_rank)),
            int(r["id"]),
        ),
    )

    seen_hc: set[str] = set()
    seen_ol: set[str] = set()
    seen_gr: set[str] = set()
    seen_canon: set[str] = set()

    items: list[dict[str, Any]] = []
    for row in rows:
        cand = _candidate_row_to_dict(row)
        gr_id = cand["goodreads_id"]
        hc_id = cand["hardcover_id"]
        ol_key = cand["openlibrary_key"]
        nk = cand["normalized_key"]
        if is_candidate_excluded(cand, excl_index):
            continue
        if _is_candidate_blocked(cand, blocked_authors, blocked_genres):
            continue
        if lang_filter and not matches_explicit_language_filter(cand, lang_filter):
            continue
        if apply_hunt_langs and not is_candidate_language_allowed(cand, hunt_langs_set):
            continue
        if max_pages is not None and max_pages > 0 and cand["pages"] > 0 and cand["pages"] > max_pages:
            continue
        c_keys = canonical_work_keys(cand.get("title", ""), cand.get("author", ""))
        if (
            (hc_id and hc_id in seen_hc)
            or (ol_key and ol_key in seen_ol)
            or (gr_id and gr_id in seen_gr)
            or (c_keys and (c_keys & seen_canon))
        ):
            continue
        if hc_id:
            seen_hc.add(hc_id)
        if ol_key:
            seen_ol.add(ol_key)
        if gr_id:
            seen_gr.add(gr_id)
        if c_keys:
            seen_canon.update(c_keys)
        cand["concept_score"] = round(float(row["concept_score"] or 0.0), 1)
        cand["taste_score"] = round(float(row["taste_score"] or 0.0), 1)
        cand["combined_score"] = round(float(row["combined_score"] or 0.0), 1)
        cand["rerank_score"] = cand["combined_score"]
        cand["reasoning"] = str(row["reasoning"] or "")
        cand["evidence_summary"] = str(row["evidence_summary"] or "")
        cand["taste_match_reason"] = str(row["taste_match_reason"] or "")
        cand["match_reason"] = cand["evidence_summary"] or cand["taste_match_reason"]
        cand["evaluated_at"] = str(row["evaluated_at"] or "")
        cand["in_want_to_read"] = bool((gr_id and gr_id in wtr_gr) or (nk and nk in wtr_norm))
        _hydrate_feed_item_rating(cand, wtr_rating_index)
        af = af_map.get(int(cand["id"]))
        af_md5 = str(af["md5"]) if af else ""
        cand["in_archive"] = find_archive_book_match(
            archive_index, md5=af_md5, title=cand.get("title", ""), author=cand.get("author", "")
        ) is not None
        cand["auto_fetch_status"] = _reconcile_auto_fetch_status(
            af, in_archive=cand["in_archive"], active_jobs=active_jobs
        )
        cand["auto_fetch_at"] = str(af["attempted_at"]) if af else ""
        cand.pop("raw_context", None)
        items.append(cand)
        if len(items) >= limit:
            break
    return items
