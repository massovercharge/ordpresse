"""SQLite database manager for streaming datasets and scraper caching."""

import hashlib
import hmac
import html as html_lib
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from ordpresse.config import CACHE_DB_PATH, DATASETS_DB_PATH
from ordpresse.formatter import normalize_pos, render_canonical_html
from ordpresse.models import CanonicalEntry, SenseItem
from ordpresse.orthography import (
    is_artificial_ods_synonym,
    sanitize_headword,
)
from ordpresse.stardict_writer import (
    is_invalid_synthetic_form,
    is_redundant_genitive,
    is_regular_genitive,
)
from ordpresse.synthesizer import (
    COR_SEM_DEFINITION_COMPLETIONS,
    COR_SEM_ID_COMPLETIONS,
    synthesize_cor_sem_summary_hook,
)
from ordpresse.sources.nordic_1800s import (
    NORDIC_1800S_ENTRIES,
    enrich_canonical_entry_with_historical,
)


_INIT_LOCK = threading.Lock()
_INITIALIZED_CACHE_PATHS: set[str] = set()
_INITIALIZED_DATASETS_PATHS: set[str] = set()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def _get_path_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _INIT_LOCK:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def get_connection(db_path: Path, read_only: bool = False, synchronous_off: bool = False) -> sqlite3.Connection:
    """Open an optimized SQLite connection."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if read_only and db_path.exists():
        uri = f"file:{db_path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
    else:
        conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)

    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("PRAGMA busy_timeout = 30000;")
    cursor.execute("PRAGMA foreign_keys = ON;")
    if not read_only:
        cursor.execute("PRAGMA journal_mode = WAL;")
    if synchronous_off:
        cursor.execute("PRAGMA synchronous = OFF;")
    else:
        cursor.execute("PRAGMA synchronous = NORMAL;")
    cursor.execute("PRAGMA cache_size = -64000;")  # 64MB cache
    cursor.close()
    return conn


def init_datasets_db(conn: sqlite3.Connection) -> None:
    """Create tables and indexes for COR and ODS datasets."""
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS cor_forms (
                lemma_id TEXT,
                lemma TEXT,
                gloss TEXT,
                gram TEXT,
                pos TEXT,
                fullform TEXT,
                norm_status TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_cor_fullform ON cor_forms(fullform);
            CREATE INDEX IF NOT EXISTS idx_cor_lemma ON cor_forms(lemma);
            CREATE INDEX IF NOT EXISTS idx_cor_lemma_id ON cor_forms(lemma_id);

            CREATE TABLE IF NOT EXISTS cor_sem (
                sense_id TEXT,
                lemma_id TEXT,
                lemma TEXT,
                pos TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_cor_sem_lemma_id ON cor_sem(lemma_id);
            CREATE INDEX IF NOT EXISTS idx_cor_sem_sense_id ON cor_sem(sense_id);
            CREATE INDEX IF NOT EXISTS idx_cor_sem_lemma ON cor_sem(lemma);

            CREATE TABLE IF NOT EXISTS cor_definitions (
                sense_id TEXT PRIMARY KEY,
                definition TEXT,
                examples TEXT
            );

            CREATE TABLE IF NOT EXISTS ods_forms (
                inflected_lower TEXT,
                inflected_raw TEXT,
                headword TEXT,
                homograph TEXT,
                pos TEXT,
                ods_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_ods_inflected_lower ON ods_forms(inflected_lower);
            CREATE INDEX IF NOT EXISTS idx_ods_headword ON ods_forms(headword);
            CREATE INDEX IF NOT EXISTS idx_ods_id ON ods_forms(ods_id);
            """
        )


def clean_corrupted_cached_definitions(conn: sqlite3.Connection) -> int:
    """Purge corrupted scraper entries, SITATER/adjektiv leaks, author signatures, and repair glued typography."""
    from bs4 import BeautifulSoup
    from ordpresse.sources.ods_scraper import is_valid_definition
    corrupted_pos_pattern = re.compile(r"<i>[^<]*(?:adjektiv|substantiv)</i>")
    with conn:
        cur = conn.execute(
            """
            DELETE FROM definitions
            WHERE html_content LIKE '%SITATER%'
               OR html_content LIKE '%Historisk opslag for »%'
               OR html_content LIKE '%ingen betydningsangivelse%'
               OR html_content LIKE '%finansielle støttespillere%'
               OR html_content IS NULL
               OR trim(html_content) = ''
            """
        )
        deleted = cur.rowcount

        # Check if online_lookup_cache exists before attempting cleanup
        has_online_cache = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'online_lookup_cache'"
        ).fetchone()
        if has_online_cache:
            cur_online = conn.execute(
                """
                DELETE FROM online_lookup_cache
                WHERE status = 'FOUND' AND (
                    payload_json IS NULL
                    OR trim(payload_json) = ''
                    OR payload_json LIKE '%…%'
                    OR payload_json LIKE '%\\u2026%'
                    OR payload_json LIKE '%Historisk opslag for%'
                    OR payload_json LIKE '%ingen betydningsangivelse%'
                    OR payload_json LIKE '%SITATER%'
                )
                """
            )
            deleted += cur_online.rowcount

        cur = conn.execute("SELECT word, headword, html_content, synonyms_json FROM definitions")
        to_delete = []
        to_update = []
        for row in cur.fetchall():
            word = row[0]
            raw_hw = row[1] or ""
            html = (row[2] or "").strip()
            syn_json = row[3] or "[]"

            clean_hw, extra_syns = sanitize_headword(raw_hw or word)
            clean_w, _ = sanitize_headword(word)
            if not clean_hw and not clean_w:
                to_delete.append(word)
                continue

            effective_hw = clean_hw or clean_w or word

            if not html:
                to_delete.append(word)
                continue
            if corrupted_pos_pattern.search(html):
                to_delete.append(word)
                continue
            if not any(marker in html for marker in ["<ol>", "<li>", "▸", "•", "<p>", "[Historisk kontekst]"]):
                to_delete.append(word)
                continue

            # Check if definition is merely an author signature or unparsed citation
            soup = BeautifulSoup(html, "html.parser")
            has_valid_sense = False
            for li in soup.find_all("li"):
                li_txt = re.sub(r"^\([^)]+\)\s*", "", li.get_text(" ", strip=True)).strip()
                if is_valid_definition(li_txt):
                    has_valid_sense = True
                    break
            if not has_valid_sense and "▸" not in html and "•" not in html and "[Historisk kontekst]" not in html:
                to_delete.append(word)
                continue

            # Repair typography spacing and e-ink symbols in cached html
            repaired_html = html
            if "▸" in repaired_html:
                repaired_html = repaired_html.replace("▸", "•")
            if "|" in repaired_html:
                repaired_html = re.sub(r"\s*\|\s*", "; ", repaired_html)

            if re.search(r"[a-zæøåA-ZÆØÅ0-9]ell\.", repaired_html) or re.search(r"\b(?:m\.|jf\.)[a-zæøåA-ZÆØÅ0-9]", repaired_html):
                repaired_html = re.sub(r"([a-zæøåA-ZÆØÅ0-9])(ell?\.)", r"\1 \2", repaired_html)
                repaired_html = re.sub(r"\b(ell?\.)([a-zæøåA-ZÆØÅ0-9])", r"\1 \2", repaired_html)
                repaired_html = re.sub(r"([a-zæøåA-ZÆØÅ0-9])(jf\.)", r"\1 \2", repaired_html)
                repaired_html = re.sub(r"\b(jf\.)([a-zæøåA-ZÆØÅ0-9])", r"\1 \2", repaired_html)
                repaired_html = re.sub(r"\b(m\.)([a-zæøåA-ZÆØÅ0-9])", r"\1 \2", repaired_html)

            # Update headword in HTML header if changed
            if effective_hw != raw_hw:
                repaired_html = re.sub(
                    r"(<div><b>)[^<]+(</b>)",
                    lambda m: f"{m.group(1)}{html_lib.escape(effective_hw, quote=True)}{m.group(2)}",
                    repaired_html,
                    count=1,
                )

            # Polish single-layer ODS entries and suppress identical headword parentheses
            m_header = re.search(r"<div><b>([^<]+)</b>(?:\s*<i>([^<]*)</i>)?\s*<small>\(([^)]+)\)</small></div>", repaired_html)
            if m_header:
                hw_text = m_header.group(1).strip()
                pos_html = f" <i>{m_header.group(2).strip()}</i>" if m_header.group(2) else ""
                paren_text = m_header.group(3).strip()
                if (
                    paren_text.lower() == hw_text.lower()
                    or paren_text.replace("-", "").lower() == hw_text.replace("-", "").lower()
                ):
                    repaired_html = repaired_html.replace(
                        m_header.group(0),
                        f"<div><b>{hw_text}</b>{pos_html}</div>"
                    )

            # Strip dangling syntax tails caused by example removal in single-layer ODS entries
            is_single_layer_ods = (
                "Kilde: ODS" in repaired_html
                and "•" not in repaired_html
                and "[Historisk kontekst]" not in repaired_html
            )
            if is_single_layer_ods:
                from ordpresse.sources.ods_scraper import DANGLING_SYNTAX_TAIL_RE
                def _clean_tail(match):
                    content = match.group(1)
                    if DANGLING_SYNTAX_TAIL_RE.search(content):
                        cleaned_content = DANGLING_SYNTAX_TAIL_RE.sub("", content).strip().rstrip(";,").strip()
                        if cleaned_content and not cleaned_content.endswith((".", "!", "?")):
                            cleaned_content += "."
                        return f"<li>{cleaned_content}</li>"
                    return match.group(0)

                repaired_html = re.sub(r"<li>(.*?)</li>", _clean_tail, repaired_html)

            try:
                syn_list = json.loads(syn_json)
            except Exception:
                syn_list = []
            if extra_syns:
                syn_list = list(set(syn_list) | extra_syns)
                syn_json = json.dumps(syn_list, ensure_ascii=False)

            if repaired_html != html or effective_hw != raw_hw or extra_syns:
                to_update.append((repaired_html, effective_hw, syn_json, word))

        if to_delete:
            conn.executemany("DELETE FROM definitions WHERE word = ?", [(w,) for w in to_delete])
            deleted += len(to_delete)

        if to_update:
            conn.executemany("UPDATE definitions SET html_content = ?, headword = ?, synonyms_json = ? WHERE word = ?", to_update)

        return deleted


def init_cache_db(conn: sqlite3.Connection) -> None:
    """Create schema for scraped article cache, API keys, and KOReader online cache."""
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS definitions (
                word TEXT PRIMARY KEY,
                source TEXT,
                headword TEXT,
                html_content TEXT,
                synonyms_json TEXT,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_cache_headword ON definitions(headword);
            CREATE TABLE IF NOT EXISTS not_found_words (
                word TEXT PRIMARY KEY,
                checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_not_found_word ON not_found_words(word);

            CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                revoked_at TEXT,
                last_used_at TEXT,
                lookup_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash);

            CREATE TABLE IF NOT EXISTS online_lookup_cache (
                lookup_key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                payload_json TEXT,
                created_at INTEGER NOT NULL,
                expires_at INTEGER
            );

            CREATE TABLE IF NOT EXISTS admin_auth (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS app_security (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                session_secret TEXT NOT NULL,
                session_epoch INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS downloaded_books (
                md5 TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                filename TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                format TEXT NOT NULL DEFAULT 'epub',
                cover_url TEXT,
                download_source TEXT DEFAULT 'libgen',
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_accessed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_books_downloaded_at ON downloaded_books(downloaded_at DESC);

            CREATE TABLE IF NOT EXISTS reading_progress (
                book_key TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                normalized_key TEXT NOT NULL DEFAULT '',
                partial_md5 TEXT NOT NULL DEFAULT '',
                percentage REAL NOT NULL DEFAULT 0.0,
                xpointer TEXT NOT NULL DEFAULT '',
                chapter_index INTEGER,
                paragraph_index INTEGER,
                device_name TEXT NOT NULL DEFAULT 'Ukendt enhed',
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reading_progress_md5 ON reading_progress(partial_md5);
            CREATE INDEX IF NOT EXISTS idx_reading_progress_norm ON reading_progress(normalized_key);

            CREATE TABLE IF NOT EXISTS reader_highlights (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_title TEXT NOT NULL DEFAULT '',
                book_author TEXT NOT NULL DEFAULT '',
                chapter TEXT NOT NULL DEFAULT '',
                page TEXT NOT NULL DEFAULT '',
                quote_text TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                device_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                dedup_hash TEXT NOT NULL UNIQUE
            );
            CREATE INDEX IF NOT EXISTS idx_reader_highlights_book ON reader_highlights(book_title);

            CREATE TABLE IF NOT EXISTS reader_vocab (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word TEXT NOT NULL,
                context TEXT NOT NULL DEFAULT '',
                book_title TEXT NOT NULL DEFAULT '',
                device_name TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL DEFAULT 0,
                dedup_hash TEXT NOT NULL UNIQUE
            );
            CREATE INDEX IF NOT EXISTS idx_reader_vocab_word ON reader_vocab(word);

            CREATE TABLE IF NOT EXISTS saved_articles (
                md5 TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT 'Web-artikel',
                source_url TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                language TEXT NOT NULL DEFAULT 'da',
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_saved_articles_created ON saved_articles(created_at DESC);

            CREATE TABLE IF NOT EXISTS goodreads_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER NOT NULL DEFAULT 0,
                cookie_header TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL DEFAULT '',
                user_name TEXT NOT NULL DEFAULT '',
                session_valid INTEGER NOT NULL DEFAULT 0,
                last_verified_at TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                notify_webhook_url TEXT NOT NULL DEFAULT '',
                min_progress_delta REAL NOT NULL DEFAULT 5.0,
                start_threshold_pct REAL NOT NULL DEFAULT 10.0,
                finish_threshold_pct REAL NOT NULL DEFAULT 98.0,
                crosspoint_enabled INTEGER NOT NULL DEFAULT 0,
                crosspoint_url TEXT NOT NULL DEFAULT 'https://sync.crosspointreader.com',
                crosspoint_username TEXT NOT NULL DEFAULT '',
                crosspoint_auth_key TEXT NOT NULL DEFAULT '',
                crosspoint_poll_seconds INTEGER NOT NULL DEFAULT 300,
                crosspoint_last_poll_at TEXT NOT NULL DEFAULT '',
                crosspoint_last_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS crosspoint_snapshots (
                document TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                authors TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL DEFAULT '',
                percentage REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT '',
                device TEXT NOT NULL DEFAULT '',
                remote_timestamp INTEGER NOT NULL DEFAULT 0,
                synced_to_goodreads INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_cp_snap_ts ON crosspoint_snapshots(remote_timestamp DESC);

            CREATE TABLE IF NOT EXISTS goodreads_want_to_read (
                goodreads_book_id TEXT PRIMARY KEY,
                work_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                norm_key TEXT NOT NULL DEFAULT '',
                isbn13 TEXT NOT NULL DEFAULT '',
                isbn10 TEXT NOT NULL DEFAULT '',
                num_pages INTEGER NOT NULL DEFAULT 0,
                pub_year TEXT NOT NULL DEFAULT '',
                edition_format TEXT NOT NULL DEFAULT '',
                cover_url TEXT NOT NULL DEFAULT '',
                ratings_count INTEGER NOT NULL DEFAULT 0,
                avg_rating REAL,
                review_id TEXT NOT NULL DEFAULT '',
                fetched_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_gr_wtr_norm ON goodreads_want_to_read(norm_key);
            CREATE INDEX IF NOT EXISTS idx_gr_wtr_isbn13 ON goodreads_want_to_read(isbn13);

            CREATE TABLE IF NOT EXISTS goodreads_book_mappings (
                book_key TEXT PRIMARY KEY,
                partial_md5 TEXT NOT NULL DEFAULT '',
                normalized_key TEXT NOT NULL DEFAULT '',
                isbn13 TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                goodreads_book_id TEXT NOT NULL DEFAULT '',
                goodreads_work_id TEXT NOT NULL DEFAULT '',
                goodreads_review_id TEXT NOT NULL DEFAULT '',
                matched_title TEXT NOT NULL DEFAULT '',
                matched_author TEXT NOT NULL DEFAULT '',
                matched_edition TEXT NOT NULL DEFAULT '',
                matched_pages INTEGER NOT NULL DEFAULT 0,
                matched_year TEXT NOT NULL DEFAULT '',
                matched_cover_url TEXT NOT NULL DEFAULT '',
                match_source TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'pending',
                candidates_json TEXT NOT NULL DEFAULT '[]',
                last_synced_pct REAL NOT NULL DEFAULT 0.0,
                last_synced_shelf TEXT NOT NULL DEFAULT '',
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT '',
                rating INTEGER NOT NULL DEFAULT 0,
                is_reread INTEGER NOT NULL DEFAULT 0,
                last_sync_at INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_gr_map_md5 ON goodreads_book_mappings(partial_md5);
            CREATE INDEX IF NOT EXISTS idx_gr_map_norm ON goodreads_book_mappings(normalized_key);
            CREATE INDEX IF NOT EXISTS idx_gr_map_status ON goodreads_book_mappings(status);

            CREATE TABLE IF NOT EXISTS goodreads_sync_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_key TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                processed_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_gr_queue_status ON goodreads_sync_queue(status, created_at);

            CREATE TABLE IF NOT EXISTS lookup_misses (
                word TEXT PRIMARY KEY,
                miss_count INTEGER NOT NULL DEFAULT 1,
                last_queried_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_lookup_misses_count ON lookup_misses(miss_count DESC, last_queried_at DESC);

            CREATE TABLE IF NOT EXISTS book_metadata_cache (
                cache_key TEXT PRIMARY KEY,
                md5 TEXT NOT NULL DEFAULT '',
                isbn13 TEXT NOT NULL DEFAULT '',
                norm_key TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                sources_json TEXT NOT NULL DEFAULT '[]',
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_book_meta_md5 ON book_metadata_cache(md5);
            CREATE INDEX IF NOT EXISTS idx_book_meta_isbn13 ON book_metadata_cache(isbn13);
            CREATE INDEX IF NOT EXISTS idx_book_meta_norm ON book_metadata_cache(norm_key);

            CREATE TABLE IF NOT EXISTS book_direct_downloads (
                md5 TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS discovery_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                llm_api_base_url TEXT NOT NULL DEFAULT 'https://api.openai.com/v1',
                llm_api_key TEXT NOT NULL DEFAULT '',
                llm_model TEXT NOT NULL DEFAULT 'gpt-4o-mini',
                hardcover_api_token TEXT NOT NULL DEFAULT '',
                enable_time_decay_beta INTEGER NOT NULL DEFAULT 0,
                blocked_authors_json TEXT NOT NULL DEFAULT '[]',
                blocked_genres_json TEXT NOT NULL DEFAULT '[]',
                preferred_languages_json TEXT NOT NULL DEFAULT '["da","en"]',
                auto_fetch_enabled INTEGER NOT NULL DEFAULT 0,
                auto_fetch_min_score REAL NOT NULL DEFAULT 85.0,
                auto_fetch_max_per_run INTEGER NOT NULL DEFAULT 2,
                auto_fetch_feeds_json TEXT NOT NULL DEFAULT '["for_you","tbr","hunt"]',
                auto_fetch_format TEXT NOT NULL DEFAULT 'epub',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS discovery_auto_fetches (
                candidate_id INTEGER PRIMARY KEY REFERENCES book_candidates(id) ON DELETE CASCADE,
                normalized_key TEXT NOT NULL DEFAULT '',
                feed_source TEXT NOT NULL DEFAULT '',
                score REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'queued',
                md5 TEXT NOT NULL DEFAULT '',
                job_id TEXT NOT NULL DEFAULT '',
                matched_title TEXT NOT NULL DEFAULT '',
                matched_author TEXT NOT NULL DEFAULT '',
                matched_format TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                attempted_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_disc_autofetch_norm ON discovery_auto_fetches(normalized_key);
            CREATE INDEX IF NOT EXISTS idx_disc_autofetch_status ON discovery_auto_fetches(status, attempted_at DESC);

            CREATE TABLE IF NOT EXISTS discovery_signals (
                signal_key TEXT PRIMARY KEY,
                goodreads_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                normalized_key TEXT NOT NULL DEFAULT '',
                signal_type TEXT NOT NULL,
                weight REAL NOT NULL DEFAULT 1.0,
                rating INTEGER NOT NULL DEFAULT 0,
                review_text TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                dnf_overridden INTEGER NOT NULL DEFAULT 0,
                progress_pct REAL NOT NULL DEFAULT 0.0,
                signal_date TEXT NOT NULL DEFAULT '',
                candidate_id INTEGER,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_disc_sig_type ON discovery_signals(signal_type, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_disc_sig_norm ON discovery_signals(normalized_key);
            CREATE INDEX IF NOT EXISTS idx_disc_sig_gr ON discovery_signals(goodreads_id);

            CREATE TABLE IF NOT EXISTS author_profiles (
                author_key TEXT PRIMARY KEY,
                author_name TEXT NOT NULL DEFAULT '',
                profile_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS book_candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                goodreads_id TEXT UNIQUE,
                hardcover_id TEXT NOT NULL DEFAULT '',
                openlibrary_key TEXT NOT NULL DEFAULT '',
                isbn13 TEXT NOT NULL DEFAULT '',
                normalized_key TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT '',
                language TEXT NOT NULL DEFAULT '',
                pages INTEGER NOT NULL DEFAULT 0,
                pub_year INTEGER,
                cover_url TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'cf',
                goodreads_rating REAL,
                goodreads_ratings_count INTEGER NOT NULL DEFAULT 0,
                goodreads_rating_checked_at TEXT NOT NULL DEFAULT '',
                raw_context_json TEXT NOT NULL DEFAULT '{}',
                profile_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_book_cand_norm ON book_candidates(normalized_key);
            CREATE INDEX IF NOT EXISTS idx_book_cand_source ON book_candidates(source);
            CREATE INDEX IF NOT EXISTS idx_book_cand_ol ON book_candidates(openlibrary_key);

            CREATE TABLE IF NOT EXISTS user_taste_summary (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                core_summary TEXT NOT NULL DEFAULT '',
                hypotheses_json TEXT NOT NULL DEFAULT '[]',
                time_decay_enabled INTEGER NOT NULL DEFAULT 0,
                signals_count_at_gen INTEGER NOT NULL DEFAULT 0,
                generated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS calibration_responses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tested_axis TEXT NOT NULL,
                premise_a TEXT NOT NULL,
                premise_b TEXT NOT NULL,
                choice TEXT NOT NULL,
                optional_note TEXT,
                created_at TEXT NOT NULL,
                compressed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS book_recommendations (
                candidate_id INTEGER NOT NULL REFERENCES book_candidates(id) ON DELETE CASCADE,
                feed_type TEXT NOT NULL,
                rerank_score REAL NOT NULL DEFAULT 0.0,
                reasoning TEXT NOT NULL DEFAULT '',
                match_reason TEXT NOT NULL DEFAULT '',
                is_wildcard_rescue INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (candidate_id, feed_type)
            );

            CREATE TABLE IF NOT EXISTS book_hunts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                seed_authors_json TEXT NOT NULL DEFAULT '[]',
                seed_shelves_json TEXT NOT NULL DEFAULT '[]',
                languages_json TEXT NOT NULL DEFAULT '["da", "en"]',
                last_run_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS book_hunt_matches (
                hunt_id INTEGER NOT NULL REFERENCES book_hunts(id) ON DELETE CASCADE,
                candidate_id INTEGER NOT NULL REFERENCES book_candidates(id) ON DELETE CASCADE,
                concept_score REAL NOT NULL DEFAULT 0.0,
                taste_score REAL NOT NULL DEFAULT 0.0,
                combined_score REAL NOT NULL DEFAULT 0.0,
                reasoning TEXT NOT NULL DEFAULT '',
                evidence_summary TEXT NOT NULL DEFAULT '',
                taste_match_reason TEXT NOT NULL DEFAULT '',
                evaluated_at TEXT NOT NULL,
                PRIMARY KEY (hunt_id, candidate_id)
            );

            CREATE TABLE IF NOT EXISTS hardcover_progress_sync (
                book_key TEXT PRIMARY KEY,
                normalized_key TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                hardcover_book_id TEXT NOT NULL DEFAULT '',
                hardcover_user_book_id TEXT NOT NULL DEFAULT '',
                hardcover_edition_id TEXT NOT NULL DEFAULT '',
                hardcover_pages INTEGER NOT NULL DEFAULT 0,
                last_synced_status_id INTEGER NOT NULL DEFAULT 0,
                last_synced_pct REAL NOT NULL DEFAULT 0.0,
                last_synced_at TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_hc_prog_norm ON hardcover_progress_sync(normalized_key);
            """
        )
        # Ensure CrossPoint columns exist on pre-existing goodreads_config tables
        cols = {row[1] for row in conn.execute("PRAGMA table_info(goodreads_config)").fetchall()}
        migrations = [
            ("crosspoint_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("crosspoint_url", "TEXT NOT NULL DEFAULT 'https://sync.crosspointreader.com'"),
            ("crosspoint_username", "TEXT NOT NULL DEFAULT ''"),
            ("crosspoint_auth_key", "TEXT NOT NULL DEFAULT ''"),
            ("crosspoint_poll_seconds", "INTEGER NOT NULL DEFAULT 300"),
            ("crosspoint_last_poll_at", "TEXT NOT NULL DEFAULT ''"),
            ("crosspoint_last_error", "TEXT NOT NULL DEFAULT ''"),
            ("smart_sync_migrated", "INTEGER NOT NULL DEFAULT 0"),
        ]
        for col_name, col_def in migrations:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE goodreads_config ADD COLUMN {col_name} {col_def}")
        if "smart_sync_migrated" not in cols:
            conn.execute(
                "UPDATE goodreads_config SET start_threshold_pct = 10.0, smart_sync_migrated = 1 "
                "WHERE id = 1 AND start_threshold_pct = 2.0"
            )
            conn.execute("UPDATE goodreads_config SET smart_sync_migrated = 1 WHERE id = 1")
        # Ensure llm_disabled, hardcover_disabled, and auto_fetch_* columns exist on pre-existing discovery_config tables
        disc_cols = {row[1] for row in conn.execute("PRAGMA table_info(discovery_config)").fetchall()}
        disc_migrations = [
            ("llm_disabled", "INTEGER NOT NULL DEFAULT 0"),
            ("hardcover_disabled", "INTEGER NOT NULL DEFAULT 0"),
            ("auto_fetch_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("auto_fetch_min_score", "REAL NOT NULL DEFAULT 85.0"),
            ("auto_fetch_max_per_run", "INTEGER NOT NULL DEFAULT 2"),
            ("auto_fetch_feeds_json", "TEXT NOT NULL DEFAULT '[\"for_you\",\"tbr\",\"hunt\"]'"),
            ("auto_fetch_format", "TEXT NOT NULL DEFAULT 'epub'"),
            ("preferred_languages_json", "TEXT NOT NULL DEFAULT '[\"da\",\"en\"]'"),
        ]
        for col_name, col_def in disc_migrations:
            if col_name not in disc_cols:
                conn.execute(f"ALTER TABLE discovery_config ADD COLUMN {col_name} {col_def}")
        wtr_cols = {row[1] for row in conn.execute("PRAGMA table_info(goodreads_want_to_read)").fetchall()}
        if "avg_rating" not in wtr_cols:
            conn.execute("ALTER TABLE goodreads_want_to_read ADD COLUMN avg_rating REAL")
        cand_cols = {row[1] for row in conn.execute("PRAGMA table_info(book_candidates)").fetchall()}
        cand_migrations = [
            ("goodreads_rating", "REAL"),
            ("goodreads_ratings_count", "INTEGER NOT NULL DEFAULT 0"),
            ("goodreads_rating_checked_at", "TEXT NOT NULL DEFAULT ''"),
        ]
        for col_name, col_def in cand_migrations:
            if col_name not in cand_cols:
                conn.execute(f"ALTER TABLE book_candidates ADD COLUMN {col_name} {col_def}")
    clean_corrupted_cached_definitions(conn)


class Database:
    """Convenient context wrapper for datasets and cache SQLite interactions."""

    def __init__(
        self,
        datasets_path: Optional[Path] = None,
        cache_path: Optional[Path] = None,
        bulk_mode: bool = False,
    ):
        from ordpresse import config as _cfg

        self.datasets_path = datasets_path if datasets_path is not None else _cfg.DATASETS_DB_PATH
        self.cache_path = cache_path if cache_path is not None else _cfg.CACHE_DB_PATH
        self.bulk_mode = bulk_mode
        self._write_lock = _get_path_lock(self.cache_path)
        self._datasets_lock = _get_path_lock(self.datasets_path)
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._opened_conns: list[sqlite3.Connection] = []

    @property
    def datasets_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "datasets_conn", None)
        if conn is not None:
            return conn
        key = str(self.datasets_path.resolve())
        with _INIT_LOCK:
            existed = self.datasets_path.exists()
            conn = get_connection(
                self.datasets_path,
                synchronous_off=self.bulk_mode,
            )
            needs_init = (not existed) or (key not in _INITIALIZED_DATASETS_PATHS)
            if not needs_init:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cor_forms'"
                ).fetchone()
                if has_table is None:
                    needs_init = True
            if needs_init:
                init_datasets_db(conn)
                _INITIALIZED_DATASETS_PATHS.add(key)
        self._local.datasets_conn = conn
        with self._conns_lock:
            self._opened_conns.append(conn)
        return conn

    @property
    def cache_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "cache_conn", None)
        if conn is not None:
            return conn
        key = str(self.cache_path.resolve())
        with _INIT_LOCK:
            existed = self.cache_path.exists()
            conn = get_connection(self.cache_path)
            needs_init = (not existed) or (key not in _INITIALIZED_CACHE_PATHS)
            if not needs_init:
                found_tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('definitions', 'book_hunts')"
                    ).fetchall()
                }
                if len(found_tables) < 2:
                    needs_init = True
            if needs_init:
                init_cache_db(conn)
                _INITIALIZED_CACHE_PATHS.add(key)
        self._local.cache_conn = conn
        with self._conns_lock:
            self._opened_conns.append(conn)
        return conn

    def close(self) -> None:
        with self._conns_lock:
            for c in self._opened_conns:
                try:
                    c.close()
                except Exception:
                    pass
            self._opened_conns.clear()
        self._local = threading.local()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    # --- Cache queries ---

    def clean_corrupted_cached_definitions(self) -> int:
        """Purge corrupted scraper entries, SITATER/adjektiv leaks, and empty skeleton definitions."""
        if not self.cache_path.exists():
            return 0
        with self._write_lock:
            return clean_corrupted_cached_definitions(self.cache_conn)

    def clean_dummy_cached_definitions(self) -> int:
        """Alias for clean_corrupted_cached_definitions."""
        return self.clean_corrupted_cached_definitions()

    def get_cached_definition(self, word: str) -> Optional[dict]:
        """Alias for get_cached to match v3 spec."""
        return self.get_cached(word)

    def get_cached(self, word: str) -> Optional[dict]:
        with self._write_lock:
            cur = self.cache_conn.cursor()
            w = word.strip().lower()
            cur.execute(
                "SELECT word, source, headword, html_content, synonyms_json FROM definitions WHERE word = ? OR LOWER(headword) = ? LIMIT 1",
                (w, w),
            )
            row = cur.fetchone()
            if not row:
                w_nohyphen = w.replace("-", "")
                cur.execute(
                    "SELECT word, source, headword, html_content, synonyms_json FROM definitions WHERE REPLACE(LOWER(headword), '-', '') = ? LIMIT 1",
                    (w_nohyphen,),
                )
                row = cur.fetchone()
            if not row:
                # Fallback: check if 'w' matches an inflected surface form recorded in synonyms_json
                cur.execute(
                    "SELECT word, source, headword, html_content, synonyms_json FROM definitions WHERE synonyms_json LIKE ? LIMIT 20",
                    (f'%"{w}"%',),
                )
                for cand in cur.fetchall():
                    try:
                        syns = json.loads(cand["synonyms_json"]) if cand["synonyms_json"] else []
                        if any(s.strip().lower() == w or s.strip().lower().replace("-", "") == w.replace("-", "") for s in syns):
                            row = cand
                            break
                    except Exception:
                        continue
            if not row:
                return None
            html_content = row["html_content"] or ""
            if ("Historisk opslag for »" in html_content or
                "SITATER" in html_content or
                bool(re.search(r"<i>[^<]*(?:adjektiv|substantiv)</i>", html_content)) or
                not any(m in html_content for m in ["<ol>", "<li>", "▸", "•", "<p>", "[Historisk kontekst]"])):
                with self.cache_conn:
                    self.cache_conn.execute("DELETE FROM definitions WHERE word = ?", (row["word"],))
                return None
            synonyms = json.loads(row["synonyms_json"]) if row["synonyms_json"] else []
            return {
                "word": row["word"],
                "source": row["source"],
                "headword": row["headword"],
                "html_content": html_content,
                "synonyms": synonyms,
            }

    def set_not_found(self, word: str) -> None:
        """Record that a word was queried online and has no article on ODS/ordnet.dk."""
        w = word.strip().lower()
        if not w:
            return
        with self._write_lock:
            with self.cache_conn:
                self.cache_conn.execute(
                    "INSERT OR IGNORE INTO not_found_words (word) VALUES (?)", (w,)
                )

    def get_not_found_words(self) -> set[str]:
        """Fetch all words known to have no article on ODS."""
        if not self.cache_path.exists():
            return set()
        cur = self.cache_conn.cursor()
        cur.execute("SELECT word FROM not_found_words")
        return {r[0] for r in cur.fetchall()}

    def delete_cached(self, word: str) -> bool:
        """Delete an entry from definitions by word key."""
        w = word.strip().lower()
        if not w:
            return False
        with self._write_lock:
            with self.cache_conn:
                cur = self.cache_conn.execute("DELETE FROM definitions WHERE word = ?", (w,))
                return cur.rowcount > 0

    def set_cached(
        self,
        word: str,
        source: str,
        headword: str,
        html_content: str,
        synonyms: list[str],
    ) -> None:
        w_clean = word.strip().lower()
        with self._write_lock:
            with self.cache_conn:
                self.cache_conn.execute(
                    """
                    INSERT OR REPLACE INTO definitions (word, source, headword, html_content, synonyms_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        w_clean,
                        source,
                        headword,
                        html_content,
                        json.dumps(synonyms, ensure_ascii=False),
                    ),
                )
                self.cache_conn.execute(
                    "DELETE FROM lookup_misses WHERE word = ?",
                    (w_clean,),
                )

    def record_lookup_miss(self, word: str) -> None:
        """Record an unresolved live lookup query for prioritization in future dictionary builds."""
        w = (word or "").strip().lower()
        if not w or len(w) > 80:
            return
        with self._write_lock:
            with self.cache_conn:
                self.cache_conn.execute(
                    """
                    INSERT INTO lookup_misses (word, miss_count, last_queried_at)
                    VALUES (?, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT(word) DO UPDATE SET
                        miss_count = miss_count + 1,
                        last_queried_at = CURRENT_TIMESTAMP
                    """,
                    (w,),
                )

    def list_lookup_misses(self, limit: int = 50) -> list[dict]:
        """List unresolved live lookup misses ordered by query frequency and recency."""
        if not self.cache_path.exists():
            return []
        cur = self.cache_conn.cursor()
        cur.execute(
            "SELECT word, miss_count, last_queried_at FROM lookup_misses ORDER BY miss_count DESC, last_queried_at DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [dict(r) for r in cur.fetchall()]

    def clear_lookup_miss(self, word: str) -> bool:
        """Delete a word from lookup_misses."""
        w = (word or "").strip().lower()
        if not w or not self.cache_path.exists():
            return False
        with self._write_lock:
            with self.cache_conn:
                cur = self.cache_conn.execute("DELETE FROM lookup_misses WHERE word = ?", (w,))
                return cur.rowcount > 0

    def save_cached_definition(
        self,
        word: str,
        headword: str,
        html_content: str,
        synonyms: list[str] | None = None,
        source: str = "ddo",
        pos: str = "",
    ) -> None:
        """Alias for set_cached with backwards compatibility."""
        self.set_cached(
            word=word,
            source=source,
            headword=headword,
            html_content=html_content,
            synonyms=synonyms or [],
        )

    def get_all_cached_definitions(self) -> list[dict]:
        """Fetch all previously scraped or cached definitions from cache.sqlite3."""
        if not self.cache_path.exists():
            return []
        cur = self.cache_conn.cursor()
        cur.execute(
            "SELECT word, source, headword, html_content, synonyms_json FROM definitions"
        )
        rows = cur.fetchall()
        results = []
        for r in rows:
            synonyms = json.loads(r["synonyms_json"]) if r["synonyms_json"] else []
            results.append({
                "word": r["word"],
                "source": r["source"],
                "headword": r["headword"],
                "html_content": r["html_content"],
                "synonyms": synonyms,
            })
        return results

    # --- ODS Form queries ---

    def lookup_ods_inflection(self, lower_word: str) -> list[dict]:
        """Lookup an inflected form or word in ODS fullforms table."""
        if not self.datasets_path.exists():
            return []
        cur = self.datasets_conn.cursor()
        cur.execute(
            """
            SELECT headword, homograph, pos, ods_id, inflected_raw
            FROM ods_forms
            WHERE inflected_lower = ?
            LIMIT 20
            """,
            (lower_word,),
        )
        return [dict(r) for r in cur.fetchall()]

    def lookup_ods_headword_inflections(self, headword: str) -> list[str]:
        """Find all inflected surface forms recorded for a given ODS headword."""
        if not self.datasets_path.exists():
            return []
        cur = self.datasets_conn.cursor()
        cur.execute(
            """
            SELECT DISTINCT inflected_raw
            FROM ods_forms
            WHERE headword = ?
            LIMIT 100
            """,
            (headword,),
        )
        hw_low = headword.lower()
        return [
            r[0]
            for r in cur.fetchall()
            if not is_redundant_genitive(r[0].lower(), hw_low)
            and not is_invalid_synthetic_form(hw_low, r[0].lower())
            and not is_artificial_ods_synonym(r[0], hw_low)
            and not r[0].endswith(".")
            and r[0].lower() != "aarh"
        ]

    def lookup_ods_forms_batch(self, words: list[str]) -> dict[str, tuple[str, str]]:
        """Bulk-lookup inflected words to find their ODS headwords and POS in SQLite."""
        if not self.datasets_path.exists() or not words:
            return {}
        cur = self.datasets_conn.cursor()
        results: dict[str, tuple[str, str]] = {}
        unique_words = list({w.lower() for w in words if w})
        chunk_size = 500
        for i in range(0, len(unique_words), chunk_size):
            chunk = unique_words[i : i + chunk_size]
            placeholders = ",".join(["?"] * len(chunk))
            cur.execute(
                f"SELECT lower(inflected_lower), lower(headword), pos FROM ods_forms WHERE inflected_lower IN ({placeholders})",
                chunk,
            )
            for inf, hw, pos in cur.fetchall():
                if inf not in results:
                    results[inf] = (hw, pos or "")
        return results

    def lookup_cor_forms_batch(self, words: list[str]) -> dict[str, list[dict[str, str]]]:
        """Bulk-lookup inflected words to find their COR lemmas, POS, and lemma_id in SQLite."""
        if not self.datasets_path.exists() or not words:
            return {}
        from ordpresse.orthography import historical_aa_to_modern

        cur = self.datasets_conn.cursor()
        results: dict[str, list[dict[str, str]]] = {}

        # Build query set and map normalized/modern variants back to the original token
        query_map: dict[str, set[str]] = {}
        for w in words:
            if not w:
                continue
            wl = w.lower()
            query_map.setdefault(wl, set()).add(wl)
            if "aa" in wl:
                mod_aa = historical_aa_to_modern(wl).lower()
                query_map.setdefault(mod_aa, set()).add(wl)

        unique_queries = list(query_map.keys())
        chunk_size = 500
        for i in range(0, len(unique_queries), chunk_size):
            chunk = unique_queries[i : i + chunk_size]
            placeholders = ",".join(["?"] * len(chunk))
            cur.execute(
                f"""
                SELECT lower(fullform), lower(lemma), pos, lemma_id
                FROM cor_forms
                WHERE fullform IN ({placeholders})
                  AND (norm_status != 'U' OR norm_status IS NULL)
                  AND fullform NOT LIKE '-%'
                  AND fullform NOT LIKE '%-'
                """,
                chunk,
            )
            for ff, lem, pos, lid in cur.fetchall():
                if ff.startswith("-") or ff.endswith("-"):
                    continue
                entry = {"lemma": lem, "pos": pos or "", "lemma_id": lid or ""}
                for original_w in query_map.get(ff, []):
                    if original_w not in results:
                        results[original_w] = []
                    if not any(e["lemma"] == lem and e["pos"] == (pos or "") for e in results[original_w]):
                        results[original_w].append(entry)
        return results

    # --- COR queries ---

    def lookup_cor_lemma_definitions(self, lemma_or_word: str) -> list[dict]:
        """Lookup modern DDO/COR definitions and examples for a lemma or fullform."""
        if not self.datasets_path.exists():
            return []
        cur = self.datasets_conn.cursor()
        cur.execute(
            """
            SELECT cs.sense_id, cs.lemma_id, cs.lemma, cs.pos, cd.definition, cd.examples
            FROM cor_sem cs
            JOIN cor_definitions cd ON cd.sense_id = cs.sense_id
            WHERE cs.lemma = ?
            UNION
            SELECT cs.sense_id, cs.lemma_id, cs.lemma, cs.pos, cd.definition, cd.examples
            FROM cor_forms cf
            JOIN cor_sem cs ON cs.lemma_id = cf.lemma_id
            JOIN cor_definitions cd ON cd.sense_id = cs.sense_id
            WHERE cf.fullform = ?
            UNION
            SELECT cs.sense_id, cs.lemma_id, cs.lemma, cs.pos, cd.definition, cd.examples
            FROM cor_forms cf
            JOIN cor_sem cs ON cs.lemma_id = cf.lemma_id
            JOIN cor_definitions cd ON cd.sense_id = cs.sense_id
            WHERE cf.lemma = ?
            LIMIT 30
            """,
            (lemma_or_word, lemma_or_word, lemma_or_word),
        )
        rows = cur.fetchall()
        results = []
        for r in rows:
            d = dict(r)
            sid = d.get("sense_id", "")
            lem = d.get("lemma", "").lower()
            if sid in COR_SEM_ID_COMPLETIONS and (d["definition"].endswith("…") or d["definition"].endswith("...")):
                d["definition"] = COR_SEM_ID_COMPLETIONS[sid]
            elif lem in COR_SEM_DEFINITION_COMPLETIONS and (d["definition"].endswith("…") or d["definition"].endswith("...")):
                d["definition"] = COR_SEM_DEFINITION_COMPLETIONS[lem]
            if d.get("examples") and "|" in d["examples"]:
                d["examples"] = d["examples"].split("|")[0].strip()
            results.append(d)
        return results

    def lookup_cor_inflections(self, lemma: str, pos: Optional[str] = None) -> list[str]:
        """Find all inflected forms for a lemma in COR, optionally filtered by POS."""
        if not self.datasets_path.exists():
            return []
        cur = self.datasets_conn.cursor()
        cur.execute(
            """
            SELECT DISTINCT fullform, pos
            FROM cor_forms
            WHERE lemma = ?
              AND (norm_status IS NULL OR norm_status != 'U')
              AND fullform NOT LIKE '-%'
              AND fullform NOT LIKE '%-'
            LIMIT 100
            """,
            (lemma,),
        )
        rows = cur.fetchall()
        norm_filter_pos = normalize_pos(pos) if pos else None
        results = []
        for r in rows:
            ff = r[0]
            if ff.startswith("-") or ff.endswith("-"):
                continue
            r_pos = normalize_pos(r[1] or "")
            if norm_filter_pos and r_pos:
                if not (r_pos == norm_filter_pos or r_pos.startswith(norm_filter_pos[:2])):
                    continue
            if norm_filter_pos and norm_filter_pos.startswith("sb"):
                added = ff[len(lemma):].lower()
                if added in ("ede", "te", "ende", "des"):
                    continue

            ff_low = ff.lower()
            lem_low = lemma.lower()
            if ff.endswith(".") or ff_low == "aarh":
                continue
            if (
                is_redundant_genitive(ff_low, lem_low, pos=norm_filter_pos)
                or is_invalid_synthetic_form(lem_low, ff_low)
                or is_artificial_ods_synonym(ff, lem_low)
            ):
                continue

            results.append(ff)
        return results

    def get_all_cor_lemmas_with_definitions(self, limit: Optional[int] = None) -> list[dict]:
        """Fetch all lemmas that have definitions in COR, along with their inflections."""
        if not self.datasets_path.exists():
            return []
        if limit is not None and limit <= 0:
            return []
        cur = self.datasets_conn.cursor()
        base_sql = """
            SELECT cs.sense_id, cs.lemma_id, cs.lemma, cs.pos, cd.definition, cd.examples
            FROM cor_sem cs
            JOIN cor_definitions cd ON cd.sense_id = cs.sense_id
            WHERE cs.lemma != ''
            """
        if limit is not None:
            cur.execute(base_sql + " LIMIT ?", (int(limit),))
        else:
            cur.execute(base_sql)
        rows = cur.fetchall()
        lemma_map: dict[str, dict] = {}
        id_to_lemma: dict[str, str] = {}
        for r in rows:
            lemma = r["lemma"]
            sid = r["sense_id"]
            lid = r["lemma_id"]
            pos = r["pos"] or ""
            definition = r["definition"]
            lem_lower = lemma.lower()
            if sid in COR_SEM_ID_COMPLETIONS and (definition.endswith("…") or definition.endswith("...")):
                definition = COR_SEM_ID_COMPLETIONS[sid]
            elif lem_lower in COR_SEM_DEFINITION_COMPLETIONS and (definition.endswith("…") or definition.endswith("...")):
                definition = COR_SEM_DEFINITION_COMPLETIONS[lem_lower]
            examples = r["examples"] or ""
            if examples and "|" in examples:
                examples = examples.split("|")[0].strip()

            if lem_lower not in lemma_map:
                lemma_map[lem_lower] = {
                    "lemma": lemma,
                    "poses": [],
                    "defs": [],
                    "lemma_ids": set(),
                    "seen_defs": set(),
                }
            pos_norm = normalize_pos(pos)
            if pos_norm and pos_norm not in lemma_map[lem_lower]["poses"]:
                lemma_map[lem_lower]["poses"].append(pos_norm)
            if lid:
                lemma_map[lem_lower]["lemma_ids"].add(lid)
                id_to_lemma[lid] = lem_lower

            def_key = definition.strip().lower()
            if def_key not in lemma_map[lem_lower]["seen_defs"]:
                lemma_map[lem_lower]["seen_defs"].add(def_key)
                lemma_map[lem_lower]["defs"].append((definition, examples, pos_norm))

        # Bulk pre-populate inflections in a single fast sequential scan (linking by lemma and lemma_id)
        inflections_map: dict[str, set[str]] = {}
        cur.execute(
            """
            SELECT lemma, lemma_id, pos, fullform, norm_status
            FROM cor_forms
            WHERE fullform != ''
              AND (norm_status != 'U' OR norm_status IS NULL)
              AND fullform NOT LIKE '-%'
              AND fullform NOT LIKE '%-'
            """
        )
        for row in cur.fetchall():
            lem = row[0].lower()
            lid = row[1]
            row_pos = normalize_pos(row[2] or "")
            fullform = row[3]
            norm_status = row[4] if len(row) > 4 else ""

            if norm_status == "U":
                continue
            if fullform.startswith("-") or fullform.endswith("-") or fullform.endswith(".") or fullform.lower() == "aarh":
                continue

            target_lem = None
            if lid and lid in id_to_lemma:
                target_lem = id_to_lemma[lid]
            elif lem in lemma_map:
                if row_pos and row_pos in lemma_map[lem]["poses"]:
                    target_lem = lem

            if target_lem:
                # Invariant: A noun ('sb.') can NEVER take verbal inflections (-ede, -te, -ende, -des)
                target_poses = lemma_map[target_lem]["poses"]
                is_pure_noun = all(p.startswith("sb") for p in target_poses)
                if is_pure_noun:
                    added = fullform[len(target_lem):].lower()
                    if added in ("ede", "te", "ende", "des"):
                        continue
                    if row_pos and not row_pos.startswith("sb"):
                        continue

                # Filter out regular genitives and synthetic -ere/-est forms
                ff_low = fullform.lower()
                target_pos = " / ".join(target_poses) if target_poses else row_pos
                if (
                    is_redundant_genitive(ff_low, target_lem, pos=target_pos)
                    or is_invalid_synthetic_form(target_lem, ff_low)
                    or is_artificial_ods_synonym(fullform, target_lem)
                ):
                    continue

                if target_lem not in inflections_map:
                    inflections_map[target_lem] = set()
                if len(inflections_map[target_lem]) < 40:
                    inflections_map[target_lem].add(fullform)

        results = []
        for lem_lower, data in lemma_map.items():
            pos_norm = " / ".join(data["poses"]) if data["poses"] else ""

            # If multiple POS exist, ensure top definitions from each POS are included
            if len(data["poses"]) > 1:
                selected_defs = []
                by_pos: dict[str, list] = {}
                for d, ex, p in data["defs"]:
                    by_pos.setdefault(p, []).append((d, ex, p))
                for p, p_defs in by_pos.items():
                    selected_defs.extend(p_defs[:2])
            else:
                selected_defs = data["defs"][:4]

            modern_senses = [
                SenseItem(
                    definition=f"({d_pos}) {d}" if len(data["poses"]) > 1 and d_pos else d,
                    quote=ex.split("|")[0].strip() if ex else None,
                    source_tag="COR-SEM",
                )
                for d, ex, d_pos in selected_defs
            ]
            inflections = set(inflections_map.get(lem_lower, set()))
            summary_hook = ""  # Rule: No synthesized summary hook for COR-SEM entries

            canonical = CanonicalEntry(
                headword=lem_lower,
                pos=pos_norm,
                inflections=inflections,
                summary_hook=summary_hook,
                modern_senses=modern_senses,
                sources_used=["COR-SEM"],
            )

            # False-friend enrichment rule:
            # If word is in curated 1800s vocabulary, enrich with historical senses and realia note
            if lem_lower in NORDIC_1800S_ENTRIES:
                canonical = enrich_canonical_entry_with_historical(
                    canonical, NORDIC_1800S_ENTRIES[lem_lower]
                )

            html = render_canonical_html(canonical)
            results.append({
                "headword": canonical.headword,
                "html_content": html,
                "synonyms": list(canonical.inflections),
                "canonical_entry": canonical,
                "lemma_ids": list(data.get("lemma_ids", set())),
            })
        return results

    def update_cor_definition(self, lemma_or_id: str, new_definition: str) -> bool:
        """Permanently update a truncated definition in datasets.sqlite3 (cor_definitions)."""
        if not self.datasets_path.exists():
            return False
        target = lemma_or_id.strip()
        with self._datasets_lock:
            conn = self.datasets_conn
            cur = conn.cursor()
            updated = 0
            if target.startswith("COR.SEM."):
                cur.execute(
                    "UPDATE cor_definitions SET definition = ? WHERE sense_id = ?",
                    (new_definition, target),
                )
                updated = cur.rowcount
            else:
                cur.execute(
                    """
                    UPDATE cor_definitions
                    SET definition = ?
                    WHERE sense_id IN (
                        SELECT sense_id FROM cor_sem WHERE lower(lemma) = ?
                    )
                      AND (definition LIKE '%…' OR definition LIKE '%...')
                    """,
                    (new_definition, target.lower()),
                )
                updated = cur.rowcount
            conn.commit()
            return updated > 0

    # ---------------------------------------------------------
    # API Keys & KOReader Online Cache (V10.2 Zero-Trust)
    # ---------------------------------------------------------

    def create_api_key(self, device_name: str, custom_key: Optional[str] = None) -> tuple[str, dict]:
        """Generate a cryptographically secure API key or use custom key, and store its SHA-256 hash."""
        is_custom = bool(custom_key and custom_key.strip())
        if is_custom:
            c = custom_key.strip()
            suffix_raw = c[4:] if c.startswith("ord_") else c
            suffix = re.sub(r"[^a-zA-Z0-9_-]", "", suffix_raw)[:60]
            if len(suffix) < 5:
                raise ValueError("Brugerdefineret API-nøgle skal være mindst 5 alfanumeriske tegn (ekskl. 'ord_').")
            raw_key = f"ord_{suffix}"
        else:
            raw_key = f"ord_{secrets.token_hex(24)}"
        key_prefix = raw_key[:8]
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        created_at = datetime.now(timezone.utc).isoformat()

        with self._write_lock:
            with self.cache_conn as conn:
                existing = conn.execute("SELECT id FROM api_keys WHERE key_hash = ?", (key_hash,)).fetchone()
                if existing:
                    if is_custom:
                        raise ValueError("Denne API-nøgle er allerede i brug eller har tidligere været oprettet.")
                    conn.execute(
                        "UPDATE api_keys SET is_active = 1, device_name = ?, revoked_at = NULL WHERE id = ?",
                        (device_name.strip(), existing["id"]),
                    )
                    key_id = existing["id"]
                else:
                    cursor = conn.execute(
                        """
                        INSERT INTO api_keys (device_name, key_prefix, key_hash, is_active, created_at, lookup_count)
                        VALUES (?, ?, ?, 1, ?, 0)
                        """,
                        (device_name.strip(), key_prefix, key_hash, created_at),
                    )
                    key_id = cursor.lastrowid
                row = conn.execute(
                    """
                    SELECT id, device_name, key_prefix, is_active, created_at, revoked_at, last_used_at, lookup_count
                    FROM api_keys WHERE id = ?
                    """,
                    (key_id,),
                ).fetchone()
                return raw_key, dict(row)

    def get_api_key_by_hash(self, key_hash: str) -> Optional[dict]:
        """Retrieve an API key record by its SHA-256 hash."""
        cur = self.cache_conn.execute(
            """
            SELECT id, device_name, key_prefix, key_hash, is_active, created_at, revoked_at, last_used_at, lookup_count
            FROM api_keys WHERE key_hash = ?
            """,
            (key_hash,),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def record_api_key_usage(self, key_id: int) -> None:
        """Increment lookup count and update last_used_at timestamp."""
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    "UPDATE api_keys SET lookup_count = lookup_count + 1, last_used_at = ? WHERE id = ?",
                    (now, key_id),
                )

    def list_api_keys(self) -> list[dict]:
        """List all registered API keys without exposing key_hash."""
        cur = self.cache_conn.execute(
            """
            SELECT id, device_name, key_prefix, is_active, created_at, revoked_at, last_used_at, lookup_count
            FROM api_keys
            ORDER BY is_active DESC, id DESC
            """
        )
        return [dict(r) for r in cur.fetchall()]

    def revoke_api_key(self, key_id: int) -> bool:
        """Deactivate an API key."""
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            with self.cache_conn as conn:
                cur = conn.execute(
                    "UPDATE api_keys SET is_active = 0, revoked_at = ? WHERE id = ? AND is_active = 1",
                    (now, key_id),
                )
                return cur.rowcount > 0

    def delete_api_key(self, key_id: int) -> bool:
        """Permanently delete an API key record."""
        with self._write_lock:
            with self.cache_conn as conn:
                cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
                return cur.rowcount > 0

    def get_online_cache(self, lookup_key: str) -> Optional[dict]:
        """Check online_lookup_cache for a cached query/lemma."""
        cur = self.cache_conn.execute(
            "SELECT lookup_key, status, payload_json, created_at, expires_at FROM online_lookup_cache WHERE lookup_key = ?",
            (lookup_key.lower().strip(),),
        )
        row = cur.fetchone()
        if not row:
            return None
        row_dict = dict(row)
        if row_dict.get("expires_at") is not None:
            if int(time.time()) > row_dict["expires_at"]:
                return None
        return row_dict

    def set_online_cache(
        self,
        lookup_key: str,
        status: str,
        payload_json: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
    ) -> None:
        """Store positive or negative result in online_lookup_cache."""
        now = int(time.time())
        expires_at = (now + ttl_seconds) if ttl_seconds is not None else None
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO online_lookup_cache (lookup_key, status, payload_json, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (lookup_key.lower().strip(), status, payload_json, now, expires_at),
                )

    def get_or_create_session_security(self) -> tuple[str, int]:
        """Return persistent (session_secret, session_epoch), creating a random 32-byte secret on first use."""
        row = self.cache_conn.execute(
            "SELECT session_secret, session_epoch FROM app_security WHERE id = 1"
        ).fetchone()
        if row:
            return str(row["session_secret"]), int(row["session_epoch"])

        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO app_security (id, session_secret, session_epoch, updated_at)
                    VALUES (1, ?, 1, ?)
                    """,
                    (secrets.token_hex(32), now),
                )
                row = conn.execute(
                    "SELECT session_secret, session_epoch FROM app_security WHERE id = 1"
                ).fetchone()
                return str(row["session_secret"]), int(row["session_epoch"])

    def bump_session_epoch(self) -> int:
        """Increment session_epoch to invalidate all previously issued session cookies."""
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO app_security (id, session_secret, session_epoch, updated_at)
                    VALUES (1, ?, 1, ?)
                    """,
                    (secrets.token_hex(32), now),
                )
                conn.execute(
                    "UPDATE app_security SET session_epoch = session_epoch + 1, updated_at = ? WHERE id = 1",
                    (now,),
                )
                row = conn.execute("SELECT session_epoch FROM app_security WHERE id = 1").fetchone()
                return int(row["session_epoch"])

    def set_admin_password(self, new_password: str) -> None:
        """Store new administrator password hashed with PBKDF2-HMAC-SHA256 and invalidate old sessions."""
        salt = secrets.token_bytes(16)
        p_hash = hashlib.pbkdf2_hmac("sha256", new_password.encode("utf-8"), salt, 100_000).hex()
        salt_hex = salt.hex()
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO admin_auth (id, password_hash, salt, updated_at)
                    VALUES (1, ?, ?, ?)
                    """,
                    (p_hash, salt_hex, now),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO app_security (id, session_secret, session_epoch, updated_at)
                    VALUES (1, ?, 1, ?)
                    """,
                    (secrets.token_hex(32), now),
                )
                conn.execute(
                    "UPDATE app_security SET session_epoch = session_epoch + 1, updated_at = ? WHERE id = 1",
                    (now,),
                )

    def verify_admin_password(self, candidate: str, fallback_password: str = "ordpresse") -> bool:
        """Verify password against database PBKDF2 hash, falling back to environment password."""
        cur = self.cache_conn.execute("SELECT password_hash, salt FROM admin_auth WHERE id = 1")
        row = cur.fetchone()
        if row:
            stored_hash = row["password_hash"]
            salt = bytes.fromhex(row["salt"])
            computed_hash = hashlib.pbkdf2_hmac(
                "sha256", candidate.encode("utf-8"), salt, 100_000
            ).hex()
            return hmac.compare_digest(stored_hash, computed_hash)

        # Fallback to env / default password
        return hmac.compare_digest(candidate.encode("utf-8"), fallback_password.encode("utf-8"))

    def save_downloaded_book(
        self,
        md5: str,
        title: str,
        author: str,
        filename: str,
        size_bytes: int,
        format: str = "epub",
        cover_url: Optional[str] = None,
        source: str = "libgen",
        download_source: Optional[str] = None,
    ) -> dict:
        """Register or update a downloaded book in the library archive."""
        cleaned_md5 = md5.strip().lower()
        actual_source = download_source or source or "libgen"
        now = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO downloaded_books (
                        md5, title, author, filename, size_bytes, format, cover_url, download_source, downloaded_at, last_accessed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(md5) DO UPDATE SET
                        title = excluded.title,
                        author = excluded.author,
                        filename = excluded.filename,
                        size_bytes = excluded.size_bytes,
                        format = excluded.format,
                        cover_url = COALESCE(excluded.cover_url, downloaded_books.cover_url),
                        last_accessed_at = excluded.last_accessed_at
                    """,
                    (
                        cleaned_md5,
                        title.strip() or "Unknown Title",
                        author.strip() or "Unknown Author",
                        filename.strip(),
                        size_bytes,
                        format.strip().lower() or "epub",
                        cover_url,
                        actual_source,
                        now,
                        now,
                    ),
                )
        return {
            "md5": cleaned_md5,
            "title": title,
            "author": author,
            "filename": filename,
            "size_bytes": size_bytes,
            "format": format,
            "cover_url": cover_url,
            "download_source": actual_source,
            "downloaded_at": now,
        }

    def list_downloaded_books(self, limit: int = 10000) -> list[dict]:
        """List all archived downloaded books sorted by newest first."""
        cur = self.cache_conn.execute(
            """
            SELECT md5, title, author, filename, size_bytes, format, cover_url, download_source, downloaded_at, last_accessed_at
            FROM downloaded_books
            ORDER BY downloaded_at DESC, rowid DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]

    def get_downloaded_book(self, md5: str) -> Optional[dict]:
        """Fetch metadata for a single book by MD5 hash."""
        cur = self.cache_conn.execute(
            """
            SELECT md5, title, author, filename, size_bytes, format, cover_url, download_source, downloaded_at, last_accessed_at
            FROM downloaded_books
            WHERE md5 = ?
            """,
            (md5.strip().lower(),),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def delete_downloaded_book(self, md5: str) -> bool:
        """Remove a book record from downloaded_books database."""
        with self._write_lock:
            with self.cache_conn as conn:
                cur = conn.execute("DELETE FROM downloaded_books WHERE md5 = ?", (md5.strip().lower(),))
                return cur.rowcount > 0

    # ---------------------------------------------------------
    # v1.6.0: Reading Progress (KoSync & CrossPoint), Udklip & Saved Articles
    # ---------------------------------------------------------

    @staticmethod
    def normalize_book_key(title: str = "", author: str = "") -> str:
        """Produce a normalized title+author key for cross-format progress matching."""
        t = re.sub(r"[^a-z0-9æøå]+", " ", (title or "").lower()).strip()
        a = re.sub(r"[^a-z0-9æøå]+", " ", (author or "").lower()).strip()
        if t and a:
            return f"{t}::{a}"
        return t or a

    def upsert_reading_progress(
        self,
        partial_md5: str = "",
        title: str = "",
        author: str = "",
        percentage: float = 0.0,
        xpointer: str = "",
        chapter_index: Optional[int] = None,
        paragraph_index: Optional[int] = None,
        device_name: str = "Ukendt enhed",
    ) -> dict:
        """Store or update latest reading progress for a book across devices."""
        clean_md5 = (partial_md5 or "").strip().lower()
        clean_title = (title or "").strip()
        clean_author = (author or "").strip()
        norm_key = self.normalize_book_key(clean_title, clean_author)
        book_key = clean_md5 or norm_key
        if not book_key:
            raise ValueError("Mangler enten partial_md5 eller titel til læsesynkronisering.")

        now = int(time.time())
        pct = max(0.0, min(100.0, float(percentage or 0.0)))

        with self._write_lock:
            with self.cache_conn as conn:
                # If an existing row matches normalized_key under another key, update it too so cross-format stays unified
                conn.execute(
                    """
                    INSERT INTO reading_progress (
                        book_key, title, author, normalized_key, partial_md5,
                        percentage, xpointer, chapter_index, paragraph_index, device_name, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_key) DO UPDATE SET
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE reading_progress.title END,
                        author = CASE WHEN excluded.author != '' THEN excluded.author ELSE reading_progress.author END,
                        normalized_key = CASE WHEN excluded.normalized_key != '' THEN excluded.normalized_key ELSE reading_progress.normalized_key END,
                        partial_md5 = CASE WHEN excluded.partial_md5 != '' THEN excluded.partial_md5 ELSE reading_progress.partial_md5 END,
                        percentage = excluded.percentage,
                        xpointer = excluded.xpointer,
                        chapter_index = COALESCE(excluded.chapter_index, reading_progress.chapter_index),
                        paragraph_index = COALESCE(excluded.paragraph_index, reading_progress.paragraph_index),
                        device_name = excluded.device_name,
                        updated_at = excluded.updated_at
                    """,
                    (
                        book_key,
                        clean_title,
                        clean_author,
                        norm_key,
                        clean_md5,
                        pct,
                        xpointer or "",
                        chapter_index,
                        paragraph_index,
                        device_name or "Ukendt enhed",
                        now,
                    ),
                )
        return {
            "book_key": book_key,
            "title": clean_title,
            "author": clean_author,
            "partial_md5": clean_md5,
            "percentage": pct,
            "xpointer": xpointer or "",
            "chapter_index": chapter_index,
            "paragraph_index": paragraph_index,
            "device_name": device_name or "Ukendt enhed",
            "updated_at": now,
        }

    def find_reading_progress(
        self,
        partial_md5: str = "",
        title: str = "",
        author: str = "",
    ) -> Optional[dict]:
        """Find the most recent reading progress by partial_md5 or normalized title/author."""
        clean_md5 = (partial_md5 or "").strip().lower()
        norm_full = self.normalize_book_key(title, author)
        norm_title = self.normalize_book_key(title, "")

        candidates: list[dict] = []
        if clean_md5:
            rows = self.cache_conn.execute(
                "SELECT * FROM reading_progress WHERE book_key = ? OR partial_md5 = ? ORDER BY updated_at DESC",
                (clean_md5, clean_md5),
            ).fetchall()
            candidates.extend(dict(r) for r in rows)

        if norm_full:
            rows = self.cache_conn.execute(
                "SELECT * FROM reading_progress WHERE normalized_key = ? OR book_key = ? ORDER BY updated_at DESC",
                (norm_full, norm_full),
            ).fetchall()
            candidates.extend(dict(r) for r in rows)
        elif norm_title:
            rows = self.cache_conn.execute(
                "SELECT * FROM reading_progress WHERE normalized_key = ? OR normalized_key LIKE ? ORDER BY updated_at DESC",
                (norm_title, f"{norm_title}::%"),
            ).fetchall()
            candidates.extend(dict(r) for r in rows)

        if not candidates:
            return None
        candidates.sort(key=lambda r: (r.get("updated_at", 0), r.get("percentage", 0.0)), reverse=True)
        return candidates[0]

    def list_reading_progress(self, limit: int = 100) -> list[dict]:
        """List recent reading progress entries across all synced books."""
        rows = self.cache_conn.execute(
            "SELECT * FROM reading_progress ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def sync_reader_udklip(
        self,
        device_name: str,
        book_title: Optional[str] = None,
        book_author: Optional[str] = None,
        annotations: Optional[list[dict]] = None,
        vocab_words: Optional[list[dict]] = None,
    ) -> dict:
        """Upsert synced highlights/annotations and vocabulary builder words from KOReader."""
        now_iso = datetime.now(timezone.utc).isoformat()
        highlights_saved = 0
        vocab_saved = 0
        b_title = (book_title or "").strip()
        b_author = (book_author or "").strip()

        with self._write_lock:
            with self.cache_conn as conn:
                for ann in annotations or []:
                    if not isinstance(ann, dict):
                        continue
                    quote = (ann.get("text") or ann.get("quote_text") or "").strip()
                    note = (ann.get("note") or "").strip()
                    if not quote and not note:
                        continue
                    chapter = str(ann.get("chapter") or "").strip()
                    page = str(ann.get("pageno") or ann.get("page") or "").strip()
                    created = str(ann.get("datetime") or ann.get("created_at") or now_iso)
                    dedup = hashlib.sha256(
                        f"{b_title}|{chapter}|{quote}|{note}".encode("utf-8")
                    ).hexdigest()
                    cur = conn.execute(
                        """
                        INSERT INTO reader_highlights (
                            book_title, book_author, chapter, page, quote_text, note, device_name, created_at, dedup_hash
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(dedup_hash) DO UPDATE SET
                            note = CASE WHEN excluded.note != '' THEN excluded.note ELSE reader_highlights.note END,
                            device_name = excluded.device_name
                        """,
                        (b_title, b_author, chapter, page, quote, note, device_name, created, dedup),
                    )
                    if cur.rowcount > 0:
                        highlights_saved += 1

                for vw in vocab_words or []:
                    if not isinstance(vw, dict):
                        continue
                    word = (vw.get("word") or "").strip()
                    if not word:
                        continue
                    context = (vw.get("context") or "").strip()
                    v_book = (vw.get("book_title") or b_title).strip()
                    created_at = int(vw.get("created_at") or 0)
                    dedup = hashlib.sha256(
                        f"{word.lower()}|{v_book}|{context}".encode("utf-8")
                    ).hexdigest()
                    cur = conn.execute(
                        """
                        INSERT INTO reader_vocab (
                            word, context, book_title, device_name, created_at, dedup_hash
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(dedup_hash) DO NOTHING
                        """,
                        (word, context, v_book, device_name, created_at, dedup),
                    )
                    if cur.rowcount > 0:
                        vocab_saved += 1

        return {"highlights_saved": highlights_saved, "vocab_saved": vocab_saved}

    def list_reader_highlights(self, limit: int = 200) -> list[dict]:
        """List synced reader highlights/annotations sorted newest first."""
        rows = self.cache_conn.execute(
            "SELECT id, book_title, book_author, chapter, page, quote_text, note, device_name, created_at "
            "FROM reader_highlights ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_reader_vocab(self, limit: int = 300) -> list[dict]:
        """List synced vocabulary builder words sorted newest first."""
        rows = self.cache_conn.execute(
            "SELECT id, word, context, book_title, device_name, created_at "
            "FROM reader_vocab ORDER BY created_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def save_article(
        self,
        md5: str,
        title: str,
        author: str,
        source_url: str,
        filename: str,
        size_bytes: int,
        language: str = "da",
    ) -> dict:
        """Register a Web-to-EPUB saved article."""
        cleaned_md5 = md5.strip().lower()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO saved_articles (
                        md5, title, author, source_url, filename, size_bytes, language, is_read, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(md5) DO UPDATE SET
                        title = excluded.title,
                        author = excluded.author,
                        source_url = excluded.source_url,
                        filename = excluded.filename,
                        size_bytes = excluded.size_bytes,
                        language = excluded.language
                    """,
                    (
                        cleaned_md5,
                        title.strip() or "Web-artikel",
                        author.strip() or "Web-artikel",
                        source_url.strip(),
                        filename.strip(),
                        int(size_bytes),
                        language.strip().lower() or "da",
                        now_iso,
                    ),
                )
        return {
            "md5": cleaned_md5,
            "title": title.strip() or "Web-artikel",
            "author": author.strip() or "Web-artikel",
            "source_url": source_url.strip(),
            "filename": filename.strip(),
            "size_bytes": int(size_bytes),
            "language": language.strip().lower() or "da",
            "is_read": 0,
            "created_at": now_iso,
        }

    def list_articles(self, unread_only: bool = False, limit: int = 1000) -> list[dict]:
        """List saved Web-to-EPUB articles sorted newest first."""
        where = "WHERE is_read = 0 " if unread_only else ""
        rows = self.cache_conn.execute(
            f"SELECT md5, title, author, source_url, filename, size_bytes, language, is_read, created_at "
            f"FROM saved_articles {where}ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_article(self, md5: str) -> Optional[dict]:
        """Fetch a single saved article by MD5."""
        row = self.cache_conn.execute(
            "SELECT md5, title, author, source_url, filename, size_bytes, language, is_read, created_at "
            "FROM saved_articles WHERE md5 = ?",
            (md5.strip().lower(),),
        ).fetchone()
        return dict(row) if row else None

    def mark_article_read(self, md5: str, is_read: bool = True) -> bool:
        """Mark a saved article as read or unread."""
        with self._write_lock:
            with self.cache_conn as conn:
                cur = conn.execute(
                    "UPDATE saved_articles SET is_read = ? WHERE md5 = ?",
                    (1 if is_read else 0, md5.strip().lower()),
                )
                return cur.rowcount > 0

    def delete_article(self, md5: str) -> bool:
        """Delete a saved article record from SQLite."""
        with self._write_lock:
            with self.cache_conn as conn:
                cur = conn.execute("DELETE FROM saved_articles WHERE md5 = ?", (md5.strip().lower(),))
                return cur.rowcount > 0

    # ---------------------------------------------------------
    # Goodreads Sync: Config, Want-to-Read, Mappings & Queue
    # ---------------------------------------------------------

    def get_goodreads_config(self) -> dict:
        """Return Goodreads sync configuration (initializing default row if absent)."""
        row = self.cache_conn.execute("SELECT * FROM goodreads_config WHERE id = 1").fetchone()
        if not row:
            return {
                "enabled": False,
                "cookie_header": "",
                "user_id": "",
                "user_name": "",
                "session_valid": False,
                "last_verified_at": "",
                "last_error": "",
                "notify_webhook_url": "",
                "min_progress_delta": 5.0,
                "start_threshold_pct": 10.0,
                "finish_threshold_pct": 98.0,
                "crosspoint_enabled": False,
                "crosspoint_url": "https://sync.crosspointreader.com",
                "crosspoint_username": "",
                "crosspoint_auth_key": "",
                "crosspoint_poll_seconds": 300,
                "crosspoint_last_poll_at": "",
                "crosspoint_last_error": "",
                "updated_at": "",
            }
        data = dict(row)
        data["enabled"] = bool(data.get("enabled", 0))
        data["session_valid"] = bool(data.get("session_valid", 0))
        data["crosspoint_enabled"] = bool(data.get("crosspoint_enabled", 0))
        return data

    def save_goodreads_config(
        self,
        *,
        enabled: Optional[bool] = None,
        cookie_header: Optional[str] = None,
        user_id: Optional[str] = None,
        user_name: Optional[str] = None,
        session_valid: Optional[bool] = None,
        last_verified_at: Optional[str] = None,
        last_error: Optional[str] = None,
        notify_webhook_url: Optional[str] = None,
        min_progress_delta: Optional[float] = None,
        start_threshold_pct: Optional[float] = None,
        finish_threshold_pct: Optional[float] = None,
        crosspoint_enabled: Optional[bool] = None,
        crosspoint_url: Optional[str] = None,
        crosspoint_username: Optional[str] = None,
        crosspoint_auth_key: Optional[str] = None,
        crosspoint_poll_seconds: Optional[int] = None,
        crosspoint_last_poll_at: Optional[str] = None,
        crosspoint_last_error: Optional[str] = None,
    ) -> dict:
        """Update Goodreads & CrossPoint configuration fields while preserving unspecified settings."""
        with self._write_lock:
            cur_cfg = self.get_goodreads_config()
            now_iso = datetime.now(timezone.utc).isoformat()
            merged = {
                "enabled": int(enabled if enabled is not None else cur_cfg["enabled"]),
                "cookie_header": cookie_header.strip() if cookie_header is not None else cur_cfg["cookie_header"],
                "user_id": user_id.strip() if user_id is not None else cur_cfg["user_id"],
                "user_name": user_name.strip() if user_name is not None else cur_cfg["user_name"],
                "session_valid": int(session_valid if session_valid is not None else cur_cfg["session_valid"]),
                "last_verified_at": last_verified_at if last_verified_at is not None else cur_cfg["last_verified_at"],
                "last_error": last_error if last_error is not None else cur_cfg["last_error"],
                "notify_webhook_url": notify_webhook_url.strip() if notify_webhook_url is not None else cur_cfg["notify_webhook_url"],
                "min_progress_delta": float(min_progress_delta if min_progress_delta is not None else cur_cfg["min_progress_delta"]),
                "start_threshold_pct": float(start_threshold_pct if start_threshold_pct is not None else cur_cfg["start_threshold_pct"]),
                "finish_threshold_pct": float(finish_threshold_pct if finish_threshold_pct is not None else cur_cfg["finish_threshold_pct"]),
                "crosspoint_enabled": int(crosspoint_enabled if crosspoint_enabled is not None else cur_cfg["crosspoint_enabled"]),
                "crosspoint_url": (crosspoint_url.strip().rstrip("/") if crosspoint_url is not None else cur_cfg["crosspoint_url"]) or "https://sync.crosspointreader.com",
                "crosspoint_username": crosspoint_username.strip() if crosspoint_username is not None else cur_cfg["crosspoint_username"],
                "crosspoint_auth_key": crosspoint_auth_key.strip().lower() if crosspoint_auth_key is not None else cur_cfg["crosspoint_auth_key"],
                "crosspoint_poll_seconds": max(30, int(crosspoint_poll_seconds if crosspoint_poll_seconds is not None else cur_cfg["crosspoint_poll_seconds"])),
                "crosspoint_last_poll_at": crosspoint_last_poll_at if crosspoint_last_poll_at is not None else cur_cfg["crosspoint_last_poll_at"],
                "crosspoint_last_error": crosspoint_last_error if crosspoint_last_error is not None else cur_cfg["crosspoint_last_error"],
                "updated_at": now_iso,
            }
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO goodreads_config (
                        id, enabled, cookie_header, user_id, user_name, session_valid,
                        last_verified_at, last_error, notify_webhook_url,
                        min_progress_delta, start_threshold_pct, finish_threshold_pct,
                        crosspoint_enabled, crosspoint_url, crosspoint_username,
                        crosspoint_auth_key, crosspoint_poll_seconds,
                        crosspoint_last_poll_at, crosspoint_last_error, updated_at
                    ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        enabled = excluded.enabled,
                        cookie_header = excluded.cookie_header,
                        user_id = excluded.user_id,
                        user_name = excluded.user_name,
                        session_valid = excluded.session_valid,
                        last_verified_at = excluded.last_verified_at,
                        last_error = excluded.last_error,
                        notify_webhook_url = excluded.notify_webhook_url,
                        min_progress_delta = excluded.min_progress_delta,
                        start_threshold_pct = excluded.start_threshold_pct,
                        finish_threshold_pct = excluded.finish_threshold_pct,
                        crosspoint_enabled = excluded.crosspoint_enabled,
                        crosspoint_url = excluded.crosspoint_url,
                        crosspoint_username = excluded.crosspoint_username,
                        crosspoint_auth_key = excluded.crosspoint_auth_key,
                        crosspoint_poll_seconds = excluded.crosspoint_poll_seconds,
                        crosspoint_last_poll_at = excluded.crosspoint_last_poll_at,
                        crosspoint_last_error = excluded.crosspoint_last_error,
                        updated_at = excluded.updated_at
                    """,
                    (
                        merged["enabled"],
                        merged["cookie_header"],
                        merged["user_id"],
                        merged["user_name"],
                        merged["session_valid"],
                        merged["last_verified_at"],
                        merged["last_error"],
                        merged["notify_webhook_url"],
                        merged["min_progress_delta"],
                        merged["start_threshold_pct"],
                        merged["finish_threshold_pct"],
                        merged["crosspoint_enabled"],
                        merged["crosspoint_url"],
                        merged["crosspoint_username"],
                        merged["crosspoint_auth_key"],
                        merged["crosspoint_poll_seconds"],
                        merged["crosspoint_last_poll_at"],
                        merged["crosspoint_last_error"],
                        merged["updated_at"],
                    ),
                )
        return self.get_goodreads_config()

    def get_crosspoint_snapshot(self, document: str) -> Optional[dict]:
        """Return stored CrossPoint Sync snapshot for a document hash."""
        row = self.cache_conn.execute(
            "SELECT * FROM crosspoint_snapshots WHERE document = ?",
            (document.strip().lower(),),
        ).fetchone()
        return dict(row) if row else None

    def upsert_crosspoint_snapshot(self, item: dict) -> dict:
        """Insert or update a CrossPoint Sync book snapshot."""
        doc = str(item.get("document") or "").strip().lower()
        if not doc:
            raise ValueError("Mangler CrossPoint document hash.")
        now = int(time.time())
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO crosspoint_snapshots (
                        document, title, authors, filename, percentage, status,
                        device, remote_timestamp, synced_to_goodreads, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(document) DO UPDATE SET
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE crosspoint_snapshots.title END,
                        authors = CASE WHEN excluded.authors != '' THEN excluded.authors ELSE crosspoint_snapshots.authors END,
                        filename = CASE WHEN excluded.filename != '' THEN excluded.filename ELSE crosspoint_snapshots.filename END,
                        percentage = excluded.percentage,
                        status = excluded.status,
                        device = excluded.device,
                        remote_timestamp = excluded.remote_timestamp,
                        synced_to_goodreads = MAX(crosspoint_snapshots.synced_to_goodreads, excluded.synced_to_goodreads),
                        updated_at = excluded.updated_at
                    """,
                    (
                        doc,
                        str(item.get("title") or "").strip(),
                        str(item.get("authors") or "").strip(),
                        str(item.get("filename") or "").strip(),
                        float(item.get("percentage") or 0.0),
                        str(item.get("status") or "").strip(),
                        str(item.get("device") or "").strip(),
                        int(item.get("remote_timestamp") or 0),
                        int(item.get("synced_to_goodreads") or 0),
                        now,
                    ),
                )
        return self.get_crosspoint_snapshot(doc) or {}

    def list_crosspoint_snapshots(self, limit: int = 100) -> list[dict]:
        """List known CrossPoint Sync books ordered by newest remote activity."""
        rows = self.cache_conn.execute(
            "SELECT * FROM crosspoint_snapshots ORDER BY remote_timestamp DESC, updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _sanitize_rating(val: Any) -> Optional[float]:
        if isinstance(val, bool) or val is None:
            return None
        try:
            fval = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fval) or fval <= 0.0 or fval > 5.0:
            return None
        return round(fval, 2)

    def replace_goodreads_want_to_read(self, items: list[dict]) -> int:
        """Replace cached Want-to-Read shelf entries with freshly fetched items."""
        now = int(time.time())
        inserted = 0
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute("DELETE FROM goodreads_want_to_read")
                for it in items:
                    bid = str(it.get("goodreads_book_id") or "").strip()
                    if not bid:
                        continue
                    title = str(it.get("title") or "").strip()
                    author = str(it.get("author") or "").strip()
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO goodreads_want_to_read (
                            goodreads_book_id, work_id, title, author, norm_key,
                            isbn13, isbn10, num_pages, pub_year, edition_format,
                            cover_url, ratings_count, avg_rating, review_id, fetched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            bid,
                            str(it.get("work_id") or ""),
                            title,
                            author,
                            self.normalize_book_key(title, author),
                            str(it.get("isbn13") or "").strip(),
                            str(it.get("isbn10") or "").strip(),
                            int(it.get("num_pages") or 0),
                            str(it.get("pub_year") or "").strip(),
                            str(it.get("edition_format") or "").strip(),
                            str(it.get("cover_url") or "").strip(),
                            int(it.get("ratings_count") or 0),
                            self._sanitize_rating(it.get("avg_rating")),
                            str(it.get("review_id") or "").strip(),
                            now,
                        ),
                    )
                    inserted += 1
        return inserted

    def list_goodreads_want_to_read(self, limit: int = 500) -> list[dict]:
        """Return cached Want-to-Read shelf books."""
        rows = self.cache_conn.execute(
            "SELECT * FROM goodreads_want_to_read ORDER BY fetched_at DESC, title ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_goodreads_mapping(
        self,
        *,
        book_key: str = "",
        partial_md5: str = "",
        title: str = "",
        author: str = "",
    ) -> Optional[dict]:
        """Look up a bound or pending Goodreads mapping by book_key, partial_md5, or normalized title+author."""
        clean_key = (book_key or "").strip()
        clean_md5 = (partial_md5 or "").strip().lower()
        norm_full = self.normalize_book_key(title, author)

        queries: list[tuple[str, tuple]] = []
        if clean_key:
            queries.append(("SELECT * FROM goodreads_book_mappings WHERE book_key = ? LIMIT 1", (clean_key,)))
        if clean_md5:
            queries.append(("SELECT * FROM goodreads_book_mappings WHERE book_key = ? OR partial_md5 = ? LIMIT 1", (clean_md5, clean_md5)))
        if norm_full:
            queries.append(("SELECT * FROM goodreads_book_mappings WHERE normalized_key = ? OR book_key = ? LIMIT 1", (norm_full, norm_full)))

        for sql, params in queries:
            row = self.cache_conn.execute(sql, params).fetchone()
            if row:
                rec = dict(row)
                try:
                    rec["candidates"] = json.loads(rec.get("candidates_json") or "[]")
                except Exception:
                    rec["candidates"] = []
                return rec
        return None

    def upsert_goodreads_mapping(self, data: dict) -> dict:
        """Create or update a Goodreads book mapping record."""
        clean_md5 = (data.get("partial_md5") or "").strip().lower()
        title = (data.get("title") or "").strip()
        author = (data.get("author") or "").strip()
        norm_key = (data.get("normalized_key") or self.normalize_book_key(title, author)).strip()
        book_key = (data.get("book_key") or clean_md5 or norm_key).strip()
        if not book_key:
            raise ValueError("Mangler book_key, partial_md5 eller titel til Goodreads-mapping.")

        now = int(time.time())
        candidates_json = json.dumps(data.get("candidates") or [], ensure_ascii=False)
        with self._write_lock:
            existing = self.get_goodreads_mapping(book_key=book_key, partial_md5=clean_md5, title=title, author=author)
            if existing:
                book_key = existing["book_key"]

            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO goodreads_book_mappings (
                        book_key, partial_md5, normalized_key, isbn13, title, author,
                        goodreads_book_id, goodreads_work_id, goodreads_review_id,
                        matched_title, matched_author, matched_edition, matched_pages,
                        matched_year, matched_cover_url, match_source, confidence,
                        status, candidates_json, last_synced_pct, last_synced_shelf,
                        started_at, finished_at, rating, is_reread, last_sync_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_key) DO UPDATE SET
                        partial_md5 = CASE WHEN excluded.partial_md5 != '' THEN excluded.partial_md5 ELSE goodreads_book_mappings.partial_md5 END,
                        normalized_key = CASE WHEN excluded.normalized_key != '' THEN excluded.normalized_key ELSE goodreads_book_mappings.normalized_key END,
                        isbn13 = CASE WHEN excluded.isbn13 != '' THEN excluded.isbn13 ELSE goodreads_book_mappings.isbn13 END,
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE goodreads_book_mappings.title END,
                        author = CASE WHEN excluded.author != '' THEN excluded.author ELSE goodreads_book_mappings.author END,
                        goodreads_book_id = excluded.goodreads_book_id,
                        goodreads_work_id = excluded.goodreads_work_id,
                        goodreads_review_id = excluded.goodreads_review_id,
                        matched_title = excluded.matched_title,
                        matched_author = excluded.matched_author,
                        matched_edition = excluded.matched_edition,
                        matched_pages = excluded.matched_pages,
                        matched_year = excluded.matched_year,
                        matched_cover_url = excluded.matched_cover_url,
                        match_source = excluded.match_source,
                        confidence = excluded.confidence,
                        status = excluded.status,
                        candidates_json = excluded.candidates_json,
                        last_synced_pct = excluded.last_synced_pct,
                        last_synced_shelf = excluded.last_synced_shelf,
                        started_at = excluded.started_at,
                        finished_at = excluded.finished_at,
                        rating = excluded.rating,
                        is_reread = excluded.is_reread,
                        last_sync_at = excluded.last_sync_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        book_key,
                        clean_md5,
                        norm_key,
                        (data.get("isbn13") or (existing or {}).get("isbn13") or "").strip(),
                        title or (existing or {}).get("title") or "",
                        author or (existing or {}).get("author") or "",
                        str(data.get("goodreads_book_id") if "goodreads_book_id" in data else (existing or {}).get("goodreads_book_id") or ""),
                        str(data.get("goodreads_work_id") if "goodreads_work_id" in data else (existing or {}).get("goodreads_work_id") or ""),
                        str(data.get("goodreads_review_id") if "goodreads_review_id" in data else (existing or {}).get("goodreads_review_id") or ""),
                        str(data.get("matched_title") if "matched_title" in data else (existing or {}).get("matched_title") or ""),
                        str(data.get("matched_author") if "matched_author" in data else (existing or {}).get("matched_author") or ""),
                        str(data.get("matched_edition") if "matched_edition" in data else (existing or {}).get("matched_edition") or ""),
                        int(data.get("matched_pages") if "matched_pages" in data else (existing or {}).get("matched_pages") or 0),
                        str(data.get("matched_year") if "matched_year" in data else (existing or {}).get("matched_year") or ""),
                        str(data.get("matched_cover_url") if "matched_cover_url" in data else (existing or {}).get("matched_cover_url") or ""),
                        str(data.get("match_source") if "match_source" in data else (existing or {}).get("match_source") or ""),
                        float(data.get("confidence") if "confidence" in data else (existing or {}).get("confidence") or 0.0),
                        str(data.get("status") if "status" in data else (existing or {}).get("status") or "pending"),
                        candidates_json if "candidates" in data else ((existing or {}).get("candidates_json") or "[]"),
                        float(data.get("last_synced_pct") if "last_synced_pct" in data else (existing or {}).get("last_synced_pct") or 0.0),
                        str(data.get("last_synced_shelf") if "last_synced_shelf" in data else (existing or {}).get("last_synced_shelf") or ""),
                        str(data.get("started_at") if "started_at" in data else (existing or {}).get("started_at") or ""),
                        str(data.get("finished_at") if "finished_at" in data else (existing or {}).get("finished_at") or ""),
                        int(data.get("rating") if "rating" in data else (existing or {}).get("rating") or 0),
                        int(data.get("is_reread") if "is_reread" in data else (existing or {}).get("is_reread") or 0),
                        int(data.get("last_sync_at") if "last_sync_at" in data else (existing or {}).get("last_sync_at") or 0),
                        now,
                    ),
                )
        return self.get_goodreads_mapping(book_key=book_key) or {}

    def list_goodreads_mappings(self, status: Optional[str] = None, limit: int = 100) -> list[dict]:
        """List Goodreads book mappings, optionally filtered by status."""
        if status:
            rows = self.cache_conn.execute(
                "SELECT * FROM goodreads_book_mappings WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self.cache_conn.execute(
                "SELECT * FROM goodreads_book_mappings ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result = []
        for r in rows:
            rec = dict(r)
            try:
                rec["candidates"] = json.loads(rec.get("candidates_json") or "[]")
            except Exception:
                rec["candidates"] = []
            result.append(rec)
        return result

    def delete_goodreads_mapping(self, book_key: str) -> bool:
        """Delete a Goodreads book mapping by book_key."""
        with self._write_lock:
            with self.cache_conn as conn:
                cur = conn.execute("DELETE FROM goodreads_book_mappings WHERE book_key = ?", (book_key.strip(),))
                return cur.rowcount > 0

    def enqueue_goodreads_sync(
        self,
        book_key: str,
        event_type: str,
        payload: dict,
        status: str = "pending",
        last_error: str = "",
    ) -> int:
        """Enqueue a pending Goodreads sync event (for retry on auth expiry or manual match)."""
        now = int(time.time())
        with self._write_lock:
            with self.cache_conn as conn:
                # A newer finish supersedes any unsent sync_progress rows for the same book
                if event_type == "finish":
                    conn.execute(
                        "DELETE FROM goodreads_sync_queue WHERE book_key = ? AND event_type = 'sync_progress' AND status IN ('pending', 'needs_auth', 'needs_match')",
                        (book_key,),
                    )
                # Coalesce identical queued events for same book_key when not sent yet
                existing = conn.execute(
                    "SELECT id FROM goodreads_sync_queue WHERE book_key = ? AND event_type = ? AND status IN ('pending', 'needs_auth', 'needs_match') ORDER BY id DESC LIMIT 1",
                    (book_key, event_type),
                ).fetchone()
                payload_str = json.dumps(payload, ensure_ascii=False)
                if existing:
                    conn.execute(
                        "UPDATE goodreads_sync_queue SET payload_json = ?, status = ?, last_error = ?, created_at = ? WHERE id = ?",
                        (payload_str, status, last_error, now, existing["id"]),
                    )
                    return int(existing["id"])
                cur = conn.execute(
                    """
                    INSERT INTO goodreads_sync_queue (book_key, event_type, payload_json, status, attempts, last_error, created_at)
                    VALUES (?, ?, ?, ?, 0, ?, ?)
                    """,
                    (book_key, event_type, payload_str, status, last_error, now),
                )
                return int(cur.lastrowid)

    def list_goodreads_queue(self, statuses: Optional[list[str]] = None, limit: int = 100) -> list[dict]:
        """List Goodreads sync queue items."""
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = self.cache_conn.execute(
                f"SELECT * FROM goodreads_sync_queue WHERE status IN ({placeholders}) ORDER BY created_at ASC, id ASC LIMIT ?",
                (*statuses, limit),
            ).fetchall()
        else:
            rows = self.cache_conn.execute(
                "SELECT * FROM goodreads_sync_queue ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            rec = dict(r)
            try:
                rec["payload"] = json.loads(rec.get("payload_json") or "{}")
            except Exception:
                rec["payload"] = {}
            out.append(rec)
        return out

    def update_goodreads_queue_item(self, item_id: int, status: str, last_error: str = "", increment_attempts: bool = False) -> None:
        """Update queue item status and attempt metadata."""
        now = int(time.time()) if status == "sent" else 0
        with self._write_lock:
            with self.cache_conn as conn:
                if increment_attempts:
                    conn.execute(
                        "UPDATE goodreads_sync_queue SET status = ?, last_error = ?, attempts = attempts + 1, processed_at = ? WHERE id = ?",
                        (status, last_error, now, item_id),
                    )
                else:
                    conn.execute(
                        "UPDATE goodreads_sync_queue SET status = ?, last_error = ?, processed_at = ? WHERE id = ?",
                        (status, last_error, now, item_id),
                    )

    def clear_goodreads_queue_for_book(self, book_key: str) -> int:
        """Delete any pending/auth/match queue items for book_key (e.g., when ignored)."""
        clean_key = (book_key or "").strip()
        if not clean_key:
            return 0
        with self._write_lock:
            with self.cache_conn as conn:
                cur = conn.execute(
                    "DELETE FROM goodreads_sync_queue WHERE book_key = ? AND status IN ('pending', 'needs_auth', 'needs_match')",
                    (clean_key,),
                )
                return int(cur.rowcount or 0)

    # -----------------------------------------------------------------
    # Book Metadata Enrichment Cache
    # -----------------------------------------------------------------

    def get_cached_book_metadata(
        self,
        md5: str = "",
        isbn13: str = "",
        norm_key: str = "",
    ) -> Optional[dict[str, Any]]:
        """Look up an unexpired cached book metadata entry by priority md5 -> isbn13 -> norm_key."""
        now = int(time.time())
        clean_md5 = (md5 or "").strip().lower()
        clean_isbn = (isbn13 or "").strip()
        clean_norm = (norm_key or "").strip().lower()

        queries: list[tuple[str, tuple[Any, ...]]] = []
        if clean_md5:
            queries.append(
                (
                    "SELECT payload_json, sources_json, created_at FROM book_metadata_cache WHERE md5 = ? AND expires_at > ? LIMIT 1",
                    (clean_md5, now),
                )
            )
        if clean_isbn:
            queries.append(
                (
                    "SELECT payload_json, sources_json, created_at FROM book_metadata_cache WHERE isbn13 = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                    (clean_isbn, now),
                )
            )
        if clean_norm:
            queries.append(
                (
                    "SELECT payload_json, sources_json, created_at FROM book_metadata_cache WHERE norm_key = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                    (clean_norm, now),
                )
            )

        for sql, params in queries:
            row = self.cache_conn.execute(sql, params).fetchone()
            if row:
                try:
                    metadata = json.loads(row["payload_json"] or "{}")
                except Exception:
                    metadata = {}
                try:
                    sources = json.loads(row["sources_json"] or "[]")
                except Exception:
                    sources = []
                if isinstance(metadata, dict):
                    return {
                        "metadata": metadata,
                        "sources": sources if isinstance(sources, list) else [],
                        "created_at": int(row["created_at"] or 0),
                    }
        return None

    def get_cached_book_metadata_batch(
        self,
        md5s: list[str],
        isbn13s: list[str],
        norm_keys: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Batch lookup unexpired book metadata entries, keyed by 'md5:<v>', 'isbn:<v>', 'norm:<v>'."""
        now = int(time.time())
        clean_md5s = sorted({m.strip().lower() for m in md5s if m and m.strip()})
        clean_isbns = sorted({i.strip() for i in isbn13s if i and i.strip()})
        clean_norms = sorted({n.strip().lower() for n in norm_keys if n and n.strip()})

        clauses: list[str] = []
        params: list[Any] = []
        if clean_md5s:
            ph = ",".join("?" for _ in clean_md5s)
            clauses.append(f"md5 IN ({ph})")
            params.extend(clean_md5s)
        if clean_isbns:
            ph = ",".join("?" for _ in clean_isbns)
            clauses.append(f"isbn13 IN ({ph})")
            params.extend(clean_isbns)
        if clean_norms:
            ph = ",".join("?" for _ in clean_norms)
            clauses.append(f"norm_key IN ({ph})")
            params.extend(clean_norms)

        if not clauses:
            return {}

        sql = (
            "SELECT md5, isbn13, norm_key, payload_json, sources_json, created_at "
            "FROM book_metadata_cache "
            f"WHERE expires_at > ? AND ({' OR '.join(clauses)}) "
            "ORDER BY created_at ASC"
        )
        rows = self.cache_conn.execute(sql, (now, *params)).fetchall()

        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                metadata = json.loads(row["payload_json"] or "{}")
            except Exception:
                metadata = {}
            try:
                sources = json.loads(row["sources_json"] or "[]")
            except Exception:
                sources = []
            if not isinstance(metadata, dict):
                continue
            entry = {
                "metadata": metadata,
                "sources": sources if isinstance(sources, list) else [],
                "created_at": int(row["created_at"] or 0),
            }
            if row["md5"]:
                out[f"md5:{row['md5']}"] = entry
            if row["isbn13"]:
                out[f"isbn:{row['isbn13']}"] = entry
            if row["norm_key"]:
                out[f"norm:{row['norm_key']}"] = entry
        return out

    def save_cached_book_metadata(
        self,
        cache_key: str,
        metadata: dict[str, Any],
        md5: str = "",
        isbn13: str = "",
        norm_key: str = "",
        sources: Optional[list[str]] = None,
        ttl_seconds: int = 30 * 86400,
    ) -> None:
        """Upsert a book metadata enrichment cache entry."""
        clean_key = (cache_key or "").strip()
        if not clean_key:
            return
        now = int(time.time())
        expires_at = now + max(60, int(ttl_seconds))
        payload_str = json.dumps(metadata or {}, ensure_ascii=False)
        sources_str = json.dumps(list(sources or []), ensure_ascii=False)
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO book_metadata_cache (
                        cache_key, md5, isbn13, norm_key, payload_json, sources_json, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        md5 = excluded.md5,
                        isbn13 = excluded.isbn13,
                        norm_key = excluded.norm_key,
                        payload_json = excluded.payload_json,
                        sources_json = excluded.sources_json,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at
                    """,
                    (
                        clean_key,
                        (md5 or "").strip().lower(),
                        (isbn13 or "").strip(),
                        (norm_key or "").strip().lower(),
                        payload_str,
                        sources_str,
                        now,
                        expires_at,
                    ),
                )

    def save_direct_download(self, md5: str, source: str, payload: dict[str, Any]) -> None:
        """Persist a synthetic-MD5 direct download mapping (Gutenberg / Internet Archive)."""
        clean_md5 = (md5 or "").strip().lower()
        if not clean_md5:
            return
        payload_str = json.dumps(payload or {}, ensure_ascii=False)
        now = int(time.time())
        with self._write_lock:
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO book_direct_downloads (md5, source, payload_json, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(md5) DO UPDATE SET
                        source = excluded.source,
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at
                    """,
                    (clean_md5, str(source or "").strip().lower(), payload_str, now),
                )

    def get_direct_download(self, md5: str) -> Optional[dict[str, Any]]:
        """Retrieve a persisted direct download mapping by MD5 hash."""
        clean_md5 = (md5 or "").strip().lower()
        if not clean_md5:
            return None
        row = self.cache_conn.execute(
            "SELECT source, payload_json FROM book_direct_downloads WHERE md5 = ? LIMIT 1",
            (clean_md5,),
        ).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if row["source"] and not payload.get("source"):
            payload["source"] = row["source"]
        return payload

    def get_hardcover_progress_sync(
        self,
        *,
        book_key: str = "",
        title: str = "",
        author: str = "",
    ) -> Optional[dict[str, Any]]:
        """Look up cached Hardcover progress sync state by book_key or normalized_key."""
        clean_key = (book_key or "").strip().lower()
        row = None
        if clean_key:
            row = self.cache_conn.execute(
                "SELECT * FROM hardcover_progress_sync WHERE book_key = ? LIMIT 1",
                (clean_key,),
            ).fetchone()
        if row is None and title:
            nk = self.normalize_book_key(title, author)
            if nk:
                row = self.cache_conn.execute(
                    "SELECT * FROM hardcover_progress_sync WHERE normalized_key = ? LIMIT 1",
                    (nk,),
                ).fetchone()
        if row is None:
            return None
        return dict(row)

    def upsert_hardcover_progress_sync(self, data: dict[str, Any]) -> dict[str, Any]:
        """Insert or update cached Hardcover progress sync state for a book."""
        title = str(data.get("title") or "").strip()
        author = str(data.get("author") or "").strip()
        nk = str(data.get("normalized_key") or "").strip() or (self.normalize_book_key(title, author) if title else "")
        book_key = str(data.get("book_key") or "").strip().lower() or nk
        if not book_key:
            raise ValueError("hardcover_progress_sync requires book_key or title")
        with self._write_lock:
            existing_direct = self.cache_conn.execute(
                "SELECT book_key FROM hardcover_progress_sync WHERE book_key = ? LIMIT 1",
                (book_key,),
            ).fetchone()
            if existing_direct is None and nk:
                existing_norm = self.cache_conn.execute(
                    "SELECT book_key FROM hardcover_progress_sync WHERE normalized_key = ? LIMIT 1",
                    (nk,),
                ).fetchone()
                if existing_norm is not None:
                    book_key = str(existing_norm["book_key"])
            with self.cache_conn as conn:
                conn.execute(
                    """
                    INSERT INTO hardcover_progress_sync (
                        book_key, normalized_key, title, author,
                        hardcover_book_id, hardcover_user_book_id, hardcover_edition_id, hardcover_pages,
                        last_synced_status_id, last_synced_pct, last_synced_at, last_error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_key) DO UPDATE SET
                        normalized_key = CASE WHEN excluded.normalized_key != '' THEN excluded.normalized_key ELSE hardcover_progress_sync.normalized_key END,
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE hardcover_progress_sync.title END,
                        author = CASE WHEN excluded.author != '' THEN excluded.author ELSE hardcover_progress_sync.author END,
                        hardcover_book_id = CASE WHEN excluded.hardcover_book_id != '' THEN excluded.hardcover_book_id ELSE hardcover_progress_sync.hardcover_book_id END,
                        hardcover_user_book_id = CASE WHEN excluded.hardcover_user_book_id != '' THEN excluded.hardcover_user_book_id ELSE hardcover_progress_sync.hardcover_user_book_id END,
                        hardcover_edition_id = CASE WHEN excluded.hardcover_edition_id != '' THEN excluded.hardcover_edition_id ELSE hardcover_progress_sync.hardcover_edition_id END,
                        hardcover_pages = CASE WHEN excluded.hardcover_pages > 0 THEN excluded.hardcover_pages ELSE hardcover_progress_sync.hardcover_pages END,
                        last_synced_status_id = excluded.last_synced_status_id,
                        last_synced_pct = excluded.last_synced_pct,
                        last_synced_at = excluded.last_synced_at,
                        last_error = excluded.last_error
                    """,
                    (
                        book_key,
                        nk,
                        title,
                        author,
                        str(data.get("hardcover_book_id") or "").strip(),
                        str(data.get("hardcover_user_book_id") or "").strip(),
                        str(data.get("hardcover_edition_id") or "").strip(),
                        int(data.get("hardcover_pages") or 0),
                        int(data.get("last_synced_status_id") or 0),
                        float(data.get("last_synced_pct") or 0.0),
                        str(data.get("last_synced_at") or "").strip(),
                        str(data.get("last_error") or "").strip()[:240],
                    ),
                )
        return self.get_hardcover_progress_sync(book_key=book_key) or {}




