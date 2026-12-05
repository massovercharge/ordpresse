"""Streaming downloader and TSV->SQLite importer for COR and ODS datasets.

Follows strict memory-safety rules (< 250 MB RAM) by streaming lines and batch-inserting
10,000 rows at a time into SQLite with WAL mode.
"""

import csv
import io
import logging
import os
from pathlib import Path
import re
from typing import Callable, Generator, List, Optional, Tuple
import uuid
import zipfile
import requests

from ordpresse.config import (
    COR_BASE_FALLBACK_URL,
    COR_BASE_URL,
    COR_EXT_URL,
    COR_SEM_EXT_URL,
    COR_SEM_URL,
    DATASETS_DB_PATH,
    ODS_FULLFORMS_URL,
    RAW_DATA_DIR,
    REQUEST_TIMEOUT,
    USER_AGENT,
)
from ordpresse.db import Database
from ordpresse.synthesizer import COR_SEM_ID_COMPLETIONS

logger = logging.getLogger(__name__)

BATCH_SIZE = 10000


def download_file_stream(url: str, dest_path: Path, progress_cb: Optional[Callable[[str], None]] = None) -> bool:
    """Download a file with streaming chunks atomically via a .part temp file."""
    headers = {"User-Agent": USER_AGENT}
    part_path = dest_path.with_name(dest_path.name + ".part")
    try:
        if progress_cb:
            progress_cb(f"Downloader {dest_path.name} fra {url}...")
        with requests.get(url, headers=headers, stream=True, timeout=REQUEST_TIMEOUT) as r:
            if r.status_code != 200:
                logger.warning(f"Download fejlede for {url} (HTTP {r.status_code})")
                part_path.unlink(missing_ok=True)
                return False
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with open(part_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
        os.replace(part_path, dest_path)
        return True
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        logger.warning(f"Fejl ved download af {url}: {exc}")
        return False


def extract_cor_lemma_id(cor_id: str) -> str:
    """CRITICAL: Extract lemma ID from COR or COR.EXT ID.
    
    In COR: COR.68025.110.01 (4 parts) -> COR.68025
    In COR.EXT: COR.EXT.142887.120.01 (5 parts) -> COR.EXT.142887
    If already a lemma id (e.g. COR.51220 or COR.EXT.137129): keep as is.
    """
    parts = cor_id.strip().split(".")
    if len(parts) >= 4:
        return cor_id.strip().rsplit(".", 2)[0]
    return cor_id.strip()


def extract_pos(gram: str) -> str:
    """Extract part of speech prefix (e.g. 'sb.' from 'sb.fk.sg.ubest')."""
    if not gram:
        return ""
    m = re.match(r"^([a-zæøå]+\.)", gram.strip().lower())
    return m.group(1) if m else gram.split(".")[0] + "."


def stream_cor_forms(file_path: Path) -> Generator[Tuple[str, str, str, str, str, str, str], None, None]:
    """Stream cor1.5.1.0.tsv (6 cols) or corext1.0.tsv (8 cols) line-by-line."""
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        for row in reader:
            if not row or len(row) < 5:
                continue
            cor_id = row[0].strip()
            if cor_id.startswith("#") or "cor_id" in cor_id.lower() or "id" in cor_id.lower():
                continue
            lemma_id = extract_cor_lemma_id(cor_id)
            lemma = row[1].strip()

            if len(row) >= 8:
                # corext1.0.tsv format (8 columns)
                gloss = row[2].strip()
                pos = row[3].strip()
                gram = row[6].strip()
                fullform = row[-1].strip() or lemma
                norm_status = row[5].strip()
            else:
                # cor1.5.1.0.tsv format (6 columns)
                gloss = row[2].strip() if len(row) > 2 else ""
                gram = row[3].strip() if len(row) > 3 else ""
                pos = extract_pos(gram)
                fullform = row[4].strip() if len(row) > 4 else lemma
                norm_status = row[5].strip() if len(row) > 5 else ""

            yield (lemma_id, lemma, gloss, gram, pos, fullform, norm_status)


def stream_cor_sem(file_path: Path) -> Generator[Tuple[str, str, str, str], None, None]:
    """Stream cor.sem.1.0.tsv mapping sense_id to lemma_id, lemma, pos."""
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        first_row = True
        for row in reader:
            if not row or len(row) < 5:
                continue
            if first_row:
                first_row = False
                continue  # Skip header row

            sense_id = row[0].strip()
            lemma = row[5].strip() if len(row) > 5 else ""
            pos = row[6].strip() if len(row) > 6 else ""

            lids = []
            if len(row) > 1 and row[1].strip():
                lids.extend(row[1].strip().split("|"))
            if len(row) > 2 and row[2].strip():
                lids.extend(row[2].strip().split("|"))

            if not lids:
                yield (sense_id, "", lemma, pos)
            else:
                for raw_lid in lids:
                    raw_lid = raw_lid.strip()
                    if raw_lid:
                        yield (sense_id, extract_cor_lemma_id(raw_lid), lemma, pos)


def stream_cor_sem_ext(file_path: Path) -> Generator[Tuple[str, str, str], None, None]:
    """Stream cor.sem.ext.1.0.tsv mapping sense_id to definition and examples."""
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        first_row = True
        for row in reader:
            if not row or len(row) < 2:
                continue
            if first_row:
                first_row = False
                continue

            sense_id = row[0].strip()
            definition = row[1].strip() if len(row) > 1 else ""
            if sense_id in COR_SEM_ID_COMPLETIONS and (definition.endswith("…") or definition.endswith("...")):
                definition = COR_SEM_ID_COMPLETIONS[sense_id]
            examples = row[2].strip() if len(row) > 2 else ""
            if examples and "|" in examples:
                examples = examples.split("|")[0].strip()
            yield (sense_id, definition, examples)


def stream_ods_forms(tsv_file_obj) -> Generator[Tuple[str, str, str, str, str, str], None, None]:
    """Stream ods-fullforms.tsv (5 columns) line-by-line."""
    reader = csv.reader(tsv_file_obj, delimiter="\t", quoting=csv.QUOTE_NONE)
    for row in reader:
        if not row or len(row) < 2:
            continue
        inflected = row[0].strip()
        if inflected.startswith("#") or "inflected" in inflected.lower():
            continue
        headword = row[1].strip() if len(row) > 1 else inflected
        homograph = row[2].strip() if len(row) > 2 else ""
        pos = row[3].strip() if len(row) > 3 else ""
        ods_id = row[4].strip() if len(row) > 4 else ""
        inflected_lower = inflected.lower()
        yield (inflected_lower, inflected, headword, homograph, pos, ods_id)


class DatasetImporter:
    """Manages downloading raw data and streaming imports into datasets.sqlite3."""

    def __init__(self, raw_dir: Path = RAW_DATA_DIR, db_path: Path = DATASETS_DB_PATH):
        self.raw_dir = raw_dir
        self.db_path = db_path
        self.raw_dir.mkdir(parents=True, exist_ok=True)

    def download_datasets(self, progress_cb: Optional[Callable[[str], None]] = None) -> None:
        """Download missing raw dataset files into ./data/raw/."""
        files_to_download = [
            (self.raw_dir / "cor1.5.1.0.tsv", COR_BASE_URL, COR_BASE_FALLBACK_URL),
            (self.raw_dir / "corext1.0.tsv", COR_EXT_URL, None),
            (self.raw_dir / "cor.sem.1.0.tsv", COR_SEM_URL, None),
            (self.raw_dir / "cor.sem.ext.1.0.tsv", COR_SEM_EXT_URL, None),
            (self.raw_dir / "ods-fullform.zip", ODS_FULLFORMS_URL, None),
        ]

        for target_file, primary_url, fallback_url in files_to_download:
            if target_file.exists() and target_file.stat().st_size > 0:
                if progress_cb:
                    progress_cb(f"Fundet eksisterende {target_file.name}")
                continue

            success = download_file_stream(primary_url, target_file, progress_cb)
            if not success and fallback_url:
                if progress_cb:
                    progress_cb(f"Prøver fallback URL: {fallback_url}")
                download_file_stream(fallback_url, target_file, progress_cb)

    def import_all(self, progress_cb: Optional[Callable[[str], None]] = None) -> None:
        """Stream import all downloaded raw datasets atomically and idempotently into SQLite."""
        from ordpresse.db import _INITIALIZED_DATASETS_PATHS

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        staging_path = self.db_path.with_name(f"{self.db_path.name}.{uuid.uuid4().hex[:8]}.staging")

        def _cleanup_sidecars(path: Path) -> None:
            for suffix in ("", "-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)

        try:
            with Database(datasets_path=staging_path, bulk_mode=True) as db:
                conn = db.datasets_conn

                # 1. Import COR base forms
                for cor_filename in ["cor1.5.1.0.tsv", "cor1.01b.tsv", "corext1.0.tsv"]:
                    cor_path = self.raw_dir / cor_filename
                    if cor_path.exists():
                        if progress_cb:
                            progress_cb(f"Importerer {cor_filename}...")
                        batch = []
                        cursor = conn.cursor()
                        for item in stream_cor_forms(cor_path):
                            batch.append(item)
                            if len(batch) >= BATCH_SIZE:
                                cursor.executemany(
                                    "INSERT INTO cor_forms VALUES (?, ?, ?, ?, ?, ?, ?)",
                                    batch,
                                )
                                conn.commit()
                                batch = []
                        if batch:
                            cursor.executemany(
                                "INSERT INTO cor_forms VALUES (?, ?, ?, ?, ?, ?, ?)",
                                batch,
                            )
                            conn.commit()

                # 2. Import COR semantic mappings
                sem_path = self.raw_dir / "cor.sem.1.0.tsv"
                if sem_path.exists():
                    if progress_cb:
                        progress_cb("Importerer cor.sem.1.0.tsv...")
                    batch = []
                    cursor = conn.cursor()
                    for item in stream_cor_sem(sem_path):
                        batch.append(item)
                        if len(batch) >= BATCH_SIZE:
                            cursor.executemany("INSERT INTO cor_sem VALUES (?, ?, ?, ?)", batch)
                            conn.commit()
                            batch = []
                    if batch:
                        cursor.executemany("INSERT INTO cor_sem VALUES (?, ?, ?, ?)", batch)
                        conn.commit()

                # 3. Import COR definitions
                sem_ext_path = self.raw_dir / "cor.sem.ext.1.0.tsv"
                if sem_ext_path.exists():
                    if progress_cb:
                        progress_cb("Importerer cor.sem.ext.1.0.tsv...")
                    batch = []
                    cursor = conn.cursor()
                    for item in stream_cor_sem_ext(sem_ext_path):
                        batch.append(item)
                        if len(batch) >= BATCH_SIZE:
                            cursor.executemany(
                                "INSERT OR REPLACE INTO cor_definitions VALUES (?, ?, ?)",
                                batch,
                            )
                            conn.commit()
                            batch = []
                    if batch:
                        cursor.executemany(
                            "INSERT OR REPLACE INTO cor_definitions VALUES (?, ?, ?)",
                            batch,
                        )
                        conn.commit()

                # 4. Import ODS Fullforms
                ods_zip_path = self.raw_dir / "ods-fullform.zip"
                if not ods_zip_path.exists():
                    ods_zip_path = self.raw_dir / "ods-fullforms.zip"
                ods_tsv_path = self.raw_dir / "ods-fullforms.tsv"

                if ods_tsv_path.exists():
                    if progress_cb:
                        progress_cb("Importerer ods-fullforms.tsv...")
                    with open(ods_tsv_path, "r", encoding="utf-8", errors="replace") as f:
                        batch = []
                        cursor = conn.cursor()
                        for item in stream_ods_forms(f):
                            batch.append(item)
                            if len(batch) >= BATCH_SIZE:
                                cursor.executemany("INSERT INTO ods_forms VALUES (?, ?, ?, ?, ?, ?)", batch)
                                conn.commit()
                                batch = []
                        if batch:
                            cursor.executemany("INSERT INTO ods_forms VALUES (?, ?, ?, ?, ?, ?)", batch)
                            conn.commit()

                elif ods_zip_path.exists():
                    if progress_cb:
                        progress_cb(f"Åbner og streamer {ods_zip_path.name}...")
                    try:
                        with zipfile.ZipFile(ods_zip_path, "r") as zf:
                            file_names = [
                                n for n in zf.namelist()
                                if not n.endswith("/") and not n.startswith("__MACOSX")
                            ]
                            tsv_names = [n for n in file_names if n.lower().endswith((".tsv", ".csv"))]
                            if not tsv_names:
                                tsv_names = [n for n in file_names if "ods" in n.lower()]
                            if tsv_names:
                                with zf.open(tsv_names[0]) as zf_entry:
                                    stream = io.TextIOWrapper(zf_entry, encoding="utf-8", errors="replace")
                                    batch = []
                                    cursor = conn.cursor()
                                    for item in stream_ods_forms(stream):
                                        batch.append(item)
                                        if len(batch) >= BATCH_SIZE:
                                            cursor.executemany("INSERT INTO ods_forms VALUES (?, ?, ?, ?, ?, ?)", batch)
                                            conn.commit()
                                            batch = []
                                    if batch:
                                        cursor.executemany("INSERT INTO ods_forms VALUES (?, ?, ?, ?, ?, ?)", batch)
                                        conn.commit()
                    except Exception as exc:
                        logger.warning(f"Fejl ved streaming fra {ods_zip_path.name}: {exc}")

                if progress_cb:
                    progress_cb("Færdiggør SQLite indeksering...")
                conn.execute("ANALYZE;")
                conn.commit()
                conn.execute("PRAGMA synchronous = NORMAL;")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

            # Clean stale WAL/SHM sidecars of target and staging before atomic swap
            for suffix in ("-wal", "-shm"):
                Path(f"{staging_path}{suffix}").unlink(missing_ok=True)
                Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
            os.replace(staging_path, self.db_path)
            _INITIALIZED_DATASETS_PATHS.discard(str(staging_path.resolve()))
            _INITIALIZED_DATASETS_PATHS.add(str(self.db_path.resolve()))
        except Exception:
            _cleanup_sidecars(staging_path)
            _INITIALIZED_DATASETS_PATHS.discard(str(staging_path.resolve()))
            raise
