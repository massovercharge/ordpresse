"""Tests for the 5 Dictionary Generator upgrades:
1. Danish compound splitter (Rule C)
2. Plain E-Ink HTML formatter & exact StarDict counts
3. Pipeline compact mode, coverage report, exact counts, and old build pruning
4. lookup_misses feedback loop (DB + lookup_service + API)
5. Building directly from Book Archive EPUBs + KOReader Wi-Fi dictionary endpoints
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import time
import zipfile

from fastapi import HTTPException
import pytest

from ordpresse.db import Database
from ordpresse.formatter import strip_inline_css_for_plain_eink
from ordpresse.orthography import synthesize_compound_entry
from ordpresse.pipeline import Pipeline
from ordpresse.stardict_writer import StarDictEntry, StarDictWriter
from ordpresse.web import lookup_service


def _isolated_db(tmp_path: Path) -> Database:
    return Database(
        datasets_path=tmp_path / "datasets.sqlite3",
        cache_path=tmp_path / "cache.sqlite3",
    )


def _seed_cor_for_compounds(db: Database) -> None:
    with db.datasets_conn:
        db.datasets_conn.executemany(
            "INSERT OR IGNORE INTO cor_sem (sense_id, lemma_id, lemma, pos) VALUES (?, ?, ?, ?)",
            [
                ("COR.1", "L.1", "vinter", "sb.fk."),
                ("COR.2", "L.2", "storm", "sb.fk."),
                ("COR.3", "L.3", "husmand", "sb.fk."),
                ("COR.4", "L.4", "kone", "sb.fk."),
                ("COR.5", "L.5", "skov", "sb.fk."),
                ("COR.6", "L.6", "vej", "sb.fk."),
                ("COR.7", "L.7", "til", "præp."),
            ],
        )
        db.datasets_conn.executemany(
            "INSERT OR IGNORE INTO cor_definitions (sense_id, definition, examples) VALUES (?, ?, ?)",
            [
                ("COR.1", "den koldeste årstid mellem efterår og forår", ""),
                ("COR.2", "meget kraftig vind eller uvejr", ""),
                ("COR.3", "ejer eller fæster af et lille landbrug", ""),
                ("COR.4", "gift kvinde eller ægtefælle", ""),
                ("COR.5", "større område tæt bevokset med træer", ""),
                ("COR.6", "færdselsåre eller sti gennem landskabet", ""),
                ("COR.7", "angiver retning mod et mål", ""),
            ],
        )
        db.datasets_conn.executemany(
            "INSERT OR IGNORE INTO cor_forms (lemma_id, lemma, gloss, gram, pos, fullform, norm_status) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("L.2", "storm", "", "SUBST.sg.def", "sb.fk.", "stormen", "N"),
                ("L.6", "vej", "", "SUBST.sg.def", "sb.fk.", "vejen", "N"),
            ],
        )


def _make_sample_epub(tmp_path: Path, filename: str, body_text: str) -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?><package xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<metadata><dc:title>Testroman</dc:title><dc:creator>Tester</dc:creator></metadata>"
            '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr("OEBPS/ch1.xhtml", f"<html><body><p>{body_text}</p></body></html>")
    p = tmp_path / filename
    p.write_bytes(buf.getvalue())
    return p


def test_danish_compound_splitter_rule_c(tmp_path):
    db = _isolated_db(tmp_path)
    _seed_cor_for_compounds(db)

    # 1. Direct split: vinter + storm
    c1 = synthesize_compound_entry("vinterstorm", db)
    assert c1 is not None
    assert c1.headword == "vinterstorm"
    assert c1.pos == "sb. fk."
    assert "vinter + storm" in c1.summary_hook
    assert not c1.summary_hook.endswith(("...", "…"))

    # 2. Fuge-s split: husmand + s + kone
    c2 = synthesize_compound_entry("husmandskone", db)
    assert c2 is not None
    assert c2.headword == "husmandskone"
    assert "husmand + kone" in c2.summary_hook

    # 3. Inflected right component: vinter + stormen (via storm)
    c3 = synthesize_compound_entry("vinterstormen", db)
    assert c3 is not None
    assert c3.headword == "vinterstorm"
    assert "vinterstormen" in {x.lower() for x in c3.inflections}

    # 4. Preposition <4 chars + word (tilvej) or short random token must NOT split
    assert synthesize_compound_entry("tilvej", db) is None
    assert synthesize_compound_entry("abcde", db) is None
    assert synthesize_compound_entry("123456", db) is None


def test_plain_eink_formatter_and_exact_stardict_counts(tmp_path):
    raw_html = (
        '<div><b>hus</b> <i>sb.</i></div>'
        '<div style="margin:3px 0;padding:2px 6px;border-left:2px solid #555;"><b>•</b> bygning til beboelse</div>'
        "<ol><li>En bygning til mennesker.</li></ol>"
        '<hr/><div style="margin-top:3px;"><small style="color:#666;">Kilde: COR-SEM</small></div>'
    )
    plain = strip_inline_css_for_plain_eink(raw_html)
    assert "style=" not in plain
    assert "<hr" not in plain.lower()
    assert "<div><b>hus</b>" in plain
    assert "<ol><li>En bygning til mennesker.</li></ol>" in plain

    writer = StarDictWriter(bookname="Test Plain E-Ink")
    entries = [
        StarDictEntry(
            headword="hus",
            html_content=raw_html,
            synonyms=["huset", "husets", "huse"],  # husets is redundant genitive -> pruned
        ),
        StarDictEntry(
            headword="huset",  # separate headword colliding? No, unique, check syn count matches .ifo
            html_content="<div><b>skov</b> <i>sb.</i></div><ol><li>Træbevokset område.</li></ol>",
            synonyms=["skoven", "skovens"],
        ),
    ]
    entries[1].headword = "skov"

    files = writer.compile(
        entries=entries,
        output_dir=tmp_path / "sd",
        compress_dict=False,
        plain_eink=True,
    )
    ifo_text = files["ifo"].read_text(encoding="utf-8")
    assert f"wordcount={writer.last_wordcount}\n" in ifo_text
    assert f"synwordcount={writer.last_synwordcount}\n" in ifo_text
    assert writer.last_wordcount == 2
    assert writer.last_synwordcount == 3  # huset, huse, skoven (redundant genitives husets & skovens pruned)


def test_stardict_exact_counts_and_pipeline_compact_coverage_pruning(tmp_path):
    # Verify exact writer counts cleanly
    writer = StarDictWriter(bookname="Exact Counts")
    files = writer.compile(
        entries=[
            StarDictEntry(
                headword="hus",
                html_content="<div><b>hus</b></div><ol><li>Bygning til beboelse.</li></ol>",
                synonyms=["huset", "huse", "husets"],
            ),
            StarDictEntry(
                headword="gård",
                html_content="<div><b>gård</b></div><ol><li>Lille landbrugsejendom.</li></ol>",
                synonyms=["gården", "gårdens"],
            ),
        ],
        output_dir=tmp_path / "exact",
        compress_dict=False,
        plain_eink=True,
    )
    ifo = files["ifo"].read_text(encoding="utf-8")
    assert f"wordcount={writer.last_wordcount}" in ifo
    assert f"synwordcount={writer.last_synwordcount}" in ifo
    dict_text = files["dict"].read_bytes().decode("utf-8")
    assert "style=" not in dict_text

    # Pipeline compact_mode, plain_eink, coverage_report, exact counts, and old build pruning
    db = _isolated_db(tmp_path)
    _seed_cor_for_compounds(db)
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Create 3 old build directories with staggered mtimes
    for idx in range(3):
        old_d = out_dir / f"build_old_{idx}"
        old_d.mkdir()
        (old_d / "ordpresse.zip").write_bytes(b"zip")
        ts = time.time() - (300 - idx * 50)
        os.utime(old_d, (ts, ts))

    epub_path = _make_sample_epub(
        tmp_path,
        "roman.epub",
        "Vinterstorm raser over skov mens ukendtpludderord gentages ukendtpludderord.",
    )
    pipe = Pipeline(db=db, output_dir=out_dir)
    res = pipe.run(
        epub_files=[epub_path],
        include_seeds=True,
        full_dictionary=False,
        allow_network=False,
        compact_mode=True,
        plain_eink=True,
        keep_recent_builds=2,
    )

    # Old build pruning: keep_recent_builds=2 -> 1 preserved newest + 1 previous = max 2 build_* dirs
    remaining_dirs = [d.name for d in out_dir.glob("build_*") if d.is_dir()]
    assert len(remaining_dirs) == 2
    assert res.output_dir.name in remaining_dirs

    # Exact counts match .ifo
    ifo_lines = res.files["ifo"].read_text(encoding="utf-8")
    assert f"wordcount={res.entry_count}" in ifo_lines
    assert f"synwordcount={res.synonym_count}" in ifo_lines

    # Compact mode: 'kone' from COR was NOT in epub, while 'skov' and synthesized 'vinterstorm' WERE
    idx_bytes = res.files["idx"].read_bytes()
    assert b"skov\x00" in idx_bytes
    assert b"vinterstorm\x00" in idx_bytes
    assert b"kone\x00" not in idx_bytes

    # Plain E-Ink: no style= inside compiled .dict/.dict.dz
    with zipfile.ZipFile(res.zip_path, "r") as zf:
        assert "ordpresse/ordpresse.ifo" in zf.namelist()
    if res.files["dict"].suffix == ".dict":
        assert "style=" not in res.files["dict"].read_text(encoding="utf-8")

    # Coverage report includes compounds_synthesized and unresolved words
    cov = res.coverage_report
    assert cov is not None
    assert cov["compounds_synthesized"] >= 1
    assert 0.0 < cov["coverage_pct"] < 100.0
    unresolved_words = {u["word"]: u["count"] for u in cov["top_unresolved"]}
    assert unresolved_words.get("ukendtpludderord", 0) >= 2


def test_lookup_misses_db_service_and_api(tmp_path, auth_client, monkeypatch):
    db = _isolated_db(tmp_path)
    db.record_lookup_miss("Slidstærk")
    db.record_lookup_miss("slidstærk")
    db.record_lookup_miss("forunderlig")

    misses = db.list_lookup_misses()
    assert misses[0]["word"] == "slidstærk"
    assert misses[0]["miss_count"] == 2
    assert any(m["word"] == "forunderlig" for m in misses)

    # Resolving a word in definitions auto-clears it from lookup_misses
    db.set_cached("slidstærk", "ddo", "slidstærk", "<div><b>slidstærk</b></div><ol><li>Holdbar.</li></ol>", [])
    misses_after = db.list_lookup_misses()
    assert all(m["word"] != "slidstærk" for m in misses_after)

    # Test GET/DELETE /api/build/lookup-misses against live DB mock
    import ordpresse.web.routers.build as build_router
    monkeypatch.setattr(build_router, "_get_database", lambda: db)
    r_list = auth_client.get("/api/build/lookup-misses")
    assert r_list.status_code == 200
    assert any(it["word"] == "forunderlig" for it in r_list.json()["items"])

    r_del = auth_client.delete("/api/build/lookup-misses/forunderlig")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert db.list_lookup_misses() == []

    # Verify perform_koreader_lookup records misses when no online/local match exists
    monkeypatch.setattr(lookup_service, "_scrape_ordnet_live_worker", lambda *a, **kw: (None, None, False, False))
    monkeypatch.setattr(lookup_service, "OUTPUT_DIR", tmp_path / "empty_out")
    res = asyncio.run(lookup_service.perform_koreader_lookup("splintergale", db=db))
    assert res["entries"] == []
    assert any(m["word"] == "splintergale" for m in db.list_lookup_misses())


def test_archive_build_and_koreader_wifi_dictionary_endpoints(tmp_path, client, auth_client, monkeypatch):
    import ordpresse.web.routers.build as build_router
    import ordpresse.web.routers.koreader as koreader_router

    db = _isolated_db(tmp_path)
    books_dir = tmp_path / "books"
    books_dir.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "dict_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    epub_p = _make_sample_epub(books_dir, "arkiv_bog.epub", "En husmandskone vandrede ad skovstien.")
    md5 = "1234567890abcdef1234567890abcdef"
    db.save_downloaded_book(
        md5=md5,
        title="Arkiv Bog",
        author="Forfatter",
        filename="arkiv_bog.epub",
        size_bytes=epub_p.stat().st_size,
        download_source="test",
    )

    monkeypatch.setattr(build_router, "_get_database", lambda: db)
    monkeypatch.setattr(build_router, "get_books_dir", lambda: books_dir)
    monkeypatch.setattr(build_router, "OUTPUT_DIR", out_dir)
    monkeypatch.setattr("ordpresse.config.OUTPUT_DIR", out_dir)

    captured_calls: list[dict] = []

    class DummyPipeline:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, **kwargs):
            captured_calls.append(kwargs)
            b_dir = out_dir / "build_test123"
            b_dir.mkdir(parents=True, exist_ok=True)
            zp = b_dir / "ordpresse.zip"
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("ordpresse/ordpresse.ifo", "wordcount=1\n")
            from ordpresse.pipeline import BuildResult
            return BuildResult(
                build_id="test123",
                bookname="Test",
                entry_count=1,
                synonym_count=0,
                output_dir=b_dir,
                zip_path=zp,
                files={},
                coverage_report={"coverage_pct": 100.0, "covered_tokens": 1, "total_unique_tokens": 1, "compounds_synthesized": 1, "top_unresolved": []},
            )

    monkeypatch.setattr(build_router, "Pipeline", DummyPipeline)

    res = auth_client.post(
        "/api/build",
        data={
            "archive_book_md5s": md5,
            "compact_mode": "true",
            "plain_eink": "true",
            "allow_network": "false",
            "scrape_mode": "server",
        },
    )
    assert res.status_code == 200
    bid = res.json()["build_id"]

    # Wait briefly for executor thread to complete
    deadline = time.time() + 5.0
    while time.time() < deadline and not captured_calls:
        time.sleep(0.05)

    assert len(captured_calls) == 1
    assert epub_p in captured_calls[0]["epub_files"]
    assert captured_calls[0]["compact_mode"] is True
    assert captured_calls[0]["plain_eink"] is True

    # Crucial safety invariant: archive EPUB on disk must NEVER be deleted after build
    deadline = time.time() + 5.0
    while time.time() < deadline:
        ev = auth_client.get(f"/api/build/events/{bid}")
        if '"status": "done"' in ev.text:
            break
        time.sleep(0.05)
    assert epub_p.exists()

    # Check KOReader Wi-Fi dictionary endpoints
    api_key, _ = db.create_api_key("KOReader Wi-Fi Tester")
    app_db = Database()
    app_key, _ = app_db.create_api_key("App KOReader Tester")

    # External unauthenticated call must return 401
    unauth = client.get("/api/v1/koreader/dictionary/info", headers={"CF-Connecting-IP": "198.51.100.5"})
    assert unauth.status_code == 401

    # Valid API key succeeds externally via Two-Zone middleware
    info_resp = client.get(
        "/api/v1/koreader/dictionary/info",
        headers={"CF-Connecting-IP": "198.51.100.5", "X-API-Key": app_key},
    )
    assert info_resp.status_code == 200
    info_json = info_resp.json()
    assert info_json["available"] is True
    assert info_json["build_id"] == "test123"
    assert info_json["download_url"] == "/api/v1/koreader/dictionary/latest.zip"

    dl_resp = client.get(
        "/api/v1/koreader/dictionary/latest.zip",
        headers={"CF-Connecting-IP": "198.51.100.5", "X-API-Key": app_key},
    )
    assert dl_resp.status_code == 200
    assert dl_resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(dl_resp.content), "r") as zf:
        assert "ordpresse/ordpresse.ifo" in zf.namelist()


def test_lookup_cor_query_plan_and_compound_splitter_performance(tmp_path):
    db = _isolated_db(tmp_path)
    _seed_cor_for_compounds(db)

    # Seed 'stor' and 'men' so 'stormen' would falsely split if Rule C ran before COR batch lookup
    with db.datasets_conn:
        db.datasets_conn.executemany(
            "INSERT OR IGNORE INTO cor_sem (sense_id, lemma_id, lemma, pos) VALUES (?, ?, ?, ?)",
            [
                ("COR.8", "L.8", "stor", "adj."),
                ("COR.9", "L.9", "men", "sb.itk."),
            ],
        )
        db.datasets_conn.executemany(
            "INSERT OR IGNORE INTO cor_definitions (sense_id, definition, examples) VALUES (?, ?, ?)",
            [
                ("COR.8", "af betydelig størrelse eller omfang", ""),
                ("COR.9", "skavank eller varig skade", ""),
            ],
        )

    # 1. Verify UNION query in lookup_cor_lemma_definitions uses indexes (no table SCAN)
    plan_rows = db.datasets_conn.execute(
        """
        EXPLAIN QUERY PLAN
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
        ("husmand", "husmand", "husmand"),
    ).fetchall()
    plan_details = " | ".join(str(tuple(r)) for r in plan_rows)
    assert "SCAN cs" not in plan_details
    assert "SCAN cf" not in plan_details
    assert "SCAN cd" not in plan_details

    # Verify both direct lemma and inflected fullform resolve properly
    assert any(r["lemma"] == "husmand" for r in db.lookup_cor_lemma_definitions("husmand"))
    assert any(r["lemma"] == "storm" for r in db.lookup_cor_lemma_definitions("stormen"))

    # 2. Verify in-memory lemma_index works with db=None (zero SQLite calls)
    lemma_index = {
        "husmand": ("husmand", "sb.fk.", "ejer eller fæster af et lille landbrug"),
        "kone": ("kone", "sb.fk.", "gift kvinde eller ægtefælle"),
    }
    in_mem_entry = synthesize_compound_entry("husmandskone", db=None, lemma_index=lemma_index)
    assert in_mem_entry is not None
    assert in_mem_entry.headword == "husmandskone"
    assert "husmand + kone" in in_mem_entry.summary_hook

    # 3. Verify Pipeline resolves COR inflected 'stormen' via COR (not false 'stor + men' split),
    # while still synthesizing genuine compound 'vinterstorm' after COR/ODS lookups.
    out_dir = tmp_path / "perf_out"
    epub_path = _make_sample_epub(tmp_path, "perf.epub", "Stormen raser mens vinterstorm hærger.")
    res = Pipeline(db=db, output_dir=out_dir).run(
        epub_files=[epub_path],
        include_seeds=False,
        full_dictionary=False,
        allow_network=False,
        compact_mode=True,
    )
    idx_bytes = res.files["idx"].read_bytes()
    assert b"storm\x00" in idx_bytes
    assert b"vinterstorm\x00" in idx_bytes
    assert b"stormen\x00" not in idx_bytes
    assert b"stormen\x00" in res.files["syn"].read_bytes()
    assert res.coverage_report is not None
    assert res.coverage_report["compounds_synthesized"] == 1
