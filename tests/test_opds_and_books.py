import base64
from pathlib import Path
from starlette.testclient import TestClient

from ordpresse.db import Database
from ordpresse.services.opds_service import (
    canonical_filename,
    format_size_human,
    generate_opds_feed,
    get_books_dir,
)
from ordpresse.web.app import app
from ordpresse.web.auth import create_session_token


def test_canonical_filename_formatting():
    # Simple title and author
    assert canonical_filename("Frankenstein", "Mary Shelley") == "Frankenstein_Mary_Shelley.epub"
    # Special characters stripped, whitespace converted to underscores
    assert canonical_filename("Udvandrerne (Del 1)", "Vilhelm Moberg!") == "Udvandrerne_Del_1_Vilhelm_Moberg.epub"
    # Extension handling
    assert canonical_filename("Titel", "Forfatter", ext="pdf") == "Titel_Forfatter.pdf"
    # Long title/author truncated to max limits
    long_title = "A" * 100
    long_author = "B" * 60
    fn = canonical_filename(long_title, long_author)
    assert len(fn) <= 60 + 1 + 40 + 5
    assert fn.endswith(".epub")
    # Empty fallbacks
    assert canonical_filename("", "") == "Book.epub"


def test_create_api_key_with_custom_key():
    with Database() as db:
        raw_key, row = db.create_api_key("Custom Key Device", custom_key="x4pro")
    assert raw_key == "ord_x4pro"
    assert row["key_prefix"] == "ord_x4pr"

    # Test lookup works with custom key
    client = TestClient(app)
    res = client.get(f"/opds?api_key={raw_key}")
    assert res.status_code == 200


def test_format_size_human():
    assert format_size_human(0) == "0 KB"
    assert format_size_human(-10) == "0 KB"
    assert format_size_human(512 * 1024) == "512 KB"
    assert format_size_human(1572864) == "1.5 MB"
    assert format_size_human(10 * 1024 * 1024) == "10.0 MB"


def test_generate_opds_feed_xml():
    books = [
        {
            "md5": "e5e5e721582d86e5b5295b6f78fe4256",
            "title": "Frankenstein & The Modern Prometheus",
            "author": "Mary Shelley <Author>",
            "filename": "Frankenstein_Mary_Shelley.epub",
            "size_bytes": 1048576,
            "format": "epub",
            "downloaded_at": "2026-11-13T20:00:00Z",
        }
    ]
    base_url = "https://ordpresse.seame.click"
    api_key = "ord_testapikey123"

    feed = generate_opds_feed(books, base_url=base_url, api_key=api_key)

    # Check XML root and namespaces
    assert '<?xml version="1.0" encoding="utf-8"?>' in feed
    assert '<feed xmlns="http://www.w3.org/2005/Atom"' in feed
    assert 'xmlns:dc="http://purl.org/dc/terms/"' in feed
    assert 'xmlns:opds="http://opds-spec.org/2010/catalog"' in feed

    # Check feed metadata and self link with api_key
    assert f'<link rel="self" href="https://ordpresse.seame.click/opds?api_key={api_key}"' in feed
    assert f'<link rel="start" href="https://ordpresse.seame.click/opds?api_key={api_key}"' in feed

    # Check entry content
    assert "<title>Frankenstein &amp; The Modern Prometheus</title>" in feed
    assert "<name>Mary Shelley &lt;Author&gt;</name>" in feed
    assert "<id>urn:ordpresse:book:e5e5e721582d86e5b5295b6f78fe4256</id>" in feed
    assert 'rel="http://opds-spec.org/acquisition"' in feed
    assert f'href="https://ordpresse.seame.click/opds/download/e5e5e721582d86e5b5295b6f78fe4256?api_key={api_key}"' in feed
    assert 'type="application/epub+zip"' in feed


def test_db_downloaded_books_crud():
    test_md5 = "11223344556677889900aabbccddeeff"

    with Database() as db:
        # Save
        saved = db.save_downloaded_book(
            md5=test_md5,
            title="Test Bog",
            author="Test Forfatter",
            filename="Test_Bog_Test_Forfatter.epub",
            size_bytes=2048,
            format="epub",
            download_source="mirror_libgen",
        )
        assert saved is not None
        assert saved["md5"] == test_md5

        # Get
        book = db.get_downloaded_book(test_md5)
        assert book is not None
        assert book["title"] == "Test Bog"
        assert book["author"] == "Test Forfatter"
        assert book["filename"] == "Test_Bog_Test_Forfatter.epub"
        assert book["size_bytes"] == 2048

        # List
        all_books = db.list_downloaded_books()
        found = [b for b in all_books if b["md5"] == test_md5]
        assert len(found) == 1

        # Delete
        del_res = db.delete_downloaded_book(test_md5)
        assert del_res is True
        assert db.get_downloaded_book(test_md5) is None


def test_opds_endpoints_authentication():
    client = TestClient(app)
    with Database() as db:
        raw_key, _ = db.create_api_key("OPDS Device Tester")

    # 1. Without credentials -> 401
    res_no_auth = client.get("/opds")
    assert res_no_auth.status_code == 401

    # 2. With query param ?api_key=... -> 200
    res_query = client.get(f"/opds?api_key={raw_key}")
    assert res_query.status_code == 200
    assert "application/atom+xml" in res_query.headers["content-type"]
    assert f"?api_key={raw_key}" in res_query.text

    # 3. With X-API-Key header -> 200
    res_header = client.get("/opds", headers={"X-API-Key": raw_key})
    assert res_header.status_code == 200

    # 4. With HTTP Basic Auth -> 200
    basic_creds = base64.b64encode(f"{raw_key}:".encode("utf-8")).decode("utf-8")
    res_basic = client.get("/opds", headers={"Authorization": f"Basic {basic_creds}"})
    assert res_basic.status_code == 200

    # 5. With admin session cookie -> 200
    session_token = create_session_token()
    session_client = TestClient(app)
    session_client.cookies.set("ordpresse_session", session_token)
    res_session = session_client.get("/opds")
    assert res_session.status_code == 200


def test_opds_book_download_and_api(tmp_path, monkeypatch):
    client = TestClient(app)
    session_client = TestClient(app)
    test_md5 = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    test_filename = "Udvandrerne_Vilhelm_Moberg.epub"
    test_content = b"PK\x03\x04test_epub_binary_payload"

    # Put mock book in storage
    books_dir = get_books_dir()
    test_file = books_dir / test_filename
    test_file.write_bytes(test_content)

    with Database() as db:
        raw_key, _ = db.create_api_key("OPDS Download Book Tester")
        try:
            db.save_downloaded_book(
                md5=test_md5,
                title="Udvandrerne",
                author="Vilhelm Moberg",
                filename=test_filename,
                size_bytes=len(test_content),
                format="epub",
            )

            # 1. Download via /opds/download/{md5} with ?api_key=...
            res_dl = client.get(f"/opds/download/{test_md5}?api_key={raw_key}")
            assert res_dl.status_code == 200
            assert res_dl.content == test_content
            assert res_dl.headers["accept-ranges"] == "bytes"
            assert res_dl.headers["x-md5"] == test_md5
            assert f'filename="{test_filename}"' in res_dl.headers["content-disposition"]

            # 2. Invalid MD5 -> 400
            res_bad_md5 = client.get("/opds/download/invalidmd5", headers={"X-API-Key": raw_key})
            assert res_bad_md5.status_code == 400

            # 3. GET /api/books with session
            session_token = create_session_token()
            session_client.cookies.set("ordpresse_session", session_token)
            res_books = session_client.get("/api/books")
            assert res_books.status_code == 200
            books_list = res_books.json()
            assert any(b["md5"] == test_md5 for b in books_list)

            # 4. DELETE /api/books/{md5} with session
            res_del = session_client.delete(f"/api/books/{test_md5}")
            assert res_del.status_code == 200
            assert not test_file.exists()
            assert db.get_downloaded_book(test_md5) is None

        finally:
            if test_file.exists():
                test_file.unlink(missing_ok=True)


def test_opds_supports_key_query_param_alias():
    """Verify ?key= is accepted alongside ?api_key= for OPDS feed access."""
    with Database() as db:
        raw_key, _ = db.create_api_key("Key Alias Tester")
    client = TestClient(app)

    res = client.get(f"/opds?key={raw_key}")
    assert res.status_code == 200
    assert "application/atom+xml" in res.headers["content-type"]


def test_api_upload_book_with_laundry():
    """Verify POST /api/books/upload receives EPUB, runs Bogvaskeri, and saves canonical book."""
    import sys
    tests_dir = str(Path(__file__).parent)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from test_epub_laundry import create_minimal_test_epub

    client = TestClient(app)
    session_client = TestClient(app)
    session_token = create_session_token()
    session_client.cookies.set("ordpresse_session", session_token)

    sample_html = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>Kapitel 1</title></head>
<body>
  <p>Dette er et afsnit som var knækket</p>
  <p>ved en linjeskift-fejl under scanningen.</p>
</body>
</html>"""
    epub_bytes = create_minimal_test_epub(sample_html)

    # 1. Upload without auth -> 401
    res_unauth = client.post("/api/books/upload", files={"file": ("test_bog.epub", epub_bytes, "application/epub+zip")})
    assert res_unauth.status_code == 401

    # 2. Upload with session
    res = session_client.post(
        "/api/books/upload",
        files={"file": ("test_bog.epub", epub_bytes, "application/epub+zip")},
        data={"wash": "true"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert "book" in data
    book = data["book"]
    assert book["washed"] is True
    assert book["title"] == "Test Bog"
    assert book["author"] == "Ukendt forfatter"
    assert book["filename"].endswith(".epub")

    md5 = book["md5"]
    books_dir = get_books_dir()
    saved_file = books_dir / book["filename"]
    assert saved_file.exists()

    with Database() as db:
        try:
            # Verify book is registered in db
            db_book = db.get_downloaded_book(md5)
            assert db_book is not None
            assert db_book["title"] == "Test Bog"

            # Verify OPDS download endpoint delivers the saved file
            raw_key, _ = db.create_api_key("Upload Tester Key")
            res_dl = client.get(f"/opds/download/{md5}?api_key={raw_key}")
            assert res_dl.status_code == 200
            assert len(res_dl.content) == book["size_bytes"]
        finally:
            saved_file.unlink(missing_ok=True)
            db.delete_downloaded_book(md5)


def _build_test_epub_with_optional_cover(*, cover_mode: str = "none", isbn: str = "") -> bytes:
    import io
    import zipfile
    from PIL import Image

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        meta_cover_tag = '<meta name="cover" content="cover-img"/>' if cover_mode == "meta" else ""
        props_attr = ' properties="cover-image"' if cover_mode == "epub3" else ""
        cover_item = (
            f'<item id="cover-img" href="images/cover.png" media-type="image/png"{props_attr}/>'
            if cover_mode != "none"
            else ""
        )
        isbn_tag = f'<dc:identifier id="isbn">{isbn}</dc:identifier>' if isbn else ""
        opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Cover Test Bog</dc:title>"
            "<dc:creator>Test Forfatter</dc:creator>"
            f"{isbn_tag}{meta_cover_tag}"
            "</metadata>"
            f"<manifest>{cover_item}</manifest>"
            "<spine/>"
            "</package>"
        )
        zf.writestr("OEBPS/content.opf", opf)
        if cover_mode != "none":
            img_buf = io.BytesIO()
            Image.new("RGB", (120, 180), (30, 90, 160)).save(img_buf, format="PNG")
            zf.writestr("OEBPS/images/cover.png", img_buf.getvalue())
    return buf.getvalue()


def test_extract_epub_cover_bytes_supports_epub2_and_epub3():
    from ordpresse.web.routers.books import extract_epub_cover_bytes

    epub_meta = _build_test_epub_with_optional_cover(cover_mode="meta")
    raw_meta = extract_epub_cover_bytes(epub_meta)
    assert raw_meta is not None and raw_meta.startswith(b"\x89PNG")

    epub_v3 = _build_test_epub_with_optional_cover(cover_mode="epub3")
    raw_v3 = extract_epub_cover_bytes(epub_v3)
    assert raw_v3 is not None and raw_v3.startswith(b"\x89PNG")

    epub_none = _build_test_epub_with_optional_cover(cover_mode="none")
    assert extract_epub_cover_bytes(epub_none) is None


def test_api_book_cover_embedded_and_isbn_fallback_and_cleanup(monkeypatch):
    import hashlib
    import io
    import httpx
    from PIL import Image
    from ordpresse.services.metadata_enrichment import _get_cover_cache_dir

    client = TestClient(app)
    session_token = create_session_token()
    client.cookies.set("ordpresse_session", session_token)
    books_dir = get_books_dir()

    with Database() as db:
        # 1. Archived EPUB with embedded cover -> 0 external HTTP calls
        epub_embedded = _build_test_epub_with_optional_cover(cover_mode="epub3")
        md5_emb = hashlib.md5(epub_embedded).hexdigest().lower()
        fn_emb = f"embedded_{md5_emb[:8]}.epub"
        (books_dir / fn_emb).write_bytes(epub_embedded)
        db.save_downloaded_book(
            md5=md5_emb,
            title="Embedded Cover Book",
            author="Forfatter A",
            filename=fn_emb,
            size_bytes=len(epub_embedded),
        )

        ext_calls: list[str] = []

        async def fail_if_called_get(self, url: str, **kwargs):
            ext_calls.append(url)
            return httpx.Response(404)

        monkeypatch.setattr(httpx.AsyncClient, "get", fail_if_called_get)

        res_emb = client.get(f"/api/books/{md5_emb}/cover")
        assert res_emb.status_code == 200
        assert res_emb.headers["content-type"] == "image/jpeg"
        assert res_emb.content[:3] == b"\xff\xd8\xff"
        assert ext_calls == []
        assert (_get_cover_cache_dir() / f"book_{md5_emb}.jpg").is_file()

        # Deleting the book also cleans up cached cover file
        res_del = client.delete(f"/api/books/{md5_emb}")
        assert res_del.status_code == 200
        assert not (_get_cover_cache_dir() / f"book_{md5_emb}.jpg").exists()

        # 2. Archived EPUB without embedded cover -> falls back to OPF ISBN via Open Library
        epub_no_cov = _build_test_epub_with_optional_cover(cover_mode="none", isbn="9780451524935")
        md5_isbn = hashlib.md5(epub_no_cov).hexdigest().lower()
        fn_isbn = f"nocov_{md5_isbn[:8]}.epub"
        (books_dir / fn_isbn).write_bytes(epub_no_cov)
        db.save_downloaded_book(
            md5=md5_isbn,
            title="ISBN Fallback Book",
            author="Forfatter B",
            filename=fn_isbn,
            size_bytes=len(epub_no_cov),
        )

        # Clear ISBN disk cache file if present from earlier tests so mock_get is exercised
        (_get_cover_cache_dir() / "9780451524935.jpg").unlink(missing_ok=True)
        (_get_cover_cache_dir() / f"book_{md5_isbn}.jpg").unlink(missing_ok=True)

        fallback_png_buf = io.BytesIO()
        Image.new("RGB", (100, 150), (150, 40, 40)).save(fallback_png_buf, format="PNG")
        fallback_png = fallback_png_buf.getvalue()

        async def mock_ol_get(self, url: str, **kwargs):
            if "covers.openlibrary.org/b/isbn/9780451524935-L.jpg" in url:
                return httpx.Response(200, content=fallback_png)
            return httpx.Response(404)

        monkeypatch.setattr(httpx.AsyncClient, "get", mock_ol_get)

        try:
            res_isbn = client.get(f"/api/books/{md5_isbn}/cover")
            assert res_isbn.status_code == 200
            assert res_isbn.headers["content-type"] == "image/jpeg"
            assert res_isbn.content[:3] == b"\xff\xd8\xff"
        finally:
            (books_dir / fn_isbn).unlink(missing_ok=True)
            (_get_cover_cache_dir() / "9780451524935.jpg").unlink(missing_ok=True)
            (_get_cover_cache_dir() / f"book_{md5_isbn}.jpg").unlink(missing_ok=True)
            db.delete_downloaded_book(md5_isbn)


def _seed_large_opds_archive(db: Database, count: int = 30) -> list[str]:
    md5s: list[str] = []
    titles = [
        ("Zorro", "Isabel Allende", "epub"),
        ("Æbleskiver i Julen", "Børge Hansen", "epub"),
        ("Øst for Paradis", "John Steinbeck", "pdf"),
        ("Årets Gang", "Børge Hansen", "epub"),
        ("Aladdin", "Adam Oehlenschläger", "epub"),
        ("Brødrene Løvehjerte", "Astrid Lindgren", "epub"),
    ]
    for idx in range(count):
        if idx < len(titles):
            t, a, fmt = titles[idx]
        else:
            t, a, fmt = (f"Bog {idx:02d}", f"Forfatter {idx % 5}", "pdf" if idx % 7 == 0 else "epub")
        md5 = f"{idx + 1:032x}"
        db.save_downloaded_book(
            md5=md5,
            title=t,
            author=a,
            filename=f"book_{idx:02d}.{fmt}",
            size_bytes=1024 * (100 + idx),
            format=fmt,
        )
        md5s.append(md5)
    return md5s


def test_opds_root_navigation_and_recent_cap():
    import xml.etree.ElementTree as ET

    client = TestClient(app)
    with Database() as db:
        raw_key, _ = db.create_api_key("OPDS Root Nav Tester")
        md5s = _seed_large_opds_archive(db, 30)
        db.upsert_reading_progress(
            partial_md5=md5s[0],
            title="Zorro",
            author="Isabel Allende",
            percentage=42.0,
        )

        try:
            res = client.get(f"/opds?api_key={raw_key}")
            assert res.status_code == 200
            root = ET.fromstring(res.text)
            ns = {"atom": "http://www.w3.org/2005/Atom"}

            # Must expose both inline {searchTerms} template and OpenSearch XML link
            search_links = [
                lnk for lnk in root.findall("atom:link", ns)
                if lnk.attrib.get("rel") == "search"
            ]
            assert any(
                lnk.attrib.get("type") == "application/atom+xml"
                and "{searchTerms}" in lnk.attrib.get("href", "")
                and f"api_key={raw_key}" in lnk.attrib.get("href", "")
                for lnk in search_links
            )
            assert any(
                lnk.attrib.get("type") == "application/opensearchdescription+xml"
                and "/opds/opensearch.xml" in lnk.attrib.get("href", "")
                for lnk in search_links
            )

            entries = root.findall("atom:entry", ns)
            nav_titles = [
                e.findtext("atom:title", default="", namespaces=ns)
                for e in entries
                if any(l.attrib.get("rel") == "subsection" for l in e.findall("atom:link", ns))
            ]
            acq_entries = [
                e for e in entries
                if any(l.attrib.get("rel") == "http://opds-spec.org/acquisition" for l in e.findall("atom:link", ns))
            ]

            assert any("Fortsæt læsning" in t for t in nav_titles)
            assert any("Senest tilføjet (30)" in t for t in nav_titles)
            assert any("Alle bøger A-Å (30)" in t for t in nav_titles)
            assert any("Efter forfatter" in t for t in nav_titles)
            assert any("Efter forbogstav" in t for t in nav_titles)
            assert any("Efter format" in t for t in nav_titles)
            assert any("Læs Senere" in t for t in nav_titles)
            # Root feed caps inline recent books at 5 rather than dumping all 30
            assert len(acq_entries) == 5
        finally:
            for m in md5s:
                db.delete_downloaded_book(m)


def test_opds_pagination_and_danish_alphabetical_sorting():
    import xml.etree.ElementTree as ET

    client = TestClient(app)
    with Database() as db:
        raw_key, _ = db.create_api_key("OPDS Page Tester")
        md5s = _seed_large_opds_archive(db, 30)

        try:
            r1 = client.get(f"/opds/all?page=1&per_page=10&api_key={raw_key}")
            assert r1.status_code == 200
            root1 = ET.fromstring(r1.text)
            ns = {
                "atom": "http://www.w3.org/2005/Atom",
                "os": "http://a9.com/-/spec/opensearch/1.1/",
            }
            assert root1.findtext("os:totalResults", namespaces=ns) == "30"
            assert root1.findtext("os:itemsPerPage", namespaces=ns) == "10"
            links1 = {l.attrib.get("rel"): l.attrib.get("href", "") for l in root1.findall("atom:link", ns)}
            assert "next" in links1 and "page=2" in links1["next"]
            assert "previous" not in links1

            titles1 = [e.findtext("atom:title", default="", namespaces=ns) for e in root1.findall("atom:entry", ns)]
            assert len(titles1) == 10

            r3 = client.get(f"/opds/all?page=3&per_page=10&api_key={raw_key}")
            assert r3.status_code == 200
            root3 = ET.fromstring(r3.text)
            links3 = {l.attrib.get("rel"): l.attrib.get("href", "") for l in root3.findall("atom:link", ns)}
            assert "previous" in links3 and "page=2" in links3["previous"]
            assert "next" not in links3
            titles3 = [e.findtext("atom:title", default="", namespaces=ns) for e in root3.findall("atom:entry", ns)]
            assert len(titles3) == 10
            assert set(titles1).isdisjoint(set(titles3))

            # Verify Danish alphabetical ordering: Zorro < Æbleskiver < Øst for Paradis < Årets Gang
            r_all = client.get(f"/opds/all?page=1&per_page=100&api_key={raw_key}")
            all_titles = [
                e.findtext("atom:title", default="", namespaces=ns).replace("[PDF] ", "")
                for e in ET.fromstring(r_all.text).findall("atom:entry", ns)
            ]
            idx_z = all_titles.index("Zorro")
            idx_ae = all_titles.index("Æbleskiver i Julen")
            idx_oe = all_titles.index("Øst for Paradis")
            idx_aa = all_titles.index("Årets Gang")
            assert idx_z < idx_ae < idx_oe < idx_aa
        finally:
            for m in md5s:
                db.delete_downloaded_book(m)


def test_opds_search_and_opensearch_xml():
    import xml.etree.ElementTree as ET

    client = TestClient(app)
    with Database() as db:
        raw_key, _ = db.create_api_key("OPDS Search Tester")
        md5s = _seed_large_opds_archive(db, 10)

        try:
            os_res = client.get(f"/opds/opensearch.xml?api_key={raw_key}")
            assert os_res.status_code == 200
            assert "opensearchdescription+xml" in os_res.headers["content-type"]
            os_root = ET.fromstring(os_res.text)
            url_el = os_root.find("{http://a9.com/-/spec/opensearch/1.1/}Url")
            assert url_el is not None
            tmpl = url_el.attrib.get("template", "")
            assert "{searchTerms}" in tmpl
            assert f"api_key={raw_key}" in tmpl

            s_res = client.get(f"/opds/search?q=l%C3%B8vehjerte&api_key={raw_key}")
            assert s_res.status_code == 200
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            entries = ET.fromstring(s_res.text).findall("atom:entry", ns)
            assert len(entries) == 1
            assert entries[0].findtext("atom:title", default="", namespaces=ns) == "Brødrene Løvehjerte"
        finally:
            for m in md5s:
                db.delete_downloaded_book(m)


def test_opds_browse_by_author_letter_format_and_reading():
    from urllib.parse import quote
    import xml.etree.ElementTree as ET

    client = TestClient(app)
    with Database() as db:
        raw_key, _ = db.create_api_key("OPDS Browse Tester")
        md5s = _seed_large_opds_archive(db, 12)
        db.upsert_reading_progress(
            partial_md5=md5s[0],
            title="Zorro",
            author="Isabel Allende",
            percentage=64.0,
        )
        ns = {"atom": "http://www.w3.org/2005/Atom"}

        try:
            # Authors feed -> specific author
            r_authors = client.get(f"/opds/authors?api_key={raw_key}")
            assert r_authors.status_code == 200
            author_titles = [e.findtext("atom:title", default="", namespaces=ns) for e in ET.fromstring(r_authors.text).findall("atom:entry", ns)]
            assert any("Børge Hansen (2 bøger)" in t for t in author_titles)

            r_by_author = client.get(f"/opds/author?name={quote('Børge Hansen')}&api_key={raw_key}")
            assert r_by_author.status_code == 200
            b_titles = [e.findtext("atom:title", default="", namespaces=ns) for e in ET.fromstring(r_by_author.text).findall("atom:entry", ns)]
            assert b_titles == ["Æbleskiver i Julen", "Årets Gang"]

            # Letters feed -> Å
            r_letters = client.get(f"/opds/letters?api_key={raw_key}")
            assert r_letters.status_code == 200
            l_titles = [e.findtext("atom:title", default="", namespaces=ns) for e in ET.fromstring(r_letters.text).findall("atom:entry", ns)]
            assert any(t.startswith("Å (1 bog)") for t in l_titles)

            r_aa = client.get(f"/opds/letter/{quote('Å')}&api_key={raw_key}".replace("&api_key", "?api_key"))
            assert r_aa.status_code == 200
            aa_entries = ET.fromstring(r_aa.text).findall("atom:entry", ns)
            assert len(aa_entries) == 1
            assert aa_entries[0].findtext("atom:title", default="", namespaces=ns) == "Årets Gang"

            # Formats feed -> pdf
            r_fmts = client.get(f"/opds/formats?api_key={raw_key}")
            assert r_fmts.status_code == 200
            f_titles = [e.findtext("atom:title", default="", namespaces=ns) for e in ET.fromstring(r_fmts.text).findall("atom:entry", ns)]
            assert any("PDF (" in t for t in f_titles)

            r_pdf = client.get(f"/opds/format/pdf?api_key={raw_key}")
            assert r_pdf.status_code == 200
            pdf_entries = ET.fromstring(r_pdf.text).findall("atom:entry", ns)
            assert len(pdf_entries) >= 1
            assert all("[PDF]" in e.findtext("atom:title", default="", namespaces=ns) for e in pdf_entries)

            # Reading feed shows progress percentage
            r_reading = client.get(f"/opds/reading?api_key={raw_key}")
            assert r_reading.status_code == 200
            read_entries = ET.fromstring(r_reading.text).findall("atom:entry", ns)
            assert len(read_entries) == 1
            assert "64 % læst" in read_entries[0].findtext("atom:summary", default="", namespaces=ns)
        finally:
            for m in md5s:
                db.delete_downloaded_book(m)


def test_opds_cover_endpoint():
    import hashlib
    import xml.etree.ElementTree as ET
    from ordpresse.services.metadata_enrichment import _get_cover_cache_dir

    client = TestClient(app)
    books_dir = get_books_dir()

    epub_bytes = _build_test_epub_with_optional_cover(cover_mode="epub3")
    md5 = hashlib.md5(epub_bytes).hexdigest().lower()
    fn = f"opdscov_{md5[:8]}.epub"
    (books_dir / fn).write_bytes(epub_bytes)

    with Database() as db:
        raw_key, _ = db.create_api_key("OPDS Cover Tester")
        db.save_downloaded_book(
            md5=md5,
            title="OPDS Cover Bog",
            author="Forfatter",
            filename=fn,
            size_bytes=len(epub_bytes),
        )

        try:
            # Recent feed exposes thumbnail link pointing to /opds/cover/{md5}
            r_feed = client.get(f"/opds/recent?api_key={raw_key}")
            assert r_feed.status_code == 200
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            root = ET.fromstring(r_feed.text)
            links = [
                l.attrib.get("href", "")
                for e in root.findall("atom:entry", ns)
                for l in e.findall("atom:link", ns)
                if l.attrib.get("rel") == "http://opds-spec.org/image/thumbnail"
            ]
            assert any(f"/opds/cover/{md5}?api_key={raw_key}" in h for h in links)

            # Cover endpoint serves JPEG
            r_cov = client.get(f"/opds/cover/{md5}?api_key={raw_key}")
            assert r_cov.status_code == 200
            assert r_cov.headers["content-type"] == "image/jpeg"
            assert r_cov.content[:3] == b"\xff\xd8\xff"

            # Unauthenticated request rejected
            assert client.get(f"/opds/cover/{md5}").status_code == 401
        finally:
            (books_dir / fn).unlink(missing_ok=True)
            (_get_cover_cache_dir() / f"book_{md5}.jpg").unlink(missing_ok=True)
            db.delete_downloaded_book(md5)


