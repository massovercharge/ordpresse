"""Regression tests for Fase 2 core engine, concurrency, DB, StarDict, and linguistic fixes."""

import asyncio
import io
from pathlib import Path
import threading
import time
import zipfile

import pytest
from starlette.testclient import TestClient

from ordpresse import cli
from ordpresse.datasets import DatasetImporter, download_file_stream
from ordpresse.db import Database
from ordpresse.orthography import is_redundant_genitive, sanitize_headword
from ordpresse.pipeline import Pipeline
from ordpresse.scrapers import HistoricalScraper
from ordpresse.sources.nordic_1800s import NORDIC_1800S_ENTRIES
from ordpresse.sources.ods_scraper import clean_ods_definition_text
from ordpresse.sources.rate_limiter import ScrapeCoordinator, coordinator
from ordpresse.stardict_reader import StarDictReader
from ordpresse.stardict_writer import StarDictEntry, StarDictWriter
from ordpresse.triage import run_triage
from ordpresse.web.app import app
from ordpresse.web.lookup_service import perform_koreader_lookup


# ---------------------------------------------------------------------------
# K6: Pipeline.run seed merge, no global mutation, include_seeds, POS guard
# ---------------------------------------------------------------------------

def test_pipeline_merges_seeds_and_cached_without_nameerror_or_global_mutation(tmp_path):
    datasets_db = tmp_path / "datasets.sqlite3"
    cache_db = tmp_path / "cache.sqlite3"
    db = Database(datasets_path=datasets_db, cache_path=cache_db)

    # Seed COR-SEM with overlapping "udleve" and "skilling" plus a verb "spise"
    with db._datasets_lock:
        with db.datasets_conn as conn:
            conn.execute(
                "INSERT INTO cor_forms VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("COR.1", "udleve", "", "vb.præt", "vb.", "udlevede", "K"),
            )
            conn.execute(
                "INSERT INTO cor_sem VALUES (?, ?, ?, ?)",
                ("COR.SEM.1", "COR.1", "udleve", "vb."),
            )
            conn.execute(
                "INSERT INTO cor_definitions VALUES (?, ?, ?)",
                ("COR.SEM.1", "moderne betydning af udleve i nutidsdansk", ""),
            )
            conn.execute(
                "INSERT INTO cor_forms VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("COR.2", "skilling", "", "sb.fk", "sb.", "skilling", "K"),
            )
            conn.execute(
                "INSERT INTO cor_sem VALUES (?, ?, ?, ?)",
                ("COR.SEM.2", "COR.2", "skilling", "sb. fk."),
            )
            conn.execute(
                "INSERT INTO cor_definitions VALUES (?, ?, ?)",
                ("COR.SEM.2", "ældre mønt på en sekstendedel mark", ""),
            )
            conn.execute(
                "INSERT INTO cor_forms VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("COR.3", "spise", "", "vb.præt", "vb.", "spiste", "K"),
            )
            conn.execute(
                "INSERT INTO cor_sem VALUES (?, ?, ?, ?)",
                ("COR.SEM.3", "COR.3", "spise", "vb."),
            )
            conn.execute(
                "INSERT INTO cor_definitions VALUES (?, ?, ?)",
                ("COR.SEM.3", "indtage føde gennem munden", ""),
            )
            conn.execute(
                "INSERT INTO cor_forms VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("COR.4", "skuespil", "", "sb.itk", "sb.", "skuespil", "K"),
            )
            conn.execute(
                "INSERT INTO cor_sem VALUES (?, ?, ?, ?)",
                ("COR.SEM.4", "COR.4", "skuespil", "sb. itk."),
            )
            conn.execute(
                "INSERT INTO cor_definitions VALUES (?, ?, ?)",
                ("COR.SEM.4", "dramatisk værk opført på en scene", ""),
            )

    # Also seed a cached historical entry for "skuespil" to verify merge preserves modern COR-SEM
    db.set_cached(
        "skuespil",
        "ODS",
        "skuespil",
        "<div><b>skuespil</b> <i>sb. itk.</i></div><ol><li>historisk skuespilkunst fra 1700-tallet.</li></ol>",
        ["skuespillet"],
    )

    orig_udleve_infs = set(NORDIC_1800S_ENTRIES["udleve"].inflections)
    orig_udleve_srcs = list(NORDIC_1800S_ENTRIES["udleve"].sources_used)

    out_dir = tmp_path / "out"
    with Pipeline(db=db, output_dir=out_dir) as p:
        res = p.run(
            custom_words=["spiste"],
            include_seeds=True,
            full_dictionary=True,
            allow_network=False,
        )

    assert res.entry_count >= 4
    # Global seed must remain untouched
    assert set(NORDIC_1800S_ENTRIES["udleve"].inflections) == orig_udleve_infs
    assert list(NORDIC_1800S_ENTRIES["udleve"].sources_used) == orig_udleve_srcs

    reader = StarDictReader(res.files["ifo"])
    # Both historical and modern senses preserved for udleve
    udleve_html = reader.lookup("udleve")
    assert udleve_html is not None
    assert "HISTORISK BETYDNING" in udleve_html
    assert "NUTIDSDANSK" in udleve_html

    # Cached ODS merged with COR-SEM modern sense for skuespil
    skuespil_html = reader.lookup("skuespil")
    assert skuespil_html is not None
    assert "dramatisk værk" in skuespil_html
    assert "historisk skuespilkunst" in skuespil_html

    # Verb inflection "spiste" must resolve to "spise" (fixed inverted POS guard)
    spiste_entry = reader.lookup_entry("spiste")
    assert spiste_entry is not None
    assert spiste_entry[0] == "spise"

    # include_seeds=False skips NORDIC_1800S / MOLBECH seeds (e.g. "lægdslem" not in test COR-SEM)
    assert reader.lookup("lægdslem") is not None
    out_dir_no_seeds = tmp_path / "out_no_seeds"
    with Pipeline(db=db, output_dir=out_dir_no_seeds) as p2:
        res2 = p2.run(
            custom_words=["spise"],
            include_seeds=False,
            full_dictionary=False,
            allow_network=False,
        )
    reader2 = StarDictReader(res2.files["ifo"])
    assert reader2.lookup("lægdslem") is None
    db.close()


# ---------------------------------------------------------------------------
# K7: CLI default scrape_mode, ScrapeCoordinator livelock & cancellation
# ---------------------------------------------------------------------------

def test_cli_build_passes_server_scrape_mode(monkeypatch, tmp_path):
    captured: dict = {}

    class FakePipeline:
        def __init__(self, output_dir, bookname):
            pass

        def run(self, **kwargs):
            captured.update(kwargs)
            from ordpresse.pipeline import BuildResult
            return BuildResult(
                build_id="cli1",
                bookname="Test",
                entry_count=1,
                synonym_count=0,
                output_dir=tmp_path,
                zip_path=tmp_path / "ordpresse.zip",
                files={},
            )

    monkeypatch.setattr(cli, "Pipeline", FakePipeline)
    monkeypatch.setattr("sys.argv", ["ordpresse", "build", "--words", "hest"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert captured["scrape_mode"] == "server"


@pytest.mark.anyio
async def test_scrape_coordinator_no_livelock_and_clean_cancellation():
    coord = ScrapeCoordinator()
    coord.burst_capacity = 5
    coord.tokens = 5.0

    # Build A sits in bookmarklet mode; Build B in server mode must NOT starve!
    coord.register_build("build_a", ["ord1"], initial_mode="bookmarklet")
    coord.register_build("build_b", ["ord2"], initial_mode="server")

    got_b = await asyncio.wait_for(coord.acquire_token_or_peer_resolve("build_b", "ord2"), timeout=0.5)
    assert got_b is True

    # Test cancellation immediately breaks out of bookmarklet wait
    cancelled = False
    wait_task = asyncio.create_task(
        coord.acquire_token_or_peer_resolve("build_a", "ord1", is_cancelled=lambda: cancelled)
    )
    await asyncio.sleep(0.05)
    cancelled = True
    coord.trigger_skip_remaining("build_a")
    with pytest.raises(RuntimeError, match="afbrudt"):
        await asyncio.wait_for(wait_task, timeout=0.5)

    # Test skip without cancellation returns False immediately
    coord.register_build("build_skip", ["ord_s"], initial_mode="bookmarklet")
    skip_task = asyncio.create_task(coord.acquire_token_or_peer_resolve("build_skip", "ord_s"))
    await asyncio.sleep(0.05)
    coord.trigger_skip_remaining("build_skip")
    assert await asyncio.wait_for(skip_task, timeout=0.5) is False
    coord.unregister_build("build_skip")

    # Test mark_word_resolved does not double count casing variants
    coord.register_build("build_c", ["Lægdslem"], initial_mode="bookmarklet")
    coord.mark_word_resolved("lægdslem", "build_c")
    assert coord.get_resolved_count("build_c") == 1

    coord.unregister_build("build_a")
    coord.unregister_build("build_b")
    coord.unregister_build("build_c")


def test_build_cancel_wakes_coordinator_and_sse_multi_subscriber(auth_client):
    from ordpresse.web.state import ACTIVE_BUILDS, BuildJob

    bid = "cancel_wake_1"
    job = BuildJob(build_id=bid, status="building")
    ACTIVE_BUILDS[bid] = job
    coordinator.register_build(bid, ["ord_x"], initial_mode="bookmarklet")

    q1 = job.subscribe()
    q2 = job.subscribe()

    res = auth_client.post(f"/api/build/cancel/{bid}")
    assert res.status_code == 200
    assert coordinator.should_skip_remaining(bid) is True
    assert not q1.empty()
    assert not q2.empty()

    job.unsubscribe(q1)
    job.unsubscribe(q2)
    coordinator.unregister_build(bid)
    ACTIVE_BUILDS.pop(bid, None)


# ---------------------------------------------------------------------------
# K8: Thread-safe Database, schema re-init, TOCTOU & query fixes
# ---------------------------------------------------------------------------

def test_database_reinit_after_file_deletion_and_thread_safety(tmp_path):
    cache_p = tmp_path / "reinit_cache.sqlite3"
    datasets_p = tmp_path / "reinit_datasets.sqlite3"
    db1 = Database(datasets_path=datasets_p, cache_path=cache_p)
    db1.set_cached("hest", "ODS", "hest", "<div><b>hest</b></div><ol><li>et dyr</li></ol>", ["heste"])
    db1.close()

    # Delete file on disk and recreate via new Database() at exact same path
    cache_p.unlink()
    db2 = Database(datasets_path=datasets_p, cache_path=cache_p)
    assert db2.get_cached("hest") is None
    db2.set_cached("  ko  ", "ODS", "ko", "<div><b>ko</b></div><ol><li>et kvæg</li></ol>", ["køer"])
    assert db2.get_cached("ko") is not None

    # Multi-threaded concurrent reads & writes on same Database instance
    errors: list[Exception] = []

    def worker(idx: int):
        try:
            for j in range(10):
                db2.set_cached(f"w_{idx}_{j}", "ODS", f"w_{idx}_{j}", f"<div><b>w_{idx}_{j}</b></div><ol><li>def {j}</li></ol>", [])
                assert db2.get_cached(f"w_{idx}_{j}") is not None
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    # TTL respected for all online_lookup_cache statuses
    db2.set_online_cache("exp_found", "FOUND", '{"ok":true}', ttl_seconds=-1)
    assert db2.get_online_cache("exp_found") is None

    # replace_goodreads_want_to_read handles duplicate IDs cleanly
    inserted = db2.replace_goodreads_want_to_read([
        {"goodreads_book_id": "111", "title": "Bog A", "author": "Forf A"},
        {"goodreads_book_id": "111", "title": "Bog A", "author": "Forf A"},
    ])
    assert inserted == 2
    assert len(db2.list_goodreads_want_to_read()) == 1
    db2.close()


def test_update_cor_definition_preserves_untruncated_senses_and_null_norm_status(tmp_path):
    datasets_p = tmp_path / "ds.sqlite3"
    cache_p = tmp_path / "c.sqlite3"
    db = Database(datasets_path=datasets_p, cache_path=cache_p)
    with db._datasets_lock:
        with db.datasets_conn as conn:
            conn.execute("INSERT INTO cor_sem VALUES ('COR.SEM.10', 'COR.10', 'grund', 'sb.')")
            conn.execute("INSERT INTO cor_sem VALUES ('COR.SEM.11', 'COR.10', 'grund', 'sb.')")
            conn.execute("INSERT INTO cor_definitions VALUES ('COR.SEM.10', 'jordstykke eller byggegrund', '')")
            conn.execute("INSERT INTO cor_definitions VALUES ('COR.SEM.11', 'årsag eller…', '')")
            conn.execute("INSERT INTO cor_forms VALUES ('COR.10', 'grund', '', 'sb.fk.sg', 'sb.', 'grunden', NULL)")

    assert db.update_cor_definition("grund", "årsag eller bevæggrund") is True
    defs = {d["sense_id"]: d["definition"] for d in db.lookup_cor_lemma_definitions("grund")}
    assert defs["COR.SEM.10"] == "jordstykke eller byggegrund"
    assert defs["COR.SEM.11"] == "årsag eller bevæggrund"

    # NULL norm_status must be returned by lookup_cor_inflections
    infs = db.lookup_cor_inflections("grund", "sb.")
    assert "grunden" in infs
    assert db.get_all_cor_lemmas_with_definitions(limit=0) == []
    assert len(db.get_all_cor_lemmas_with_definitions(limit=1)) == 1
    db.close()


# ---------------------------------------------------------------------------
# H5: StarDict Æ/Ø/Å .syn preservation & reader dot-filename / homographs
# ---------------------------------------------------------------------------

def test_stardict_preserves_capital_danish_syn_and_handles_dotted_ifo_and_stale_dz(tmp_path):
    writer = StarDictWriter(bookname="Test\nLine")
    entries = [
        StarDictEntry(headword="abbed", html_content="<ol><li>klosterleder</li></ol>", synonyms=["Abbed", "abbeden"]),
        StarDictEntry(headword="æble", html_content="<ol><li>frugt</li></ol>", synonyms=["Æble", "æblet"]),
        StarDictEntry(headword="øl", html_content="<ol><li>drik</li></ol>", synonyms=["Øl", "øllet"]),
        StarDictEntry(headword="åbning", html_content="<ol><li>hul</li></ol>", synonyms=["Åbning", "åbningen"]),
        StarDictEntry(headword="bank", html_content="<ol><li>pengeinstitut</li></ol>", synonyms=["bænken"]),
        StarDictEntry(headword="bænk", html_content="<ol><li>siddeplads</li></ol>", synonyms=["bænken"]),
    ]
    # Place a stale .dict.dz that must be removed when compiling compress_dict=False
    stale_dz = tmp_path / "ordpresse.v2.dict.dz"
    stale_dz.write_bytes(b"stale")

    compiled = writer.compile(entries, output_dir=tmp_path, base_filename="ordpresse.v2", compress_dict=False)
    assert not stale_dz.exists()
    assert "\nLine" not in compiled["ifo"].read_text(encoding="utf-8").split("bookname=")[1].splitlines()[0]

    reader = StarDictReader(compiled["ifo"])
    syn_words = {s[0] for s in reader.syn_entries}
    assert "Abbed" not in syn_words
    assert "Æble" in syn_words
    assert "Øl" in syn_words
    assert "Åbning" in syn_words

    # Homographs sharing same synonym return all indices
    assert len(reader.binary_search_syn_all("bænken")) == 2


# ---------------------------------------------------------------------------
# H9: Atomic & idempotent datasets.py
# ---------------------------------------------------------------------------

def test_datasets_import_is_idempotent_and_skips_zip_dirs(tmp_path, monkeypatch):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    db_path = tmp_path / "datasets.sqlite3"

    (raw_dir / "cor1.5.1.0.tsv").write_text(
        "COR.1.110.01\thest\t\tsb.fk.sg.ubest\thest\tK\n",
        encoding="utf-8",
    )
    zip_path = raw_dir / "ods-fullform.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("ods-fullform/", "")
        zf.writestr("ods-fullform/ods-fullforms.tsv", "hesten\thest\t1\tsb.\t123\n")

    importer = DatasetImporter(raw_dir=raw_dir, db_path=db_path)
    importer.import_all()
    importer.import_all()

    db = Database(datasets_path=db_path, cache_path=tmp_path / "cache.sqlite3")
    cor_count = db.datasets_conn.execute("SELECT count(*) FROM cor_forms").fetchone()[0]
    ods_count = db.datasets_conn.execute("SELECT count(*) FROM ods_forms").fetchone()[0]
    assert cor_count == 1
    assert ods_count == 1
    db.close()

    # Failed download leaves no truncated file
    class FailResp:
        status_code = 500
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr("ordpresse.datasets.requests.get", lambda *a, **kw: FailResp())
    target = raw_dir / "failed.tsv"
    assert download_file_stream("https://example.org/failed.tsv", target) is False
    assert not target.exists()
    assert not (raw_dir / "failed.tsv.part").exists()


# ---------------------------------------------------------------------------
# Linguistic, scraper, triage & lookup negative-cache fixes
# ---------------------------------------------------------------------------

def test_linguistic_and_scraper_and_lookup_negative_cache_fixes(monkeypatch, tmp_path):
    assert sanitize_headword("fyr, selv")[0] != "lv"
    assert sanitize_headword("1. ø")[0] == "ø"
    assert is_redundant_genitive("menes", "mene", pos="vb.") is False
    assert is_redundant_genitive("max'", "max") is True
    assert is_redundant_genitive("max'", "ma") is False

    cleaned_ods = clean_ods_definition_text("Gammel betegnelse (jf. Landbo.) for fæstejord.")
    assert "for fæstejord" in cleaned_ods

    naob_html = """
    <article>
      <h1>ad</h1>
      <div class="ordklasse">adjektiv</div>
      <div class="definition">Som retning mod noget bestemt.</div>
    </article>
    """
    parsed_naob = HistoricalScraper.parse_naob_html("ad", naob_html)
    assert parsed_naob is not None
    assert parsed_naob["canonical_entry"].pos == "adj."

    # Negative cache must short-circuit live scraping
    db = Database()
    db.set_online_cache("ukendttestord_xyz", "NOT_FOUND", ttl_seconds=3600)
    called = []
    monkeypatch.setattr(
        "ordpresse.web.lookup_service._scrape_ordnet_live_worker",
        lambda *a, **kw: called.append(a) or (None, None, False, False),
    )
    res = asyncio.run(perform_koreader_lookup("ukendttestord_xyz", db))
    assert res["cached_not_found"] is True
    assert called == []

    # Triage runs with WAL + timeout and closes connections cleanly
    triage_db_path = tmp_path / "triage_c.sqlite3"
    triage_db = Database(cache_path=triage_db_path)
    triage_db.set_cached("hest", "ODS", "hest", "<div><b>hest</b></div><ol><li>et stort pattedyr med hove</li></ol>", [])
    triage_db.close()
    triage_res = run_triage(cache_db_path=triage_db_path, dry_run=True)
    assert triage_res.total_before == 1
    assert triage_res.keep_count == 1
