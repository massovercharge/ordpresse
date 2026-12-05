import re
import asyncio
from ordpresse.sources.rate_limiter import coordinator, ScrapeCoordinator
"""Pipeline orchestrator linking SQLite datasets, EPUB scanners, scrapers, and StarDict compiler."""

import copy
from dataclasses import dataclass
import logging
from pathlib import Path
import shutil
import uuid
import zipfile
from typing import Callable, List, Optional, Sequence, Union

from collections import Counter
import time

from ordpresse.config import (
    DEFAULT_AUTHOR,
    DEFAULT_BOOKNAME,
    DEFAULT_DESCRIPTION,
    MAX_ONLINE_SCRAPE_BATCH,
    MAX_SERVER_SCRAPE_BATCH,
    MIN_EPUB_WORD_FREQUENCY_FOR_SCRAPING,
    OUTPUT_DIR,
)
from ordpresse.db import Database
from ordpresse.epub_scanner import scan_epub_token_counts, scan_epub_tokens
from ordpresse.orthography import (
    _trim_component_def,
    classify_external_lookup_priority,
    generate_orthographic_synonyms,
    historical_aa_to_modern,
    sanitize_headword,
    synthesize_compound_entry,
)
from ordpresse.formatter import normalize_pos, render_canonical_html
from ordpresse.models import CanonicalEntry, SenseItem
from ordpresse.synthesizer import is_valid_canonical_entry
from ordpresse.sources.ddo_scraper import DDOScraper, DDOScraperRateLimitError
from ordpresse.sources.molbech_1859 import (
    MOLBECH_1859_ENTRIES,
    get_molbech_1859_entry,
)
from ordpresse.sources.nordic_1800s import (
    NORDIC_1800S_ENTRIES,
    enrich_canonical_entry_with_historical,
    get_nordic_1800s_entry,
)
from ordpresse.sources.ods_scraper import ODSScraperRateLimitError
from ordpresse.stardict_writer import StarDictEntry, StarDictWriter

logger = logging.getLogger(__name__)


def fmt_da(n: int) -> str:
    """Format integer with Danish thousand separator '.' (e.g. 13164 -> '13.164')."""
    return f"{n:,}".replace(",", ".")


@dataclass
class BuildResult:
    build_id: str
    bookname: str
    entry_count: int
    synonym_count: int
    output_dir: Path
    zip_path: Path
    files: dict[str, Path]
    coverage_report: Optional[dict] = None


def _prune_old_build_dirs(output_dir: Path, keep: int, preserve_dir: Path) -> None:
    """Keep at most `keep` most recent build_* directories in output_dir."""
    if keep <= 0 or not output_dir.exists():
        return
    dirs = [d for d in output_dir.glob("build_*") if d.is_dir()]
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
    preserved = preserve_dir.resolve()
    kept_others = 0
    for d in dirs:
        if d.resolve() == preserved:
            continue
        if kept_others < max(0, keep - 1):
            kept_others += 1
        else:
            shutil.rmtree(d, ignore_errors=True)



def _extract_historical_canonical_from_cached_html(
    headword: str,
    html_content: str,
    source: str = "ODS",
) -> Optional[CanonicalEntry]:
    """Parse rendered KOReader cache HTML into a CanonicalEntry with historical_senses."""
    if not html_content:
        return None
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html_content, "html.parser")
    pos = ""
    first_div = soup.find("div")
    if first_div:
        i_tag = first_div.find("i")
        if i_tag:
            pos = normalize_pos(i_tag.get_text(" ", strip=True))
    senses: list[SenseItem] = []
    src_tag = (source or "ODS").split("+")[0].upper()
    for li in soup.find_all("li"):
        li_clone = BeautifulSoup(str(li), "html.parser")
        for sm in li_clone.find_all("small"):
            sm.decompose()
        txt = re.sub(r"\s+", " ", li_clone.get_text(" ", strip=True)).strip()
        if txt and len(txt) >= 4:
            senses.append(SenseItem(definition=txt, source_tag=src_tag))
    if not senses:
        return None
    return CanonicalEntry(
        headword=headword,
        pos=pos,
        historical_senses=senses[:6],
        sources_used=[src_tag],
    )


def _acquire_token(
    coord: ScrapeCoordinator,
    build_id: str,
    word: str,
    on_wait_cb: Optional[Callable[[float, int], None]] = None,
    loop: Optional[asyncio.AbstractEventLoop] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> bool:
    """Run coordinator.acquire_token_or_peer_resolve safely across threads and event loops."""
    async def async_wait_cb(wait_s: float, pending: int):
        if on_wait_cb:
            on_wait_cb(wait_s, pending)

    coro = coord.acquire_token_or_peer_resolve(
        build_id,
        word,
        on_wait_callback=async_wait_cb,
        is_cancelled=is_cancelled,
    )

    if loop is not None and loop.is_running():
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result()

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if current_loop and current_loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    else:
        return asyncio.run(coro)


class Pipeline:
    """End-to-end dictionary build pipeline."""

    def __init__(
        self,
        db: Optional[Database] = None,
        output_dir: Path = OUTPUT_DIR,
        bookname: str = DEFAULT_BOOKNAME,
        author: str = DEFAULT_AUTHOR,
        description: str = DEFAULT_DESCRIPTION,
    ):
        self._db = db
        self._owns_db = False
        self.output_dir = Path(output_dir)
        self.bookname = bookname
        self.author = author
        self.description = description

    def get_db(self) -> Database:
        if self._db is None:
            self._db = Database()
            self._owns_db = True
        return self._db

    def close(self) -> None:
        if self._owns_db and self._db is not None:
            self._db.close()
            self._db = None
            self._owns_db = False

    def __enter__(self) -> "Pipeline":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def run(
        self,
        epub_files: Optional[Sequence[Union[Path, str, bytes]]] = None,
        custom_words: Optional[Sequence[str]] = None,
        include_seeds: bool = True,
        full_dictionary: bool = False,
        allow_network: bool = True,
        progress_cb: Optional[Callable[[str, int], None]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
        build_id: Optional[str] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        scrape_mode: str = "bookmarklet",
        compact_mode: bool = False,
        plain_eink: bool = False,
        keep_recent_builds: int = 5,
    ) -> BuildResult:
        """Execute the dictionary building process."""
        actual_build_id = build_id or uuid.uuid4().hex[:8]
        target_dir = self.output_dir / f"build_{actual_build_id}"
        target_dir.mkdir(parents=True, exist_ok=True)

        def emit(msg: str, pct: int, telemetry: Optional[dict] = None):
            if is_cancelled and is_cancelled():
                raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.")
            if progress_cb:
                try:
                    progress_cb(msg, pct, telemetry=telemetry)
                except TypeError:
                    progress_cb(msg, pct)
            logger.info(f"[{pct}%] {msg}")

        emit("Initialiserer ordbogsbygger...", 5)
        db = self.get_db()

        resolved_entries: dict[str, StarDictEntry] = {}
        resolved_canonical: dict[str, CanonicalEntry] = {}
        cor_count = 0
        cor_id_to_headword: dict[str, str] = {}

        # a) Load all COR definitions from datasets SQLite
        if db.datasets_path.exists() and db.datasets_path.stat().st_size > 1024:
            emit("Indlæser det komplette COR-datasæt...", 15)
            cor_entries = db.get_all_cor_lemmas_with_definitions()
            cor_count = len(cor_entries)
            for item in cor_entries:
                raw_hw = item["headword"]
                clean_hw, extra_syns = sanitize_headword(raw_hw)
                if not clean_hw:
                    continue
                hw = clean_hw.lower()
                syns = generate_orthographic_synonyms(hw, list(item["synonyms"]) + list(extra_syns))
                resolved_entries[hw] = StarDictEntry(
                    headword=hw,
                    html_content=item["html_content"],
                    synonyms=syns,
                    canonical_entry=item.get("canonical_entry"),
                )
                if item.get("canonical_entry"):
                    resolved_canonical[hw] = item["canonical_entry"]
                for lid in item.get("lemma_ids", []):
                    cor_id_to_headword[lid] = hw
        elif full_dictionary and (allow_network or any(db.datasets_path.parent.glob("raw/*.tsv"))):
            emit("SQLite datasæt mangler. Starter automatisk import fra rå filer...", 16)
            try:
                from ordpresse.datasets import DatasetImporter
                importer = DatasetImporter(db_path=db.datasets_path)
                importer.import_all(progress_cb=lambda msg: emit(msg, 18))
                cor_entries = db.get_all_cor_lemmas_with_definitions()
                cor_count = len(cor_entries)
                for item in cor_entries:
                    raw_hw = item["headword"]
                    clean_hw, extra_syns = sanitize_headword(raw_hw)
                    if not clean_hw:
                        continue
                    hw = clean_hw.lower()
                    syns = generate_orthographic_synonyms(hw, list(item["synonyms"]) + list(extra_syns))
                    resolved_entries[hw] = StarDictEntry(
                        headword=hw,
                        html_content=item["html_content"],
                        synonyms=syns,
                        canonical_entry=item.get("canonical_entry"),
                    )
                    if item.get("canonical_entry"):
                        resolved_canonical[hw] = item["canonical_entry"]
                    for lid in item.get("lemma_ids", []):
                        cor_id_to_headword[lid] = hw
            except Exception as e:
                logger.warning(f"Kunne ikke auto-importere datasæt: {e}")

        # Build fast in-memory lemma index for Rule C compound decomposition
        cor_lemma_index: dict[str, tuple[str, str, str]] = {}
        for hw_key, can in resolved_canonical.items():
            if not can or not can.modern_senses:
                continue
            raw_def = re.sub(r"^\([^)]+\)\s*", "", str(can.modern_senses[0].definition or "")).strip()
            trimmed = _trim_component_def(raw_def)
            if trimmed:
                pos_clean = normalize_pos(can.pos or "")
                cor_lemma_index[hw_key] = (hw_key, pos_clean, trimmed)

        # Track distinct historical headwords from 1800s core & cache
        historical_headwords: set[str] = set()

        # b) Merge curated entries from nordic_1800s.py and molbech_1859.py when include_seeds is True
        if include_seeds:
            historical_lexicons = list(MOLBECH_1859_ENTRIES.values()) + list(NORDIC_1800S_ENTRIES.values())
            for raw_seed in historical_lexicons:
                canonical_seed = copy.deepcopy(raw_seed)
                clean_hw, extra_syns = sanitize_headword(canonical_seed.headword)
                if not clean_hw:
                    continue
                canonical_seed.headword = clean_hw
                hw = clean_hw.lower()
                historical_headwords.add(hw)
                ods_infs = db.lookup_ods_headword_inflections(canonical_seed.headword) if db else []
                all_inflections = set(canonical_seed.inflections) | set(ods_infs) | set(canonical_seed.historical_spellings) | extra_syns
                canonical_seed.inflections = all_inflections

                existing_can = resolved_canonical.get(hw)
                # If entry already exists from COR-SEM, enrich it without losing modern senses
                if hw in resolved_entries:
                    existing_entry = resolved_entries[hw]
                    if existing_can and existing_can.modern_senses:
                        merged_can = enrich_canonical_entry_with_historical(existing_can, canonical_seed)
                        resolved_canonical[hw] = merged_can
                        merged_syns = generate_orthographic_synonyms(hw, list(all_inflections) + existing_entry.synonyms)
                        resolved_entries[hw] = StarDictEntry(
                            headword=hw,
                            html_content=render_canonical_html(merged_can),
                            synonyms=merged_syns,
                            canonical_entry=merged_can,
                        )
                    else:
                        resolved_canonical[hw] = canonical_seed
                        canonical_seed.sources_used = list(dict.fromkeys(canonical_seed.sources_used + ["COR-SEM"]))
                        merged_syns = generate_orthographic_synonyms(hw, list(all_inflections) + existing_entry.synonyms)
                        resolved_entries[hw] = StarDictEntry(
                            headword=hw,
                            html_content=render_canonical_html(canonical_seed),
                            synonyms=merged_syns,
                            canonical_entry=canonical_seed,
                        )
                else:
                    resolved_canonical[hw] = canonical_seed
                    syns = generate_orthographic_synonyms(hw, list(all_inflections))
                    resolved_entries[hw] = StarDictEntry(
                        headword=hw,
                        html_content=render_canonical_html(canonical_seed),
                        synonyms=syns,
                        canonical_entry=canonical_seed,
                    )

        # c) Always merge all previously cached historical definitions from cache.sqlite3
        cached_defs = db.get_all_cached_definitions() if db else []
        for c_item in cached_defs:
            raw_hw = c_item.get("headword", "").strip()
            raw_word = c_item.get("word", "").strip().lower()
            if not raw_hw:
                raw_hw = raw_word
            clean_hw, extra_syns = sanitize_headword(raw_hw)
            clean_w, _ = sanitize_headword(raw_word)
            if not clean_hw and not clean_w:
                continue
            primary_hw = (clean_hw or clean_w or raw_word).lower()

            all_forms = {raw_word, raw_hw.lower(), primary_hw} | extra_syns
            for s in c_item.get("synonyms", []):
                if s:
                    s_clean, s_extra = sanitize_headword(s)
                    if s_clean:
                        all_forms.add(s_clean.lower())
                    all_forms.update(s_extra)
            all_forms.discard("")

            if c_item.get("source") == "seed" or primary_hw in NORDIC_1800S_ENTRIES:
                if primary_hw in resolved_entries:
                    existing_entry = resolved_entries[primary_hw]
                    existing_entry.synonyms = generate_orthographic_synonyms(
                        primary_hw, list(set(existing_entry.synonyms) | all_forms)
                    )
                continue

            historical_headwords.add(primary_hw)
            if primary_hw in resolved_entries:
                existing_entry = resolved_entries[primary_hw]
                existing_entry.synonyms = generate_orthographic_synonyms(
                    primary_hw, list(set(existing_entry.synonyms) | all_forms)
                )
                # If existing entry has modern senses, merge with cached historical senses
                if c_item.get("html_content") and "Historisk opslag for »" not in c_item["html_content"]:
                    existing_can = resolved_canonical.get(primary_hw)
                    if existing_can and existing_can.modern_senses:
                        from ordpresse.sources.ods_scraper import parse_ods_html
                        parsed_cached = parse_ods_html(primary_hw, c_item["html_content"])
                        hist_can = parsed_cached.get("canonical_entry") if parsed_cached else None
                        if hist_can is None:
                            hist_can = _extract_historical_canonical_from_cached_html(
                                primary_hw,
                                c_item["html_content"],
                                c_item.get("source", "ODS"),
                            )
                        if hist_can is not None:
                            merged_can = enrich_canonical_entry_with_historical(existing_can, hist_can)
                            resolved_canonical[primary_hw] = merged_can
                            existing_entry.canonical_entry = merged_can
                            existing_entry.html_content = render_canonical_html(merged_can)
                        else:
                            existing_entry.html_content = c_item["html_content"]
                    else:
                        existing_entry.html_content = c_item["html_content"]
            else:
                syns = generate_orthographic_synonyms(primary_hw, list(all_forms))
                resolved_entries[primary_hw] = StarDictEntry(
                    headword=primary_hw,
                    html_content=c_item["html_content"],
                    synonyms=syns,
                )

        historical_count = len(historical_headwords)
        emit(
            f"Indlæst {cor_count} hovedord fra COR + {historical_count} historiske opslag fra 1800-talskernen & ODS-cache.",
            35,
        )

        all_tokens: set[str] = set()
        token_counts: Counter = Counter()
        custom_tokens_set: set[str] = set()
        compounds_synthesized: int = 0
        if custom_words:
            for cw in custom_words:
                w = cw.strip().lower()
                if w:
                    all_tokens.add(w)
                    custom_tokens_set.add(w)
                    token_counts[w] += 999999

        if epub_files:
            emit(f"Scanner {fmt_da(len(epub_files))} EPUB fil(er)...", 38)
            for idx, epub in enumerate(epub_files, start=1):
                epub_name = Path(epub).name if isinstance(epub, (str, Path)) else f"EPUB #{idx}"
                counts = scan_epub_token_counts(epub)
                token_counts.update(counts)
                all_tokens.update(counts.keys())
                emit(
                    f'📖 Scannet EPUB #{idx} ("{epub_name}"): Fandt {fmt_da(len(counts))} unikke ordformer.',
                    38 + int(5 * (idx / len(epub_files))),
                    telemetry={
                        "books_count": idx,
                        "scanned_words": len(all_tokens),
                    },
                )
            emit(
                f"📊 EPUB-scanning fuldført: Fandt i alt {fmt_da(len(all_tokens))} unikke ordformer på tværs af bøgerne "
                f"(efter frasortering af almindelige småord og tal).",
                44,
                telemetry={
                    "books_count": len(epub_files),
                    "scanned_words": len(all_tokens),
                },
            )

        # Collect all existing headwords and synonyms
        known_surface_strings: set[str] = set(resolved_entries.keys())
        for entry in resolved_entries.values():
            for s in entry.synonyms:
                known_surface_strings.add(s.lower())

        unresolved_tokens = [t for t in all_tokens if t not in known_surface_strings]
        if unresolved_tokens:
            emit("🔍 Analyserer bøjningsformer og slår op i lokal ordbogsbase (COR & ODS)...", 45)

            # Step 1: Check curated Nordic 1800s, Molbech 1859, and compound synthesis directly
            still_unresolved: list[str] = []
            for t in unresolved_tokens:
                hist_match = (
                    get_nordic_1800s_entry(t)
                    or get_molbech_1859_entry(t)
                )
                if not hist_match:
                    hist_match = synthesize_compound_entry(t, db=None, allow_compound_split=False)
                    if hist_match:
                        compounds_synthesized += 1
                if hist_match:
                    hw = hist_match.headword.lower()
                    if hw in resolved_entries:
                        resolved_entries[hw].synonyms.append(t)
                    else:
                        ods_infs = db.lookup_ods_headword_inflections(hist_match.headword) if db else []
                        all_inflections = set(hist_match.inflections) | set(ods_infs) | {t}
                        hist_match.inflections = all_inflections
                        resolved_entries[hw] = StarDictEntry(
                            headword=hw,
                            html_content=render_canonical_html(hist_match),
                            synonyms=generate_orthographic_synonyms(hw, list(all_inflections)),
                        )
                    known_surface_strings.add(t)
                else:
                    still_unresolved.append(t)

            # Step 2: Batch-lookup against COR forms (618,000+ inflections in SQLite)
            cor_form_map = db.lookup_cor_forms_batch(still_unresolved) if db else {}
            unresolved_after_cor: list[str] = []
            cor_attached_count = 0
            cor_pending_metadata: dict[str, dict] = {}
            token_to_cor_lemma: dict[str, str] = {}

            GRAMMATICAL_POS = {
                "art.", "art",
                "præp.", "præp",
                "pron.", "pron",
                "konj.", "konj",
                "talord.", "talord",
                "adv.", "adv",
                "udråbsord.", "udråbsord",
                "lydord.", "lydord",
                "infmærke.", "formsubj.", "fork.", "fork",
            }

            for t in still_unresolved:
                matches = cor_form_map.get(t, [])
                if not matches:
                    unresolved_after_cor.append(t)
                    continue

                # 1. Match against existing entry by lemma_id (e.g. COR.31633 -> grunde, or moder -> mor)
                attached = False
                for m in matches:
                    lid = m.get("lemma_id")
                    if lid and lid in cor_id_to_headword:
                        target_hw = cor_id_to_headword[lid].lower()
                        if target_hw in resolved_entries:
                            resolved_entries[target_hw].synonyms.append(t)
                            known_surface_strings.add(t)
                            cor_attached_count += 1
                            attached = True
                            break
                if attached:
                    continue

                # 2. Match against existing entry by lemma and POS compatibility
                for m in matches:
                    lem = m["lemma"].lower()
                    if lem in resolved_entries:
                        entry = resolved_entries[lem]
                        target_can = resolved_canonical.get(lem) or getattr(entry, "canonical_entry", None)
                        target_pos = normalize_pos(target_can.pos) if target_can and target_can.pos else ""
                        # Invariant: A noun ('sb.') can NEVER take verbal inflections (-ede, -te, -ende, -des)
                        if t.endswith(("ede", "te", "ende", "des")) and not lem.endswith(("ede", "te")):
                            if target_pos.startswith("sb") and "vb" not in target_pos:
                                continue
                        entry.synonyms.append(t)
                        known_surface_strings.add(t)
                        cor_attached_count += 1
                        attached = True
                        break
                if attached:
                    continue

                # 3. Known COR word with 0 definitions in COR-SEM:
                # Rule: A word without definitions must NEVER be treated as finished!
                # COR delivers lemma, POS, and inflections to .syn, but the word must be
                # forwarded to ODS lookup / nordic_1800s.py / scraper.
                best_match = matches[0]
                for m in matches:
                    if m.get("pos") in GRAMMATICAL_POS:
                        best_match = m
                        break

                lem = best_match["lemma"].lower()
                pos_raw = best_match.get("pos", "")
                pos_norm = normalize_pos(pos_raw)

                if lem not in cor_pending_metadata:
                    cor_infs = db.lookup_cor_inflections(lem, pos_norm) if db else []
                    cor_pending_metadata[lem] = {
                        "pos": pos_norm,
                        "inflections": set(cor_infs) | {t, lem},
                    }
                else:
                    cor_pending_metadata[lem]["inflections"].add(t)

                token_to_cor_lemma[t] = lem
                unresolved_after_cor.append(t)

            # Step 3: Batch-lookup against ODS forms (1,260,000+ historical inflections in SQLite)
            query_tokens = list(set(unresolved_after_cor) | {token_to_cor_lemma[t] for t in unresolved_after_cor if t in token_to_cor_lemma})
            ods_form_map = db.lookup_ods_forms_batch(query_tokens) if db else {}
            new_ods_words: dict[str, dict] = {}
            ods_attached_count = 0
            non_danish_ignored = 0

            for t in unresolved_after_cor:
                cor_lem = token_to_cor_lemma.get(t)
                match_hw_pos = ods_form_map.get(t) or (ods_form_map.get(cor_lem) if cor_lem else None)
                if match_hw_pos:
                    hw, pos = match_hw_pos
                    hw = hw.lower()
                    hw_alt = hw.replace("aa", "å") if "aa" in hw else hw.replace("å", "aa")
                    cor_lem_alt = (cor_lem.replace("aa", "å") if "aa" in cor_lem else cor_lem.replace("å", "aa")) if cor_lem else ""
                    if hw in resolved_entries:
                        target_hw = hw
                    elif hw_alt in resolved_entries:
                        target_hw = hw_alt
                    elif cor_lem and cor_lem in resolved_entries:
                        target_hw = cor_lem
                    elif cor_lem_alt and cor_lem_alt in resolved_entries:
                        target_hw = cor_lem_alt
                    else:
                        target_hw = hw
                    if target_hw in resolved_entries:
                        resolved_entries[target_hw].synonyms.append(t)
                        if cor_lem and cor_lem in cor_pending_metadata:
                            resolved_entries[target_hw].synonyms.extend(cor_pending_metadata[cor_lem]["inflections"])
                        known_surface_strings.add(t)
                        ods_attached_count += 1
                    else:
                        cnt = token_counts.get(t, 1)
                        is_cust = t in custom_tokens_set or hw in custom_tokens_set or (cor_lem in custom_tokens_set if cor_lem else False)
                        infs = {t, hw}
                        if cor_lem:
                            infs.add(cor_lem)
                            if cor_lem in cor_pending_metadata:
                                infs.update(cor_pending_metadata[cor_lem]["inflections"])
                                if not pos and cor_pending_metadata[cor_lem]["pos"]:
                                    pos = cor_pending_metadata[cor_lem]["pos"]
                            queue_hw = cor_lem
                            item_target = "ddo"
                            fallback_word = hw
                        else:
                            queue_hw = hw
                            item_target = "ods"
                            fallback_word = historical_aa_to_modern(hw).lower() if "aa" in hw else hw
                        if queue_hw not in new_ods_words:
                            new_ods_words[queue_hw] = {
                                "pos": pos,
                                "inflections": infs,
                                "frequency": cnt,
                                "is_custom": is_cust,
                                "target": item_target,
                                "fallback_word": fallback_word,
                            }
                        else:
                            new_ods_words[queue_hw]["inflections"].update(infs)
                            new_ods_words[queue_hw]["frequency"] += cnt
                            if is_cust:
                                new_ods_words[queue_hw]["is_custom"] = True
                elif cor_lem:
                    # Modern COR lemma without COR-SEM definitions: prefer DDO first, fallback to ODS
                    cnt = token_counts.get(t, 1)
                    is_cust = t in custom_tokens_set or cor_lem in custom_tokens_set
                    cor_meta = cor_pending_metadata.get(cor_lem, {})
                    infs = set(cor_meta.get("inflections", {t, cor_lem})) | {t, cor_lem}
                    if cor_lem in resolved_entries:
                        resolved_entries[cor_lem].synonyms.extend(infs)
                        known_surface_strings.add(t)
                        cor_attached_count += 1
                    else:
                        if cor_lem not in new_ods_words:
                            new_ods_words[cor_lem] = {
                                "pos": cor_meta.get("pos", ""),
                                "inflections": infs,
                                "frequency": cnt,
                                "is_custom": is_cust,
                                "target": "ddo",
                                "fallback_word": cor_lem,
                            }
                        else:
                            new_ods_words[cor_lem]["inflections"].update(infs)
                            new_ods_words[cor_lem]["frequency"] += cnt
                            if is_cust:
                                new_ods_words[cor_lem]["is_custom"] = True
                else:
                    synth = synthesize_compound_entry(
                        t,
                        db,
                        allow_compound_split=True,
                        lemma_index=cor_lemma_index or None,
                    )
                    if synth:
                        hw = synth.headword.lower()
                        if hw in resolved_entries:
                            resolved_entries[hw].synonyms.append(t)
                        else:
                            resolved_entries[hw] = StarDictEntry(
                                headword=hw,
                                html_content=render_canonical_html(synth),
                                synonyms=generate_orthographic_synonyms(hw, list(set(synth.inflections) | {t})),
                                canonical_entry=synth,
                            )
                        known_surface_strings.add(t)
                        compounds_synthesized += 1
                    elif t in custom_tokens_set:
                        cnt = token_counts.get(t, 1)
                        if t not in new_ods_words:
                            new_ods_words[t] = {
                                "pos": "",
                                "inflections": {t},
                                "frequency": cnt,
                                "is_custom": True,
                                "target": "ods",
                                "fallback_word": t,
                            }
                        else:
                            new_ods_words[t]["inflections"].add(t)
                    else:
                        non_danish_ignored += 1

            # Step 4: Create canonical historical entries for new ODS headwords
            if db:
                db.clean_corrupted_cached_definitions()

            cached_map: dict[str, dict] = {}
            if db:
                for c in db.get_all_cached_definitions():
                    if "Historisk opslag for »" in c.get("html_content", ""):
                        continue
                    w = c.get("word", "").lower().strip()
                    hw = c.get("headword", "").lower().strip()
                    clean_hw = re.sub(r"^(?:[IVXLCDM]+|[0-9]+)\.\s*", "", hw, flags=re.I).replace("-", "").strip()
                    for key in [w, hw, clean_hw] + [s.lower().strip() for s in c.get("synonyms", []) if s]:
                        if key:
                            cached_map[key] = c
                            if "aa" in key:
                                cached_map[key.replace("aa", "å")] = c
                            elif "å" in key:
                                cached_map[key.replace("å", "aa")] = c

            not_found_words_raw = db.get_not_found_words() if db else set()
            not_found_words: set[str] = set(not_found_words_raw)
            for nfw in not_found_words_raw:
                if "aa" in nfw:
                    not_found_words.add(nfw.replace("aa", "å"))
                elif "å" in nfw:
                    not_found_words.add(nfw.replace("å", "aa"))

            from ordpresse.scrapers import HistoricalScraper
            scraper = HistoricalScraper(db) if db else None

            def _find_cached(hw_key: str) -> Optional[dict]:
                hw_alt = hw_key.replace("aa", "å") if "aa" in hw_key else hw_key.replace("å", "aa")
                fb = new_ods_words[hw_key].get("fallback_word", "")
                fb_alt = (fb.replace("aa", "å") if "aa" in fb else fb.replace("å", "aa")) if fb else ""
                for k in (hw_key, hw_alt, fb, fb_alt):
                    if k and k in cached_map:
                        return cached_map[k]
                return None

            total_ods = len(new_ods_words)
            uncached_words = [
                hw for hw in new_ods_words
                if _find_cached(hw) is None
                and hw not in not_found_words and (hw.replace("aa", "å") if "aa" in hw else hw.replace("å", "aa")) not in not_found_words
            ]
            cached_words = [
                hw for hw in new_ods_words
                if _find_cached(hw) is not None
            ]

            local_summary = (
                f"✅ Lokal analyse fuldført:\n"
                f"   • {fmt_da(cor_attached_count)} bøjningsformer blev koblet til kendte grundord via Det Centrale Ordregister (COR).\n"
                f"   • {fmt_da(len(cached_words))} ældre/historiske ord lå allerede færdighentet i den lokale ODS-cache.\n"
                f"   • {fmt_da(len(new_ods_words))} ord blev identificeret som nye historiske opslagsord i ODS-registret (heraf {fmt_da(len(uncached_words))} prioriterede ord, som endnu ikke ligger i cachen).\n"
                f"   • {fmt_da(non_danish_ignored)} ord blev sprunget over (egennavne, stednavne, slåfejl eller moderne hverdagsord uden historisk særstatus)."
            )
            emit(
                local_summary,
                60,
                telemetry={
                    "books_count": len(epub_files) if epub_files else 0,
                    "scanned_words": len(all_tokens),
                    "local_recognized": cor_attached_count + len(cached_words),
                    "archaic_to_enrich": len(uncached_words),
                },
            )

            # 1. Instantly resolve all already-cached words
            for hw in cached_words:
                c_item = _find_cached(hw)
                raw_hw = c_item.get("headword", "").strip()
                raw_word = c_item.get("word", "").strip().lower()
                clean_hw, extra_syns = sanitize_headword(raw_hw or raw_word)
                if not clean_hw:
                    clean_hw = hw
                actual_hw = clean_hw.lower()

                all_forms = set(new_ods_words[hw]["inflections"]) | set(c_item.get("synonyms", [])) | {hw, actual_hw, raw_word} | extra_syns
                all_forms.discard("")
                syns = generate_orthographic_synonyms(actual_hw, list(all_forms))
                resolved_entries[actual_hw] = StarDictEntry(
                    headword=actual_hw,
                    html_content=c_item["html_content"],
                    synonyms=syns,
                )

            # 2. Resolve via offline curated lexicons and morphological synthesis (Phase 1 & 3)
            offline_resolved: list[str] = []
            for hw in uncached_words:
                local_entry = (
                    get_nordic_1800s_entry(hw)
                    or get_molbech_1859_entry(hw)
                    or synthesize_compound_entry(hw, db, lemma_index=cor_lemma_index)
                )
                if local_entry:
                    actual_hw = local_entry.headword.lower()
                    all_forms = set(new_ods_words[hw]["inflections"]) | set(local_entry.inflections) | {hw, actual_hw}
                    syns = generate_orthographic_synonyms(actual_hw, list(all_forms))
                    resolved_entries[actual_hw] = StarDictEntry(
                        headword=actual_hw,
                        html_content=render_canonical_html(local_entry),
                        synonyms=syns,
                    )
                    offline_resolved.append(hw)

            if offline_resolved:
                uncached_words = [hw for hw in uncached_words if hw not in offline_resolved]

            # 3. Build 3-tier queue: Priority 1 (completely missing/empty skeletons) before Priority 2 (cliffhanger truncated)
            priority_1_items: list[dict] = []
            priority_2_items: list[dict] = []

            # Priority 1: Uncached historical headwords from new_ods_words
            for hw in uncached_words:
                meta = new_ods_words[hw]
                p1_item = {
                    "word": hw,
                    "target": meta.get("target", "ods"),
                    "priority": 1,
                    "frequency": meta.get("frequency", 1),
                    "is_custom": meta.get("is_custom", False),
                }
                if meta.get("fallback_word"):
                    p1_item["fallback_word"] = meta["fallback_word"]
                priority_1_items.append(p1_item)

            # Check candidate headwords from EPUB/custom words against resolved_canonical for Priority 1 / Priority 2
            candidate_headwords: set[str] = set()
            for t in all_tokens:
                if t in resolved_canonical:
                    candidate_headwords.add(t)
                elif t in token_to_cor_lemma and token_to_cor_lemma[t] in resolved_canonical:
                    candidate_headwords.add(token_to_cor_lemma[t])
                elif t in resolved_entries and resolved_entries[t].headword in resolved_canonical:
                    candidate_headwords.add(resolved_entries[t].headword)
            for cw in custom_tokens_set:
                if cw in resolved_canonical:
                    candidate_headwords.add(cw)

            for hw in candidate_headwords:
                prio = classify_external_lookup_priority(resolved_canonical[hw])
                hw_alt = hw.replace("aa", "å") if "aa" in hw else hw.replace("å", "aa")
                if prio == 1:
                    if hw not in cached_map and hw_alt not in cached_map and hw not in not_found_words and hw_alt not in not_found_words:
                        priority_1_items.append({
                            "word": hw,
                            "target": "ddo",
                            "priority": 1,
                            "frequency": token_counts.get(hw, 1),
                            "is_custom": hw in custom_tokens_set,
                        })
                elif prio == 2:
                    # Skip if word or its aa-å spelling variant is already known to have no article
                    if hw in not_found_words or hw_alt in not_found_words:
                        continue
                    # Priority 2: Cliffhanger truncation — check cached_map & DB first to resolve offline
                    cached_item = cached_map.get(hw) or cached_map.get(hw_alt)
                    if not cached_item and db:
                        cached_item = db.get_cached_definition(hw) or db.get_cached_definition(hw_alt)
                    if cached_item and "Historisk opslag for »" not in cached_item.get("html_content", ""):
                        c_html = cached_item.get("html_content", "")
                        if len(c_html) > 50 and not c_html.strip().endswith(("...", "…")):
                            actual_hw = cached_item.get("headword", hw).lower()
                            cur_entry = resolved_entries.get(actual_hw) or resolved_entries.get(hw)
                            syns = cur_entry.synonyms if cur_entry else [actual_hw]
                            resolved_entries[actual_hw] = StarDictEntry(
                                headword=actual_hw,
                                html_content=c_html,
                                synonyms=syns,
                            )
                            continue
                    priority_2_items.append({
                        "word": hw,
                        "target": "ddo",
                        "priority": 2,
                        "frequency": token_counts.get(hw, 1),
                        "is_custom": hw in custom_tokens_set,
                    })
                # Priority 3 words are excluded from the auto EPUB queue per specification

            priority_1_items.sort(
                key=lambda it: (1 if it.get("is_custom") else 0, it.get("frequency", 1), it["word"]),
                reverse=True,
            )
            priority_2_items.sort(
                key=lambda it: (1 if it.get("is_custom") else 0, it.get("frequency", 1), it["word"]),
                reverse=True,
            )

            seen_queue_words = set()
            dedup_combined_items: list[dict] = []
            for it in (priority_1_items + priority_2_items):
                w_low = it["word"].lower()
                if w_low not in seen_queue_words:
                    seen_queue_words.add(w_low)
                    dedup_combined_items.append(it)

            items_to_scrape: list[dict] = []
            if allow_network and dedup_combined_items:
                items_to_scrape = dedup_combined_items[:MAX_ONLINE_SCRAPE_BATCH]
            elif not dedup_combined_items and cached_words:
                emit(
                    f"Alle historiske ord fra bøgerne er allerede i cachen ({len(cached_words)} genbrugt).",
                    75,
                )

            if items_to_scrape:
                total_to_scrape = len(items_to_scrape)
                words_to_scrape = [it["word"] for it in items_to_scrape]
                coordinator.register_build(actual_build_id, words_to_scrape, initial_mode=scrape_mode, items=items_to_scrape)

                p1_items_in_batch = [it for it in items_to_scrape if it.get("priority", 1) == 1]
                p2_items_in_batch = [it for it in items_to_scrape if it.get("priority", 1) == 2]
                p1_total = len(p1_items_in_batch)
                p2_total = len(p2_items_in_batch)

                if scrape_mode in ("bookmarklet", "wait_choice"):
                    emit(
                        f"⚡ Klar til berigelse: {fmt_da(total_to_scrape)} nye historiske ord fra dine bøger kan nu hentes fra Ordbog over det danske Sprog (ordnet.dk).",
                        60,
                    )
                    emit(
                        "⏸️ Venter på dit valg ovenfor: Vælg hvor mange ord du vil hente (f.eks. Top 250 mest hyppige i bogen), og start Lyn-Henter eller server-kø.",
                        60,
                    )
                else:
                    emit(
                        f"Henter {fmt_da(total_to_scrape)} prioriterede ord over nettet "
                        f"({p1_total} Prio 1, {p2_total} Prio 2, {fmt_da(len(cached_words))} genbrugt fra cache)...",
                        60,
                    )

                completed = 0
                server_scraped_count = 0
                p1_idx = 0
                p2_idx = 0
                last_emit_time = time.time()
                last_logged_resolved = -1
                last_wait_emit_time = 0.0
                ddo_scraper = DDOScraper()

                try:
                    for idx, it in enumerate(items_to_scrape, start=1):
                        hw = it["word"]
                        target = it.get("target", "ods")
                        prio = it.get("priority", 1)

                        if prio == 1:
                            p1_idx += 1
                            step_desc = f"Henter manglende ord {p1_idx}/{p1_total} ({hw}) [Prio 1 — mangler helt]..."
                        else:
                            p2_idx += 1
                            step_desc = f"Fuldender afkortet definition {p2_idx}/{p2_total} ({hw}) [Prio 2 — kan springes over]..."

                        if is_cancelled and is_cancelled():
                            raise RuntimeError("Byggeprocessen blev afbrudt af brugeren.")

                        if coordinator.should_skip_remaining(actual_build_id):
                            resolved_cnt = coordinator.get_resolved_count(actual_build_id)
                            emit(
                                f"Lyn-Henter fuldført ({resolved_cnt} ord modtaget). Færdiggør og kompilerer ordbog...",
                                79,
                            )
                            break

                        # Check if peer bookmarklet already submitted it
                        cached_entry = db.get_cached_definition(hw) if db else None
                        if cached_entry and "Historisk opslag for »" not in cached_entry.get("html_content", ""):
                            c_html = cached_entry.get("html_content", "")
                            if (prio == 1 and len(c_html) > 20) or (prio == 2 and len(c_html) > 50 and not c_html.strip().endswith(("...", "…"))):
                                coordinator.mark_word_resolved(hw, actual_build_id)
                                clean_hw, extra_syns = sanitize_headword(cached_entry.get("headword", ""))
                                actual_hw = (clean_hw or hw).lower()
                                infs = list(new_ods_words.get(hw, {}).get("inflections", []))
                                if not infs and actual_hw in resolved_entries:
                                    infs = list(resolved_entries[actual_hw].synonyms)
                                syns = generate_orthographic_synonyms(
                                    actual_hw,
                                    infs + cached_entry.get("synonyms", []) + list(extra_syns) + [hw],
                                )
                                resolved_entries[actual_hw] = StarDictEntry(
                                    headword=actual_hw,
                                    html_content=c_html,
                                    synonyms=syns,
                                )
                                completed += 1
                                continue

                        # Rate-limit acquisition with peer-resolve wakeup
                        current_pct = 60 + int(20 * (idx / total_to_scrape))
                        def on_wait(wait_s: float, pending: int):
                            nonlocal last_logged_resolved, last_wait_emit_time
                            cur_mode = coordinator.get_build_mode(actual_build_id)
                            resolved_cnt = coordinator.get_resolved_count(actual_build_id)
                            now = time.time()

                            if cur_mode in ("bookmarklet", "wait_choice"):
                                if resolved_cnt > 0:
                                    if resolved_cnt != last_logged_resolved and (resolved_cnt % 5 == 0 or (now - last_wait_emit_time) >= 2.0 or resolved_cnt == total_to_scrape):
                                        recent_items = coordinator.get_recently_resolved(actual_build_id, limit=2)
                                        recent_str = f' (seneste: {", ".join(f"\"{w}\"" for w in recent_items)})' if recent_items else ""
                                        emit(
                                            f"🚀 Lyn-Henter aktiv: Hentet {fmt_da(resolved_cnt)} / {fmt_da(total_to_scrape)} historiske artikler{recent_str}...",
                                            current_pct,
                                        )
                                        last_logged_resolved = resolved_cnt
                                        last_wait_emit_time = now
                                else:
                                    # Deduplicate! Don't spam repeated waiting lines
                                    pass
                            else:
                                if (now - last_wait_emit_time) >= 5.0:
                                    emit(
                                        f"🐢 Venter på server-kvote ({wait_s:.0f}s, {completed} ord hentet) — brug Bookmarklet for lyn-hentning!",
                                        current_pct,
                                    )
                                    last_wait_emit_time = now

                        should_scrape = _acquire_token(
                            coordinator,
                            actual_build_id,
                            hw,
                            on_wait_cb=on_wait,
                            loop=loop,
                            is_cancelled=is_cancelled,
                        )

                        if not should_scrape:
                            # Resolved by peer or skipped
                            cached_entry = db.get_cached_definition(hw) if db else None
                            if cached_entry:
                                clean_hw, extra_syns = sanitize_headword(cached_entry.get("headword", ""))
                                actual_hw = (clean_hw or hw).lower()
                                infs = list(new_ods_words.get(hw, {}).get("inflections", []))
                                if not infs and actual_hw in resolved_entries:
                                    infs = list(resolved_entries[actual_hw].synonyms)
                                syns = generate_orthographic_synonyms(
                                    actual_hw,
                                    infs + cached_entry.get("synonyms", []) + list(extra_syns) + [hw],
                                )
                                resolved_entries[actual_hw] = StarDictEntry(
                                    headword=actual_hw,
                                    html_content=cached_entry["html_content"],
                                    synonyms=syns,
                                )
                            if coordinator.should_skip_remaining(actual_build_id):
                                resolved_cnt = coordinator.get_resolved_count(actual_build_id)
                                emit(
                                    f"Lyn-Henter fuldført ({resolved_cnt} ord modtaget). Færdiggør og kompilerer ordbog...",
                                    79,
                                )
                                break
                            completed += 1
                            continue

                        server_scraped_count += 1
                        if server_scraped_count > MAX_SERVER_SCRAPE_BATCH:
                            emit(
                                f"Server-kvoten på {MAX_SERVER_SCRAPE_BATCH} ord er nået for dette job. "
                                f"Afslutter server-kø og færdiggør ordbog...",
                                79,
                            )
                            break

                        fallback_word = it.get("fallback_word") or hw
                        def_data = None
                        scrape_network_error = False
                        resolved_source = target
                        try:
                            if target == "ddo":
                                def_data = ddo_scraper.scrape_ddo(hw)
                                if not def_data and prio == 1 and scraper:
                                    def_data = scraper.fetch_word_definition(fallback_word, allow_remote=True)
                                    if def_data:
                                        resolved_source = "ods"
                            else:
                                def_data = scraper.fetch_word_definition(hw, allow_remote=True) if scraper else None
                                if not def_data and prio == 1:
                                    def_data = ddo_scraper.scrape_ddo(fallback_word)
                                    if def_data:
                                        resolved_source = "ddo"
                        except (ODSScraperRateLimitError, DDOScraperRateLimitError) as rle:
                            pct = 60 + int(20 * (idx / total_to_scrape))
                            emit(
                                f"Advarsel: ordnet.dk anmodede om pause ({rle}). Online-hentning afbrudt pænt; "
                                f"ordbogen færdiggøres med de indhentede ord.",
                                pct,
                            )
                            logger.warning(f"Rate limit reached on {hw}: {rle}. Halting online scraping.")
                            break
                        except Exception as e:
                            scrape_network_error = True
                            logger.debug(f"Error fetching {hw}: {e}")

                        if def_data is None and not scrape_network_error and db and not coordinator.should_skip_remaining(actual_build_id):
                            try:
                                db.set_not_found(hw)
                            except Exception:
                                pass

                        if def_data:
                            coordinator.mark_word_resolved(hw, actual_build_id)
                            clean_hw, extra_syns = sanitize_headword(def_data.get("headword", ""))
                            actual_hw = (clean_hw or hw).lower()
                            def_data["headword"] = clean_hw or hw
                            if extra_syns:
                                def_data.setdefault("synonyms", []).extend(extra_syns)
                            infs = list(new_ods_words.get(hw, {}).get("inflections", []))
                            existing_syns = resolved_entries[actual_hw].synonyms if actual_hw in resolved_entries else []
                            extra_forms = [hw] + ([fallback_word] if fallback_word else [])
                            syns = generate_orthographic_synonyms(
                                actual_hw,
                                list(existing_syns) + infs + def_data.get("synonyms", []) + extra_forms,
                            )
                            if resolved_source == "ddo":
                                if db:
                                    db.set_cached(
                                        word=hw,
                                        source="ddo",
                                        headword=def_data["headword"],
                                        html_content=def_data["html_content"],
                                        synonyms=syns,
                                    )
                                    if def_data.get("definitions"):
                                        db.update_cor_definition(hw, def_data["definitions"][0])
                            elif db and fallback_word and fallback_word != hw:
                                db.set_cached(
                                    word=hw,
                                    source="ods",
                                    headword=def_data["headword"],
                                    html_content=def_data["html_content"],
                                    synonyms=syns,
                                )
                            resolved_entries[actual_hw] = StarDictEntry(
                                headword=actual_hw,
                                html_content=def_data["html_content"],
                                synonyms=syns,
                            )

                        completed += 1
                        now = time.time()
                        if completed % 5 == 0 or completed == total_to_scrape or (now - last_emit_time) >= 1.5:
                            pct = 60 + int(20 * (completed / total_to_scrape))
                            emit(step_desc, pct)
                            last_emit_time = now
                finally:
                    coordinator.unregister_build(actual_build_id)
                    if hasattr(ddo_scraper, "close"):
                        ddo_scraper.close()
                    if scraper is not None and hasattr(scraper, "close"):
                        scraper.close()

                # Pick up any items submitted to cache.sqlite3 by the bookmarklet after skip-queue broke the loop
                if db:
                    for it in items_to_scrape:
                        hw = it["word"]
                        fallback_word = it.get("fallback_word") or hw
                        prio = it.get("priority", 1)
                        cached_entry = db.get_cached_definition(hw) or (
                            db.get_cached_definition(fallback_word) if fallback_word != hw else None
                        )
                        if not cached_entry or "Historisk opslag for »" in cached_entry.get("html_content", ""):
                            continue
                        c_html = cached_entry.get("html_content", "")
                        if not (
                            (prio == 1 and len(c_html) > 20)
                            or (prio == 2 and len(c_html) > 50 and not c_html.strip().endswith(("...", "…")))
                        ):
                            continue
                        clean_hw, extra_syns = sanitize_headword(cached_entry.get("headword", ""))
                        actual_hw = (clean_hw or hw).lower()
                        if actual_hw in resolved_entries:
                            continue
                        infs = list(new_ods_words.get(hw, {}).get("inflections", []))
                        syns = generate_orthographic_synonyms(
                            actual_hw,
                            infs + cached_entry.get("synonyms", []) + list(extra_syns) + [hw, fallback_word],
                        )
                        resolved_entries[actual_hw] = StarDictEntry(
                            headword=actual_hw,
                            html_content=c_html,
                            synonyms=syns,
                        )

        # Hard Compiler Guard (Phase 1.2): Filter out any entry without genuine definition
        valid_entries = []
        for e in resolved_entries.values():
            if getattr(e, "canonical_entry", None) is not None:
                if not is_valid_canonical_entry(e.canonical_entry):
                    continue
            html = (e.html_content or "").strip()
            if not html:
                continue
            if not any(marker in html for marker in ["<ol>", "<li>", "<p>", "[Historisk kontekst]"]):
                continue
            valid_entries.append(e)

        # Compact Book Mode: keep only entries whose headword or any synonym occurs in scanned books / custom words
        if compact_mode and all_tokens:
            token_match_set: set[str] = set()
            for tok in all_tokens:
                tl = tok.lower()
                token_match_set.add(tl)
                if tl.endswith("s") and len(tl) > 3:
                    token_match_set.add(tl[:-1])
                if "aa" in tl:
                    token_match_set.add(historical_aa_to_modern(tl).lower())
                elif "å" in tl:
                    token_match_set.add(tl.replace("å", "aa"))
            valid_entries = [
                e
                for e in valid_entries
                if e.headword.lower() in token_match_set
                or any(s.lower() in token_match_set for s in e.synonyms)
            ]

        emit("🛠️ Kompilerer binære StarDict v2.4.2 filer (GLib-sorteret)...", 85)

        # 3. Compile StarDict binaries
        writer = StarDictWriter(
            bookname=self.bookname,
            author=self.author,
            description=self.description,
        )
        base_name = "ordpresse"
        compiled_files = writer.compile(
            entries=valid_entries,
            output_dir=target_dir,
            base_filename=base_name,
            compress_dict=True,
            plain_eink=plain_eink,
        )

        emit("Genererer KOReader installations-ZIP...", 95)
        # 4. Create ZIP package for KOReader
        zip_path = target_dir / f"{base_name}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f_key, f_path in compiled_files.items():
                if f_path.exists():
                    zf.write(f_path, arcname=f"{base_name}/{f_path.name}")

        if keep_recent_builds > 0:
            _prune_old_build_dirs(self.output_dir, keep_recent_builds, target_dir)

        actual_entry_count = writer.last_wordcount or len(valid_entries)
        actual_syn_count = writer.last_synwordcount

        coverage_report: Optional[dict] = None
        if all_tokens:
            covered_surface: set[str] = set()
            for e in valid_entries:
                forms = [e.headword] + list(e.synonyms)
                for f in forms:
                    fl = f.lower()
                    if not fl:
                        continue
                    covered_surface.add(fl)
                    if "aa" in fl:
                        covered_surface.add(historical_aa_to_modern(fl).lower())
                    elif "å" in fl:
                        covered_surface.add(fl.replace("å", "aa"))

            covered_tokens = 0
            uncovered_tokens: list[str] = []
            for tok in all_tokens:
                tl = tok.lower()
                is_cov = (
                    tl in covered_surface
                    or (tl.endswith("s") and len(tl) > 3 and tl[:-1] in covered_surface)
                )
                if is_cov:
                    covered_tokens += 1
                else:
                    uncovered_tokens.append(tl)

            uncovered_tokens.sort(key=lambda w: (-int(token_counts.get(w, 1)), w))
            coverage_report = {
                "total_unique_tokens": len(all_tokens),
                "covered_tokens": covered_tokens,
                "coverage_pct": round(100.0 * covered_tokens / max(1, len(all_tokens)), 1),
                "compounds_synthesized": compounds_synthesized,
                "top_unresolved": [
                    {"word": w, "count": int(token_counts.get(w, 1))}
                    for w in uncovered_tokens[:20]
                ],
            }

        emit(
            f"🎉 Ordbog færdigbygget! Indeholder {fmt_da(actual_entry_count)} opslagsord (.idx) og {fmt_da(actual_syn_count)} bøjningsformer (.syn) inkl. pre-1948 aa-retskrivning.",
            100,
            telemetry={
                "books_count": len(epub_files) if epub_files else 0,
                "scanned_words": len(all_tokens),
                "local_recognized": cor_attached_count + len(cached_words) if unresolved_tokens else actual_entry_count,
                "archaic_to_enrich": len(uncached_words) if unresolved_tokens else 0,
                "package_entries": actual_entry_count,
                "package_synonyms": actual_syn_count,
                "idx_entries": actual_entry_count,
                "syn_entries": actual_syn_count,
                "coverage_report": coverage_report,
            },
        )

        return BuildResult(
            build_id=actual_build_id,
            bookname=self.bookname,
            entry_count=actual_entry_count,
            synonym_count=actual_syn_count,
            output_dir=target_dir,
            zip_path=zip_path,
            files=compiled_files,
            coverage_report=coverage_report,
        )
