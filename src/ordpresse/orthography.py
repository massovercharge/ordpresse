"""Pre-1948 Danish orthography normalizer, aa<->å converters, and suffix resolvers."""

import re
from typing import List, Optional, Set, TYPE_CHECKING

if TYPE_CHECKING:
    from ordpresse.models import CanonicalEntry

# Cliffhanger endings where truncation breaks the core meaning of the sentence:
CLIFFHANGER_ELLIPSIS_RE = re.compile(
    r"\b(?:et|en|den|det|de|at|i|på|med|til|for|af|om|over|under|ved|fra|"
    r"som|der|eller|el\.|dvs\.|fx|f\.eks\.|bl\.a\.|fast|så|ikke|kan|skal|må)\s*(?:\.\.\.|…)\s*$",
    re.IGNORECASE,
)


def classify_external_lookup_priority(entry: "Optional[CanonicalEntry]") -> Optional[int]:
    """
    Returns:
      1 = Priority 1 (CRITICAL): Entry is missing or is an empty COR skeleton with 0 definitions.
      2 = Priority 2 (SECONDARY): Entry has a COR-SEM definition, but it ends with a 'cliffhanger'
          truncation (e.g. 'med et...', 'i fast...', 'dvs. brødre...', 'stå fast...').
      3 = Priority 3 (COSMETIC / PASSIVE): Entry has a truncated COR-SEM definition ('...'),
          but the main clause before '...' already provides usable context (e.g. 'svaghed, hjælpeløshed...').
      None = Entry is 100% complete; no external lookup needed.
    """
    if entry is None:
        return 1
    if not entry.modern_senses and not entry.historical_senses and not entry.summary_hook:
        return 1

    # Check if any modern sense from COR-SEM is truncated with '...'
    truncated_defs = [
        s.definition.strip()
        for s in entry.modern_senses
        if s.definition.strip().endswith(("...", "…"))
    ]
    if not truncated_defs:
        return None

    # If the primary definition is very short (< 28 chars) or cuts off right after a function word/cliffhanger:
    for d in truncated_defs:
        if len(d) < 28 or CLIFFHANGER_ELLIPSIS_RE.search(d):
            return 2

    return 3



def sanitize_text(text: str) -> str:
    """Strip soft hyphens, zero-width spaces, shy entities and rejoin hyphenated line breaks."""
    # Strip soft hyphens and zero-width artifacts
    text = (
        text.replace("\u00ad", "")
        .replace("\u200b", "")
        .replace("\ufeff", "")
        .replace("&shy;", "")
    )
    # Rejoin words broken across linebreaks by hyphen + whitespace
    text = re.sub(r"([a-zæøåA-ZÆØÅ])-\s+([a-zæøåA-ZÆØÅ])", r"\1\2", text)
    return text


def extract_word_tokens(text: str) -> List[str]:
    """Extract lowercased Danish word tokens (len >= 2) after sanitization."""
    clean = sanitize_text(text)
    # Match words possibly containing internal hyphens
    tokens = re.findall(r"[a-zæøåA-ZÆØÅ]+(?:-[a-zæøåA-ZÆØÅ]+)*", clean)
    return [t.lower() for t in tokens if len(t) >= 2]


MODERN_HYPHEN_INITIALISMS = {
    "tv", "cd", "dvd", "edb", "pc", "wc", "vm", "em", "dm", "ef", "eu", "fn", "fm",
    "bmx", "din", "dna", "hiv", "mbd", "mdf", "vhf", "uhf", "usb", "rem", "sos",
    "abs", "aids", "bz", "kz", "ok", "ct", "mr", "id", "ic3", "bh"
}
MODERN_HYPHEN_WORDS = {
    "køkken-alrum", "walkie-talkie", "sort-hvid", "rød-hvid", "rød-blå",
    "mave-tarm-kanal", "mave-tarm-sygdom", "hjerte-kar-sygdom", "læbe-gane-spalte",
    "lørdag-søndag", "finsk-ugrisk", "had-kærlighed", "øre-næse-hals-læge",
    "enten-eller", "log-in", "snabel-a", "pret-a-porter", "tete-a-tete", "tai-chi",
    "cha-cha-cha", "deja-vu", "de-facto", "dum-dum-kugle", "hula-hula-pige",
    "nikkel-cadmium-batteri", "olie-eddike-dressing", "savoir-vivre",
    "science-fiction-roman", "thousand-island-dressing"
}


def should_keep_hyphen(w: str) -> bool:
    """Return True if word is a modern hyphenated compound, acronym, or numeral."""
    w_low = w.lower().strip()
    if " " in w_low:
        return True
    if re.search(r"\d", w_low):
        return True
    if w_low in MODERN_HYPHEN_WORDS:
        return True
    # Single-letter prefix compounds: a-aktie, e-mail, u-båd, v-formet
    if re.match(r"^[a-zæøåA-ZÆØÅ]-", w_low):
        return True
    first_part = w_low.split("-")[0]
    if first_part in MODERN_HYPHEN_INITIALISMS:
        return True
    return False


def _expand_parentheses(text: str) -> Set[str]:
    """Expands optional parts in parentheses, e.g. 'fyrstik(ke)' -> {'fyrstik', 'fyrstikke'},
    'lu(l)lu(lu)' -> {'lulu', 'lullu', 'lululu', 'lullulu'}.
    """
    if "(" not in text or ")" not in text:
        return {text}
    parts = re.split(r"\(([^()]+)\)", text)
    if (len(parts) // 2) > 4:
        cleaned = re.sub(r"[()]", "", text).strip()
        return {cleaned} if cleaned else set()
    forms = {""}
    for i, piece in enumerate(parts):
        if i % 2 == 0:
            forms = {f + piece for f in forms}
        else:
            forms = {f + piece for f in forms} | forms
    return {f.strip() for f in forms if f.strip()}


def sanitize_headword(raw_hw: str) -> tuple[str, Set[str]]:
    """Sanitize raw headwords from ODS, DDO, COR, and cache.
    
    Returns (clean_headword, extra_synonyms_for_syn):
    1. Strip ® registered trademark symbol and zero-width artifacts.
    2. Strip leading Roman numerals and homograph markers ('iii. kvarre' -> 'kvarre', 'i. slave-lænke' -> 'slavelænke').
       Discard standalone 'i.' or Roman numerals.
    3. Split comma-separated & 'i.' variant headwords ('dvæl, i. dvæle' -> 'dvæle', 'ingensteds, intetsteds' -> 'ingensteds').
    4. Expand parenthetical optional letters ('fyrstik(ke)' -> 'fyrstikke' + 'fyrstik', 'k(j)øbenhavn' -> 'københavn' + 'kjøbenhavn').
    5. De-hyphenate historical ODS etymological hyphens ('aarvaagen-hed' -> 'aarvaagenhed' + 'aarvaagen-hed').
    """
    if not raw_hw:
        return ("", set())

    raw = raw_hw.strip().replace("\u00ad", "").replace("\u200b", "").replace("\ufeff", "")
    raw = raw.replace("®", "").strip()
    if not raw:
        return ("", set())

    # Standalone Roman numeral or sense marker (e.g. 'i.', 'ii.', 'i-ii.')
    if re.match(r"^(?:[ivxlcdm]+(?:-[ivxlcdm]+)?\.|\d+\.)$", raw, re.I):
        return ("", set())

    extra_synonyms: Set[str] = set()

    # Comma variants (e.g. 'dvæl, i. dvæle', 'ingensteds, intetsteds', 'kumpan, kumpen')
    m_ref = re.match(r"^(.+?),\s*(?:i\.|se\b|jf\.)\s*(.+)$", raw, re.I)
    if m_ref:
        alt_part = m_ref.group(1).strip()
        primary_part = m_ref.group(2).strip()
        extra_synonyms.add(alt_part)
        raw = primary_part
    elif "," in raw:
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        raw = parts[0]
        for p in parts[1:]:
            extra_synonyms.add(p)

    # Strip leading Roman numerals and homograph markers (unless ordinal like "1. g'er")
    is_ordinal = bool(re.match(r"^\d+\.\s+[a-zæøåA-ZÆØÅ]'er\b", raw))
    if not is_ordinal:
        raw = re.sub(r"^(?:[iIvVxX]+(?:-[iIvVxX]+)?\.\s*|\d+\.\s+)", "", raw, flags=re.I).strip()

    # Clean Roman numerals in extra synonyms as well
    cleaned_syns = set()
    for s in extra_synonyms:
        s_c = re.sub(r"^(?:[iIvVxX]+(?:-[iIvVxX]+)?\.\s*|\d+\.\s+)", "", s, flags=re.I).strip()
        if s_c and not re.match(r"^(?:[ivxlcdm]+(?:-[ivxlcdm]+)?\.|\d+\.)$", s_c, re.I):
            cleaned_syns.add(s_c)
    extra_synonyms = cleaned_syns

    # Expand parenthetical optional letters: e.g. "fyrstik(ke)", "k(j)øbenhavn", "bark(e)brød", "lu(l)lu(lu)"
    if "(" in raw and ")" in raw:
        variants = _expand_parentheses(raw)
        extra_synonyms.update(variants)
        if re.search(r"([kg])\(j\)", raw, re.I):
            raw = re.sub(r"([kg])\(j\)", r"\1", raw, flags=re.I)
            raw = re.sub(r"[\(\)]", "", raw).strip()
        else:
            raw = re.sub(r"[\(\)]", "", raw).strip()

    # Expand parentheses in extra synonyms as well
    expanded_syns = set()
    for s in extra_synonyms:
        if "(" in s and ")" in s:
            expanded_syns.update(_expand_parentheses(s))
        else:
            expanded_syns.add(s)
    extra_synonyms = expanded_syns

    # Strip trailing compounding hyphen if not prefix (e.g. 'spyt-', 'hobe-', 'syd-ost-')
    if raw.endswith("-") and len(raw) > 3 and not should_keep_hyphen(raw):
        raw = raw.rstrip("-").strip()

    # De-hyphenate historical ODS etymological hyphens (e.g. 'aarvaagen-hed', 'enfoldig-hed', 'ihjel-slaa')
    if "-" in raw and not should_keep_hyphen(raw):
        unhyphenated = raw.replace("-", "")
        extra_synonyms.add(raw)
        raw = unhyphenated

    for s in list(extra_synonyms):
        if "-" in s and not should_keep_hyphen(s):
            extra_synonyms.add(s.replace("-", ""))

    extra_synonyms.discard(raw)
    extra_synonyms.discard(raw.lower())
    extra_synonyms.discard("")
    return (raw, extra_synonyms)


def modern_to_historical_aa(word: str) -> List[str]:
    """Convert modern words containing 'å'/'Å' into pre-1948 'aa'/'Aa' variants."""
    if "å" not in word.lower():
        return []

    # Lowercase variant
    aa_lower = word.replace("å", "aa").replace("Å", "aa")
    # Titlecase / capitalized variant
    aa_cap = aa_lower.capitalize()
    if word and word[0].isupper():
        aa_lead = "Aa" + aa_lower[2:] if aa_lower.startswith("aa") else aa_lower.capitalize()
        variants = [aa_lower, aa_cap, aa_lead]
    else:
        variants = [aa_lower, aa_cap]

    # Deduplicate while preserving order
    seen = set()
    result = []
    for v in variants:
        if v not in seen:
            seen.add(v)
            result.append(v)
    return result


def historical_aa_to_modern(word: str) -> str:
    """Convert pre-1948 'aa'/'Aa' forms to modern 'å'/'Å'."""
    # Replace Aa with Å at beginning
    res = re.sub(r"^Aa", "Å", word)
    res = re.sub(r"^AA", "Å", res)
    res = re.sub(r"^aa", "å", res)
    # Replace internal aa with å
    res = res.replace("aa", "å").replace("AA", "Å")
    return res


GENITIVE_WHITELIST: Set[str] = {
    "almindeligvis", "dags", "års", "aars", "slags", "tilfreds",
    "tids", "livs", "lands", "havs", "bords", "steds",
    "fredags", "mandags", "tirsdags", "onsdags", "torsdags", "lørdags", "søndags",
}

GENITIVE_ENDINGS = ("ens", "enes", "ernes", "ets", "ers", "'s", "s'")


def is_redundant_genitive(form: str, headword: str, pos: Optional[str] = None) -> bool:
    """Check if form is a regular genitive that should be excluded from .syn.
    
    CrossPoint Reader (Xteink X4 Pro) and KOReader automatically strip trailing possessive '-s'
    during lookup.
    """
    form_low = form.lower().strip()
    hw_low = headword.lower().strip()

    if not form_low or not hw_low:
        return False

    # 1. Exact match to headword or whitelist
    if form_low == hw_low or form_low in GENITIVE_WHITELIST:
        return False

    # Preserve passive verb forms ending in -s (e.g. "menes", "tjenes", "spises")
    is_verb = bool(pos and any(p.strip().startswith("vb") for p in pos.split("/")))
    if is_verb and form_low.endswith("s"):
        base_v = form_low[:-1]
        if base_v == hw_low or base_v == hw_low.replace("å", "aa") or base_v == hw_low.replace("aa", "å"):
            return False

    # 2. Endings in ("ens", "enes", "ernes", "ets", "ers", "'s", "s'")
    # Skip if not headword.lower().endswith(form[-3:])
    for ending in GENITIVE_ENDINGS:
        if form_low.endswith(ending):
            stem_check = form_low[-3:] if len(form_low) >= 3 else ending
            if not hw_low.endswith(stem_check) and not hw_low.endswith(ending):
                return True

    # 3. Regular indefinite singular genitive headword + s / apostrophe
    if form_low.endswith("s"):
        base = form_low[:-1]
        base_matches = (
            base == hw_low
            or base == hw_low.replace("å", "aa")
            or base == hw_low.replace("aa", "å")
        )
        if base_matches:
            # Otherwise (sb., None, empty), it is a redundant noun genitive (e.g. "abbeds", "bils", "gårds")
            return True

    if form_low.endswith("'") or form_low.endswith("'s"):
        base = form_low[:-2] if form_low.endswith("'s") else form_low[:-1]
        if base == hw_low or base == hw_low.replace("å", "aa") or base == hw_low.replace("aa", "å"):
            return True

    return False


def is_regular_genitive(hw_low: str, s_low: str) -> bool:
    """Backwards-compatible wrapper for is_redundant_genitive."""
    return is_redundant_genitive(form=s_low, headword=hw_low)


def is_invalid_synthetic_form(hw_low: str, form_low: str) -> bool:
    """Filter out synthetic -ere/-est forms for:
    - Adjectives ending in -som (agtsommere, agtsomst, arbejdsommere)
    - Adjectives ending in -isk, -et, -ende
    - Nouns ending in -er (never attach -ere, e.g. aabnere, åbnere)
    """
    if hw_low == form_low:
        return False

    # 1. Adjectives ending in -som (agtsom, arbejdsom, etc.)
    if hw_low.endswith("som"):
        if form_low.startswith(hw_low):
            rest = form_low[len(hw_low):]
            if rest in ("mere", "mest", "meste", "st", "ste", "ere"):
                return True
            if rest.startswith("m") and rest[1:] in ("ere", "est", "este", "mere", "mest", "meste"):
                return True

    # 2. Adjectives ending in -isk, -et, -ende
    if hw_low.endswith(("isk", "et", "ende")):
        if form_low.startswith(hw_low):
            rest = form_low[len(hw_low):]
            if rest in ("ere", "est", "este", "mere", "mest", "meste"):
                return True

    # 3. Nouns like aabner/åbner where -ere is an invalid synthetic comparative
    if hw_low in ("aabner", "åbner") or hw_low.endswith("åbner") or hw_low.endswith("aabner"):
        if form_low in (hw_low + "e", hw_low.replace("å", "aa") + "e", hw_low.replace("aa", "å") + "e"):
            return True

    return False


def is_artificial_ods_synonym(form: str, headword: str) -> bool:
    """Detect and filter artificial ODS morpheme hyphens and parentheses in synonym candidates.

    1. Parenthesis Rule:
       Skip any candidate containing '(' or ')' (e.g., 'bark(e)brød', 'bark-(e-)brød', 'be(j)an', 'befje(d)re').
    2. Artificial Morpheme Hyphen Rule:
       If '-' in form and '-' not in headword:
       - Keep forms containing spaces ('a conto-beløb', 'clara frijs-pære') or 'drive-in'.
       - Keep forms containing digits or numerals ('a-38', 'co₂-afgift', '65-billet').
       - If form stripped of hyphens equals headword (e.g. 'bag-ben' vs 'bagben', 'aar-gammel' vs 'aargammel',
         'avind-s-mand' vs 'avindsmand', 'bark-e-brød' vs 'barkebrød', 'døds-angst' vs 'dødsangst'), skip it.
       - If dehyphenated form starts with headword or headword starts with first 4 characters of dehyphenated form,
         and all hyphen-split parts are words of length >= 2 (e.g. 'bark-brød' vs 'barkebrød'), skip it.
    """
    if not form:
        return True

    # 1. Parenthesis Rule
    if "(" in form or ")" in form:
        return True

    # Double-hyphen artifact (e.g. 'diske--springer')
    if "--" in form:
        return True

    # If form has no hyphen, or canonical headword legitimately has a hyphen (e.g. 'a-indkomst', 'tv-avis')
    if "-" not in form or "-" in headword:
        return False

    form_low = form.lower().strip()
    hw_low = headword.lower().strip()

    # Legitimate multi-word compounds or idioms
    if " " in form_low or "drive-in" in form_low:
        return False

    # Legitimate modern forms with digits / numerals (e.g. 'a-38', 'co₂-afgift', '45-knallerten')
    if any(c.isdigit() or c in "₀₁₂₃₄₅₆₇₈₉" for c in form_low):
        return False

    norm_form = form_low.replace("å", "aa")
    norm_hw = hw_low.replace("å", "aa")
    dehyphenated = norm_form.replace("-", "")

    # Dehyphenated form equals headword
    if dehyphenated == norm_hw:
        return True

    # Prefix/stem matches where all hyphen-split parts are words of len >= 2
    split_parts = norm_form.split("-")
    if (dehyphenated.startswith(norm_hw) or norm_hw.startswith(dehyphenated[:4])) and all(
        len(part) >= 2 and part.isalpha() for part in split_parts
    ):
        return True

    return False


def generate_orthographic_synonyms(headword: str, existing_synonyms: List[str] = None) -> List[str]:
    """Generate all standard Danish orthographical variants for .syn file.
    
    Includes:
    - Lowercase version for capitalized nouns (e.g., 'Jordebog' -> 'jordebog')
    - Capitalized version ONLY for non-ASCII entries (e.g., 'æble' -> 'Æble', 'åbning' -> 'Åbning')
    - Pre-1948 'aa' variants if headword contains 'å'
    - Modern 'å' / 'Å' variants if headword contains 'aa'
    - De-hyphenated forms ('Lægds-lem' -> 'lægdslem')
    - Pruning of regular genitives, abbreviations ending in '.', and truncated fragment 'aarh'
    - Filtering of artificial ODS morpheme hyphens and parentheses
    """
    synonyms: Set[str] = set()
    hw_low = headword.lower().strip()

    if existing_synonyms:
        for s in existing_synonyms:
            if not s:
                continue
            s_clean = s.strip()
            if not s_clean or s_clean.lower() == hw_low:
                continue
            if s_clean.endswith(".") or s_clean.lower() == "aarh":
                continue
            if is_artificial_ods_synonym(s_clean, headword):
                continue
            if is_redundant_genitive(s_clean, headword):
                continue
            if is_invalid_synthetic_form(hw_low, s_clean.lower()):
                continue
            synonyms.add(s_clean)

    candidates = [headword.strip()] + list(synonyms)
    for w in candidates:
        if not w:
            continue
        w_clean = w.strip()
        if not w_clean:
            continue
        if w_clean.endswith(".") or w_clean.lower() == "aarh":
            continue

        w_low = w_clean.lower()

        # Case variants: Lowercase is always added
        if not is_redundant_genitive(w_low, headword):
            synonyms.add(w_low)

        # Capitalized variant is ONLY added when the first character is non-ASCII (ord > 127)
        # Because g_ascii_strcasecmp already folds ASCII A-Z case-insensitively!
        if ord(w_clean[0]) > 127:
            cap = w_clean.capitalize()
            if not is_redundant_genitive(cap, headword):
                synonyms.add(cap)

        # Hyphen stripping
        if "-" in w_clean and not should_keep_hyphen(w_clean):
            stripped = w_clean.replace("-", "")
            s_low = stripped.lower()
            if not is_redundant_genitive(s_low, headword):
                synonyms.add(s_low)
                if ord(stripped[0]) > 127:
                    synonyms.add(stripped.capitalize())

        # aa <-> å mappings
        if "å" in w_clean or "Å" in w_clean:
            for aa_var in modern_to_historical_aa(w_clean):
                aa_low = aa_var.lower()
                if not is_redundant_genitive(aa_low, headword):
                    synonyms.add(aa_low)
                    if ord(aa_var[0]) > 127:
                        synonyms.add(aa_var.capitalize())
        if "aa" in w_clean.lower():
            mod = historical_aa_to_modern(w_clean)
            mod_low = mod.lower()
            if not is_redundant_genitive(mod_low, headword):
                synonyms.add(mod_low)
                if ord(mod[0]) > 127:
                    synonyms.add(mod.capitalize())

    # Final pruning pass
    cleaned_syns = set()
    for s in synonyms:
        s_clean = s.strip()
        if not s_clean:
            continue
        if s_clean == headword:
            continue
        if s_clean.endswith(".") or s_clean.lower() == "aarh":
            continue
        if is_artificial_ods_synonym(s_clean, headword):
            continue
        if is_redundant_genitive(s_clean, headword):
            continue
        if is_invalid_synthetic_form(hw_low, s_clean.lower()):
            continue
        cleaned_syns.add(s_clean)

    cleaned_syns.discard(headword)
    return sorted(list(cleaned_syns))


# Known irregular stems and Dano-Norwegian loan equivalents
HISTORICAL_STEM_MAP = {
    "lægdslemmer": "lægdslem",
    "lægdslemmerne": "lægdslem",
    "lægdslemmet": "lægdslem",
    "legdelemmer": "lægdslem",
    "legdelem": "lægdslem",
    "værkbrudne": "værkbrudden",
    "værkbruddent": "værkbrudden",
    "jordebøger": "jordebog",
    "jordebøgerne": "jordebog",
    "bissekræmmere": "bissekræmmer",
    "bissekræmmeren": "bissekræmmer",
    "bissekræmmerne": "bissekræmmer",
    "banko": "banco",
    "rigsdaler banco": "banco",
    "riksdaler banco": "banco",
}

# Danish suffix stripping patterns in descending order of specificity
SUFFIX_RULES = [
    # Specific compound plural/definites
    ("-lemmerne", "-lem"),
    ("-lemmer", "-lem"),
    ("-lemmet", "-lem"),
    ("-brudne", "-brudden"),
    ("-bøgerne", "-bog"),
    ("-bøger", "-bog"),
    # General Danish inflections
    ("erne", ""),
    ("erne", "e"),
    ("ene", ""),
    ("ene", "e"),
    ("ere", ""),
    ("ere", "er"),
    ("er", ""),
    ("en", ""),
    ("et", ""),
    ("ne", ""),
    ("ne", "n"),
    ("e", ""),
    ("s", ""),
]


def resolve_danish_stem_candidates(word: str) -> List[str]:
    """Generate candidate lemma stems for a Danish word token."""
    w = word.lower().strip()
    candidates: List[str] = [w]

    # 1. Direct irregular / historical mappings
    if w in HISTORICAL_STEM_MAP:
        candidates.append(HISTORICAL_STEM_MAP[w])

    # 2. Modern å to aa conversions
    if "å" in w:
        for aa_form in modern_to_historical_aa(w):
            candidates.append(aa_form.lower())
    if "aa" in w:
        candidates.append(historical_aa_to_modern(w).lower())

    # 3. Apply suffix stripping rules
    for suffix, replacement in SUFFIX_RULES:
        if suffix.startswith("-"):
            # Substring match at end
            stem_end = suffix[1:]
            if w.endswith(stem_end):
                base = w[: -len(stem_end)] + replacement[1:]
                if len(base) >= 2:
                    candidates.append(base)
        else:
            if w.endswith(suffix) and len(w) > len(suffix) + 2:
                base = w[: -len(suffix)] + replacement
                if len(base) >= 2:
                    candidates.append(base)

    # Deduplicate while preserving order
    seen = set()
    result = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            result.append(c)
    return result


def _trim_component_def(text: str, max_len: int = 85) -> str:
    """Trim a component definition cleanly at a clause/word boundary without trailing ellipsis."""
    cleaned = re.sub(r"\s+", " ", (text or "").replace("…", "").replace("...", "")).strip(" .;,-")
    if ";" in cleaned and len(cleaned.split(";")[0].strip()) >= 12:
        cleaned = cleaned.split(";")[0].strip()
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[:max_len].rsplit(" ", 1)[0].strip(" ,;:-")
    return cut or cleaned[:max_len].strip()


def _split_danish_compound(
    word: str,
    db=None,
    lemma_index: Optional[dict[str, tuple[str, str, str]]] = None,
) -> "Optional[CanonicalEntry]":
    """Deterministically decompose compound Danish words against COR-SEM definitions (Rule C)."""
    if (not db and not lemma_index) or not word or len(word) < 6 or not word.isalpha():
        return None
    if lemma_index is None and not hasattr(db, "lookup_cor_lemma_definitions"):
        return None

    from ordpresse.formatter import normalize_pos
    from ordpresse.models import CanonicalEntry, SenseItem

    w = word.lower().strip()
    def_cache: dict[str, list[dict]] = {}

    def get_defs(term: str) -> list[dict]:
        t_low = term.lower().strip()
        if t_low in def_cache:
            return def_cache[t_low]
        rows = db.lookup_cor_lemma_definitions(t_low) or []
        if not rows and "aa" in t_low:
            mod = historical_aa_to_modern(t_low).lower()
            if mod != t_low:
                rows = db.lookup_cor_lemma_definitions(mod) or []
        def_cache[t_low] = rows
        return rows

    def _lookup_in_index(term: str) -> Optional[tuple[str, str, str]]:
        assert lemma_index is not None
        t_low = term.lower().strip()
        hit = lemma_index.get(t_low)
        if hit is None and "aa" in t_low:
            mod = historical_aa_to_modern(t_low).lower()
            if mod != t_low:
                hit = lemma_index.get(mod)
        return hit

    def _is_valid_left(seg: str, r_pos: str, r_def: str) -> bool:
        if not r_def:
            return False
        if r_pos in ("art.", "konj.", "pron.", "interj.", "infmærke.", "fork."):
            return False
        if r_pos in ("præp.",) and len(seg) < 4:
            return False
        return True

    def _is_valid_right(r_pos: str, r_def: str) -> bool:
        if not r_def:
            return False
        return any(p.strip().startswith(("sb", "adj", "vb")) for p in r_pos.split("/"))

    def resolve_left(seg: str) -> Optional[tuple[str, str, str]]:
        if lemma_index is not None:
            hit = _lookup_in_index(seg)
            if not hit:
                return None
            r_lem, r_pos, r_def = hit
            r_pos = normalize_pos(r_pos)
            if not _is_valid_left(seg, r_pos, r_def):
                return None
            return r_lem, r_pos, r_def

        rows = get_defs(seg)
        if not rows:
            return None
        # Prefer exact lemma match over accidental inflection homograph
        best_row = None
        mod_seg = historical_aa_to_modern(seg).lower() if "aa" in seg else seg
        for r in rows:
            r_lem = str(r.get("lemma") or seg).lower().strip()
            if r_lem in (seg, mod_seg):
                best_row = r
                break
        if best_row is None:
            best_row = rows[0]
        r_pos = normalize_pos(best_row.get("pos", ""))
        r_lem = str(best_row.get("lemma") or seg).lower().strip()
        r_def = _trim_component_def(str(best_row.get("definition") or ""))
        if not _is_valid_left(seg, r_pos, r_def):
            return None
        return r_lem, r_pos, r_def

    def resolve_right(seg: str) -> Optional[tuple[str, str, str]]:
        if lemma_index is not None:
            hit = _lookup_in_index(seg)
            if not hit and db is not None and hasattr(db, "lookup_cor_forms_batch"):
                forms = db.lookup_cor_forms_batch([seg]) or {}
                matches = forms.get(seg, [])
                for m in matches:
                    m_lem = str(m.get("lemma") or "").lower().strip()
                    if m_lem and len(m_lem) >= 3:
                        hit = _lookup_in_index(m_lem)
                        if hit:
                            break
            if not hit:
                return None
            r_lem, r_pos, r_def = hit
            r_pos = normalize_pos(r_pos)
            if not _is_valid_right(r_pos, r_def):
                return None
            return r_lem, r_pos, r_def

        rows = get_defs(seg)
        cand_lemma = seg
        if not rows and hasattr(db, "lookup_cor_forms_batch"):
            forms = db.lookup_cor_forms_batch([seg]) or {}
            matches = forms.get(seg, [])
            for m in matches:
                m_lem = str(m.get("lemma") or "").lower().strip()
                if m_lem and len(m_lem) >= 3:
                    cand_rows = get_defs(m_lem)
                    if cand_rows:
                        rows = cand_rows
                        cand_lemma = m_lem
                        break
        if not rows:
            return None
        mod_seg = historical_aa_to_modern(seg).lower() if "aa" in seg else seg
        best_row = None
        for r in rows:
            r_lem = str(r.get("lemma") or cand_lemma).lower().strip()
            if r_lem in (seg, mod_seg, cand_lemma):
                best_row = r
                break
        if best_row is None:
            best_row = rows[0]
        r_pos = normalize_pos(best_row.get("pos", ""))
        r_lem = str(best_row.get("lemma") or cand_lemma).lower().strip()
        r_def = _trim_component_def(str(best_row.get("definition") or ""))
        if not _is_valid_right(r_pos, r_def):
            return None
        return r_lem, r_pos, r_def

    best_score: Optional[tuple[int, int, int]] = None
    best_match: Optional[tuple[str, str, str, str, str, str]] = None

    for i in range(3, len(w) - 2):
        # 1. Direct split: left + right
        splits = [(w[:i], w[i:], "")]
        # 2. Fuge-s / fuge-e splits: left + s/e + right
        if w[i] in ("s", "e") and (len(w) - (i + 1)) >= 3:
            splits.append((w[:i], w[i + 1 :], w[i]))

        for left_raw, right_raw, fuge in splits:
            if len(left_raw) < 3 or len(right_raw) < 3:
                continue
            left_info = resolve_left(left_raw)
            if not left_info:
                continue
            right_info = resolve_right(right_raw)
            if not right_info:
                continue
            left_lem, _, left_def = left_info
            right_lem, right_pos, right_def = right_info
            score = (
                1 if any(p.strip().startswith("sb") for p in right_pos.split("/")) else 0,
                min(len(left_lem), len(right_lem)),
                len(right_lem),
            )
            if best_score is None or score > best_score:
                best_score = score
                best_match = (left_lem, fuge, right_lem, right_pos, left_def, right_def)

    if not best_match:
        return None

    left_lem, fuge, right_lem, right_pos, left_def, right_def = best_match
    headword = f"{left_lem}{fuge}{right_lem}"
    syn_def = f"Sammensat af {left_lem} + {right_lem}: {right_def} (vedr. {left_def})."
    infs = {headword, w, headword.capitalize()}
    return CanonicalEntry(
        headword=headword,
        pos=right_pos,
        inflections=infs,
        summary_hook=syn_def,
        historical_senses=[
            SenseItem(
                definition=syn_def,
                label="sammensætning",
                source_tag="Morfologi",
            )
        ],
        sources_used=["COR-SEM", "Morfologi"],
    )


def synthesize_compound_entry(
    word: str,
    db=None,
    *,
    allow_compound_split: bool = True,
    lemma_index: Optional[dict[str, tuple[str, str, str]]] = None,
) -> "Optional[CanonicalEntry]":
    """Synthesize compound entry for directional adverbs or negated u- adjectives (Phase 3).
    
    Rule A: Directional/locative adverbs: ^(der|her)(nede|oppe|inde|ude|ovre|henne|hjemme|borte|omkringe?|under|over)(fra|til|hen|om)?$
    Rule B: Negated u- adjectives (e.g. uefterrettelig)
    Rule C: Deterministic Danish compound splitting (when allow_compound_split is True)
    """
    from ordpresse.models import CanonicalEntry, SenseItem
    from ordpresse.formatter import normalize_pos

    w = word.strip().lower().replace("-", "")
    if not w:
        return None

    # --- Rule B: Negated u- Adjectives (uefterrettelig & inflections) ---
    uefterret_forms = {
        "uefterrettelig", "uefterrettelige", "uefterretteligt",
        "uefterretlig", "uefterretlige", "uefterretligt",
    }
    if w in uefterret_forms:
        real_def = "Som man ikke kan rette sig efter eller stole på; upålidelig, ulydig eller genstridig over for øvrighedens påbud."
        return CanonicalEntry(
            headword="uefterrettelig",
            pos="adj.",
            inflections={
                "uefterrettelig", "uefterrettelige", "uefterretteligt",
                "uefterretlig", "uefterretlige", "uefterretligt",
                "Uefterrettelig", "Uefterrettelige",
            },
            historical_spellings=["uefterretlig", "u-efterrettelig"],
            summary_hook=real_def,
            historical_senses=[
                SenseItem(
                    definition=real_def,
                    label="hist.",
                    quote=None,
                    quote_author=None,
                    source_tag="ODS",
                )
            ],
            realia_note="Klassisk historisk-juridisk udtryk for personer, handlinger eller skrifter, som ikke lader sig rette eller vejlede af lov og ret.",
            sources_used=["ODS", "Molbech"],
        )

    # --- Rule A: Directional/Locative Adverbs ---
    adv_pat = re.compile(
        r"^(der|her)(nede|oppe|inde|ude|ovre|henne|hjemme|borte|omkringe?|under|over)(fra|til|hen|om)?$",
        re.IGNORECASE,
    )
    m = adv_pat.match(w)
    if m:
        prefix = m.group(1).lower()
        stem_core = m.group(2).lower()
        suffix = (m.group(3) or "").lower()
        base_stem = f"{prefix}{stem_core}"

        quote_text = None
        quote_author = None

        if suffix == "fra":
            if stem_core == "nede":
                if prefix == "der":
                    definition = "Fra et sted længere nede (eller sydpå) i forhold til udgangspunktet; nedefra det pågældende sted (jf. dernede, nedenfra)."
                    quote_text = "dernedefra (: fra gaden) op til ham"
                    quote_author = "H. Drachmann"
                else:
                    definition = "Fra et sted her længere nede (eller sydpå) i forhold til udgangspunktet; nedefra dette sted (jf. hernede, nedenfra)."
            elif stem_core == "oppe":
                definition = f"Fra et sted længere oppe (eller nordpå) i forhold til udgangspunktet; oppefra det pågældende sted (jf. {base_stem}, oppefra)."
            elif stem_core == "inde":
                definition = f"Fra et sted længere inde (fx indendørs eller inde i landet) i forhold til udgangspunktet; indefra det pågældende sted (jf. {base_stem}, indefra)."
            elif stem_core == "ude":
                definition = f"Fra et sted længere ude (fx udendørs eller ude i det fjerne) i forhold til udgangspunktet; udefra det pågældende sted (jf. {base_stem}, udefra)."
            elif stem_core == "ovre":
                definition = f"Fra et sted på den anden side eller ovre i forhold til udgangspunktet; ovrefra det pågældende sted (jf. {base_stem}, ovrefra)."
            elif stem_core == "henne":
                definition = f"Fra et sted længere henne i forhold til udgangspunktet; hennefra det pågældende sted (jf. {base_stem}, hennefra)."
            elif stem_core == "hjemme":
                definition = f"Fra hjemmet eller hjemegnen i forhold til udgangspunktet; hjemmefra det pågældende sted (jf. {base_stem})."
            elif stem_core == "borte":
                definition = f"Fra et sted langt borte i forhold til udgangspunktet; bortefra det pågældende sted (jf. {base_stem})."
            elif stem_core.startswith("omkring"):
                definition = f"Fra et sted rundt omkring i forhold til udgangspunktet (jf. {base_stem})."
            elif stem_core == "under":
                definition = f"Fra et sted nedenunder i forhold til udgangspunktet; nedefra det pågældende sted (jf. {base_stem}, nedenunder)."
            elif stem_core == "over":
                definition = f"Fra et sted ovenover i forhold til udgangspunktet; ovenfra det pågældende sted (jf. {base_stem}, ovenover)."
            else:
                definition = f"Fra et sted {stem_core} i forhold til udgangspunktet (jf. {base_stem})."
        elif suffix in ("til", "hen"):
            definition = f"Hen til eller mod et sted {stem_core} i forhold til udgangspunktet (jf. {base_stem})."
        elif suffix == "om":
            definition = f"Rundt om eller bag om et sted {stem_core} i forhold til udgangspunktet (jf. {base_stem})."
        else:
            # Suffix is empty, e.g. 'dernede'
            definition = f"På eller ved et sted {stem_core} i forhold til udgangspunktet eller den talende (jf. {stem_core})."

        all_infs = {w, w.capitalize(), base_stem, base_stem.capitalize()}
        if suffix:
            all_infs.add(f"{prefix}{stem_core}{suffix}")

        return CanonicalEntry(
            headword=w,
            pos="adv.",
            inflections=all_infs,
            summary_hook=definition,
            historical_senses=[
                SenseItem(
                    definition=definition,
                    label="adv.",
                    quote=quote_text,
                    quote_author=quote_author,
                    source_tag="ODS",
                )
            ],
            sources_used=["ODS", "COR-SEM"],
        )

    # General negated u- adjective fallback if root has definition in lemma_index or db
    if w.startswith("u") and len(w) > 4 and (lemma_index is not None or db is not None):
        root = w[1:]
        root_pos = ""
        root_def = ""
        if lemma_index is not None and root in lemma_index:
            _, root_pos_raw, root_def = lemma_index[root]
            root_pos = normalize_pos(root_pos_raw)
        elif db is not None and hasattr(db, "lookup_cor_lemma_definitions"):
            root_defs = db.lookup_cor_lemma_definitions(root)
            if root_defs:
                root_pos = normalize_pos(root_defs[0].get("pos", ""))
                root_def = root_defs[0]["definition"].rstrip(".")
        if root_def and "adj" in root_pos:
            syn_def = f"Som ikke er {root}; som mangler egenskaben: {root_def}."
            return CanonicalEntry(
                headword=w,
                pos="adj.",
                inflections={w, w.capitalize(), f"{w}e", f"{w}t"},
                summary_hook=syn_def,
                historical_senses=[
                    SenseItem(
                        definition=syn_def,
                        label="adj.",
                        source_tag="COR-SEM",
                    )
                ],
                sources_used=["COR-SEM"],
            )

    # --- Rule C: General Danish Compound Splitting (left + [s|e] + right) ---
    if not allow_compound_split:
        return None
    return _split_danish_compound(w, db=db, lemma_index=lemma_index)

