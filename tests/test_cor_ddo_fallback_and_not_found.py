"""Tests for COR spelling preservation, DDO <-> ODS cross-fallback, and non-final negative caching."""

import sqlite3
from unittest.mock import MagicMock

import pytest

from ordpresse.db import Database, init_datasets_db
from ordpresse.pipeline import Pipeline
from ordpresse.sources.rate_limiter import coordinator


def _seed_braeddeskur_datasets(datasets_path):
    """Create minimal datasets.sqlite3 with bræddeskur in COR (0 defs) -> ods_forms 'Brædeskur'."""
    Database(datasets_path=datasets_path, cache_path=datasets_path.parent / "tmp_cache.sqlite3")
    conn = sqlite3.connect(datasets_path)
    init_datasets_db(conn)
    with conn:
        forms = [
            ("COR.77597", "bræddeskur", "", "sb.itk.sg.ubest", "sb.", "bræddeskur", "N"),
            ("COR.77597", "bræddeskur", "", "sb.itk.sg.best", "sb.", "bræddeskuret", "N"),
            ("COR.77597", "bræddeskur", "", "sb.itk.pl.ubest", "sb.", "bræddeskure", "N"),
        ]
        conn.executemany(
            "INSERT INTO cor_forms (lemma_id, lemma, gloss, gram, pos, fullform, norm_status) VALUES (?, ?, ?, ?, ?, ?, ?)",
            forms,
        )
        conn.execute(
            "INSERT INTO ods_forms (inflected_lower, inflected_raw, headword, homograph, pos, ods_id) VALUES (?, ?, ?, ?, ?, ?)",
            ("bræddeskur", "bræddeskur", "Brædeskur", "", "sb.", "60167778"),
        )
    conn.close()


def test_cor_lemma_preserves_modern_spelling_and_queues_ddo_with_ods_fallback(tmp_path):
    """Modern COR words matched in ods_forms queue modern spelling to DDO with obsolete spelling as fallback_word."""
    datasets_db = tmp_path / "datasets.sqlite3"
    cache_db = tmp_path / "cache.sqlite3"
    _seed_braeddeskur_datasets(datasets_db)

    db = Database(datasets_path=datasets_db, cache_path=cache_db)
    build_id = "test_braeddeskur_queue"
    captured_items = []

    orig_reg = coordinator.register_build

    def capture_and_skip(bid, mw, initial_mode="server", items=None):
        captured_items.extend(items or [])
        orig_reg(bid, mw, initial_mode=initial_mode, items=items)
        coordinator.trigger_skip_remaining(bid)

    coordinator.register_build = capture_and_skip
    try:
        pipeline = Pipeline(db=db, output_dir=tmp_path / "output")
        pipeline.run(
            custom_words=["bræddeskur"],
            full_dictionary=False,
            allow_network=True,
            scrape_mode="bookmarklet",
            build_id=build_id,
        )
    finally:
        coordinator.register_build = orig_reg

    braed_items = [it for it in captured_items if it.get("word") == "bræddeskur"]
    assert len(braed_items) == 1
    assert braed_items[0]["target"] == "ddo"
    assert braed_items[0]["fallback_word"] == "brædeskur"
    assert not any(it.get("word") == "brædeskur" for it in captured_items)


def test_pipeline_server_scrape_resolves_braeddeskur_via_ddo_and_keeps_inflections(tmp_path, monkeypatch):
    """Server scraping tries DDO for modern COR spelling and preserves COR + ODS forms in StarDict."""
    datasets_db = tmp_path / "datasets.sqlite3"
    cache_db = tmp_path / "cache.sqlite3"
    _seed_braeddeskur_datasets(datasets_db)
    db = Database(datasets_path=datasets_db, cache_path=cache_db)

    ddo_html = (
        "<div><b>bræddeskur</b> <i>sb.</i></div>"
        "<div><small><b>MODERNE BETYDNING (DDO)</b></small>"
        "<ol><li>skur opført af brædder</li></ol></div>"
        "<div><small style=\"color:#666;\">Kilde: DDO</small></div>"
    )
    mock_ddo = MagicMock()
    mock_ddo.scrape_ddo.side_effect = lambda w: (
        {
            "headword": "bræddeskur",
            "html_content": ddo_html,
            "synonyms": ["bræddeskur"],
            "definitions": ["skur opført af brædder"],
        }
        if w == "bræddeskur"
        else None
    )
    monkeypatch.setattr("ordpresse.pipeline.DDOScraper", lambda *a, **kw: mock_ddo)

    pipeline = Pipeline(db=db, output_dir=tmp_path / "output")
    res = pipeline.run(
        custom_words=["bræddeskur"],
        full_dictionary=False,
        allow_network=True,
        scrape_mode="server",
        build_id="test_braeddeskur_ddo",
    )

    idx_bytes = res.files["idx"].read_bytes().lower()
    syn_bytes = res.files["syn"].read_bytes().lower()
    assert b"br\xc3\xa6ddeskur" in idx_bytes
    assert b"br\xc3\xa6ddeskuret" in syn_bytes
    assert b"br\xc3\xa6deskur" in syn_bytes
    assert db.get_cached("bræddeskur") is not None


def test_pipeline_server_scrape_falls_back_from_ddo_to_ods_on_miss(tmp_path, monkeypatch):
    """When primary DDO returns None, server scraping falls back to ODS with fallback_word."""
    datasets_db = tmp_path / "datasets.sqlite3"
    cache_db = tmp_path / "cache.sqlite3"
    _seed_braeddeskur_datasets(datasets_db)
    db = Database(datasets_path=datasets_db, cache_path=cache_db)

    ods_html = (
        "<div><b>brædeskur</b> <i>sb.</i></div>"
        "<div><small><b>HISTORISK BETYDNING (ODS / 1700–1950)</b></small>"
        "<ol><li>skur af brædder.</li></ol></div>"
        "<div><small style=\"color:#666;\">Kilde: ODS</small></div>"
    )
    mock_ddo = MagicMock()
    mock_ddo.scrape_ddo.return_value = None
    monkeypatch.setattr("ordpresse.pipeline.DDOScraper", lambda *a, **kw: mock_ddo)

    mock_ods_scraper = MagicMock()
    mock_ods_scraper.fetch_word_definition.side_effect = lambda w, allow_remote=True: (
        {
            "headword": "brædeskur",
            "html_content": ods_html,
            "synonyms": ["brædeskur"],
        }
        if w == "brædeskur"
        else None
    )
    monkeypatch.setattr("ordpresse.scrapers.HistoricalScraper", lambda *a, **kw: mock_ods_scraper)

    pipeline = Pipeline(db=db, output_dir=tmp_path / "output")
    res = pipeline.run(
        custom_words=["bræddeskur"],
        full_dictionary=False,
        allow_network=True,
        scrape_mode="server",
        build_id="test_braeddeskur_ods_fb",
    )

    mock_ddo.scrape_ddo.assert_any_call("bræddeskur")
    mock_ods_scraper.fetch_word_definition.assert_any_call("brædeskur", allow_remote=True)
    idx_bytes = res.files["idx"].read_bytes().lower()
    syn_bytes = res.files["syn"].read_bytes().lower()
    assert b"br\xc3\xa6deskur" in idx_bytes
    assert b"br\xc3\xa6ddeskur" in syn_bytes


@pytest.mark.anyio
async def test_submit_cache_non_final_miss_does_not_blacklist(tmp_path, monkeypatch):
    """Submitting a miss with final=False must not insert into not_found_words until final=True."""
    import ordpresse.web.app
    from ordpresse.web.routers.build import submit_cache
    from ordpresse.web.state import CacheSubmitPayload

    cache_db = tmp_path / "cache.sqlite3"
    datasets_db = tmp_path / "datasets.sqlite3"
    db = Database(datasets_path=datasets_db, cache_path=cache_db)
    monkeypatch.setattr(ordpresse.web.app, "Database", lambda: db)

    empty_html = "<html><body><h1>Intet resultat</h1></body></html>"
    res1 = await submit_cache(
        CacheSubmitPayload(word="bræddeskur", html=empty_html, build_id="test_nf", final=False)
    )
    assert res1["status"] == "ok"
    assert res1["found"] is False
    assert "bræddeskur" not in db.get_not_found_words()

    res2 = await submit_cache(
        CacheSubmitPayload(word="bræddeskur", html=empty_html, build_id="test_nf", final=True)
    )
    assert res2["status"] == "ok"
    assert res2["found"] is False
    assert "bræddeskur" in db.get_not_found_words()


def test_pipeline_skip_queue_picks_up_already_cached_bookmarklet_items(tmp_path):
    """Items submitted to cache.sqlite3 by the bookmarklet before skip-queue must still be included in StarDict."""
    datasets_db = tmp_path / "datasets.sqlite3"
    cache_db = tmp_path / "cache.sqlite3"
    _seed_braeddeskur_datasets(datasets_db)
    db = Database(datasets_path=datasets_db, cache_path=cache_db)

    build_id = "test_skip_pickup"
    orig_reg = coordinator.register_build

    def simulate_bookmarklet_and_skip(bid, mw, initial_mode="server", items=None):
        orig_reg(bid, mw, initial_mode=initial_mode, items=items)
        db.set_cached(
            word="bræddeskur",
            source="ddo",
            headword="bræddeskur",
            html_content=(
                "<div><b>bræddeskur</b> <i>sb.</i></div>"
                "<div><small><b>MODERNE BETYDNING (DDO)</b></small>"
                "<ol><li>skur opført af brædder</li></ol></div>"
                "<div><small style=\"color:#666;\">Kilde: DDO</small></div>"
            ),
            synonyms=["bræddeskur"],
        )
        coordinator.trigger_skip_remaining(bid)

    coordinator.register_build = simulate_bookmarklet_and_skip
    try:
        pipeline = Pipeline(db=db, output_dir=tmp_path / "output")
        res = pipeline.run(
            custom_words=["bræddeskur"],
            full_dictionary=False,
            allow_network=True,
            scrape_mode="bookmarklet",
            build_id=build_id,
        )
    finally:
        coordinator.register_build = orig_reg

    idx_bytes = res.files["idx"].read_bytes().lower()
    assert b"br\xc3\xa6ddeskur" in idx_bytes


@pytest.mark.anyio
async def test_submit_cache_detects_ddo_even_with_ods_navbar_text(tmp_path, monkeypatch):
    """DDO pages contain 'Ordbog over det danske Sprog' in the navbar and must still be cached as DDO."""
    import ordpresse.web.app
    from ordpresse.web.routers.build import submit_cache
    from ordpresse.web.state import CacheSubmitPayload

    cache_db = tmp_path / "cache.sqlite3"
    datasets_db = tmp_path / "datasets.sqlite3"
    db = Database(datasets_path=datasets_db, cache_path=cache_db)
    monkeypatch.setattr(ordpresse.web.app, "Database", lambda: db)

    ddo_html = """
    <html>
      <head>
        <link href="https://ordnet.dk/ddo/ordbog/br%C3%A6ddeskur" rel="canonical"/>
        <meta content="ddo" property="article:section"/>
      </head>
      <body>
        <nav><a href="//ordnet.dk/ods">Ordbog over det danske Sprog</a></nav>
        <div class="artikel">
          <span class="match">bræddeskur</span>
          <span class="tekst">substantiv, intetkøn</span>
          <div id="betydninger"><span class="definition">skur opført af brædder</span></div>
        </div>
      </body>
    </html>
    """
    res = await submit_cache(
        CacheSubmitPayload(word="bræddeskur", html=ddo_html, build_id="test_ddo_nav", final=True)
    )
    assert res["found"] is True
    cached = db.get_cached("bræddeskur")
    assert cached is not None
    assert cached["source"] == "ddo"


def test_parse_ddo_html_ignores_stub_sibling_article():
    """A sibling stub article with 'ingen betydningsangivelse' must not discard a valid main article."""
    from ordpresse.sources.ddo_scraper import parse_ddo_html

    html = """
    <html><body>
      <div class="artikel">
        <span class="match">bedsteforældre</span>
        <span class="tekst">substantiv, pluralis</span>
        <div id="betydninger"><span class="definition">forældre til ens far eller mor</span></div>
      </div>
      <div class="artikel">
        <span class="match">bedsteforælder</span>
        <div class="modern-block-warning">Dette ord har foreløbig ingen betydningsangivelse.</div>
      </div>
    </body></html>
    """
    parsed = parse_ddo_html("bedsteforældre", html)
    assert parsed is not None
    assert parsed["headword"] == "bedsteforældre"
    assert any("forældre til ens far eller mor" in d for d in parsed["definitions"])
