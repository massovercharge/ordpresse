import asyncio
import hashlib
import io
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from ordpresse.db import Database
from ordpresse.services.epub_laundry import EpubLaundryService, LaundryOptions
from ordpresse.services.fxl_converter import (
    FxlConvertResult,
    apply_crop_box_to_pdf_page,
    compute_unified_crop_boxes,
    detect_content_bbox_norm,
    extract_spine_pages,
    is_fixed_layout_epub,
    parse_viewport_dimensions,
)
from ordpresse.services.metadata_enrichment import _get_cover_cache_dir
from ordpresse.services.opds_service import (
    generate_opds_feed,
    get_books_dir,
    normalize_author_name,
    normalize_book_title,
)
from ordpresse.web.app import app
from ordpresse.web.auth import create_session_token


def _make_sample_epub(
    *,
    fxl: bool = False,
    ibooks_fxl: bool = False,
    viewport: str = "width=1117, height=1600",
    title: str = "Tordenskjold Test",
    author: str = "Sebastian Klein",
) -> bytes:
    buf = io.BytesIO()
    meta_lines = []
    if fxl:
        meta_lines.append('<meta property="rendition:layout">pre-paginated</meta>')
        meta_lines.append('<meta property="rendition:spread">landscape</meta>')
    if ibooks_fxl:
        meta_lines.append('<meta name="fixed-layout" content="true"/>')

    opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>{title}</dc:title>
    <dc:creator>{author}</dc:creator>
    <dc:language>da</dc:language>
    {"".join(meta_lines)}
  </metadata>
  <manifest>
    <item id="css1" href="styles/position.css" media-type="text/css"/>
    <item id="p1" href="xhtml/page1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="p1"/>
  </spine>
</package>
"""
    css = "body { width: 1117px; height: 1600px; font-size: 24px; color: #111; } .bubble { position: absolute; left: 100px; top: 200px; }\n"
    xhtml = f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
  <title>Side 1</title>
  <meta name="viewport" content="{viewport}"/>
  <link rel="stylesheet" type="text/css" href="../styles/position.css"/>
</head>
<body><div class="bubble"><p>Kanonslag!</p></div></body>
</html>
"""
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/styles/position.css", css)
        zf.writestr("OEBPS/xhtml/page1.xhtml", xhtml)
    return buf.getvalue()


def test_is_fixed_layout_epub_detection():
    assert is_fixed_layout_epub(_make_sample_epub(fxl=True)) is True
    assert is_fixed_layout_epub(_make_sample_epub(ibooks_fxl=True)) is True
    assert is_fixed_layout_epub(_make_sample_epub(fxl=False)) is False
    assert is_fixed_layout_epub(b"") is False
    assert is_fixed_layout_epub(b"not a zip") is False


def test_parse_viewport_dimensions():
    html = b'<head><meta name="viewport" content="width=1117, height=1600"/></head>'
    assert parse_viewport_dimensions(html) == (1117, 1600)
    assert parse_viewport_dimensions(b"<html><body>hi</body></html>") is None


def test_extract_spine_pages_and_zip_slip_guard():
    epub_bytes = _make_sample_epub(fxl=True)
    files_map, spine_paths, dims = extract_spine_pages(epub_bytes)
    assert spine_paths == ["OEBPS/xhtml/page1.xhtml"]
    assert dims == (1117, 1600)
    assert "OEBPS/styles/position.css" in files_map
    assert files_map["OEBPS/styles/position.css"][1] == "text/css"

    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("../evil.txt", b"boom")
    with pytest.raises(ValueError, match="Ugyldig intern EPUB-sti"):
        extract_spine_pages(bad_buf.getvalue())


def test_laundry_preserves_fixed_layout_epub_intact():
    raw_fxl = _make_sample_epub(fxl=True)
    svc = EpubLaundryService(dictionary_service=None)
    result = asyncio.run(svc.process_epub(raw_fxl, LaundryOptions()))

    assert result.is_fixed_layout is True
    assert result.epub_bytes == raw_fxl
    assert result.book_md5 == hashlib.md5(raw_fxl).hexdigest()
    assert result.calibre_polished is False
    assert result.paragraphs_healed == 0


def test_opds_feed_mime_types_for_pdf_and_cbz():
    books = [
        {
            "md5": "a" * 32,
            "title": "Tordenskjold PDF",
            "author": "Sebastian Klein",
            "filename": "Tordenskjold_Sebastian_Klein.pdf",
            "size_bytes": 2_000_000,
            "format": "pdf",
            "downloaded_at": "2026-12-06T12:00:00Z",
        },
        {
            "md5": "b" * 32,
            "title": "Tordenskjold CBZ",
            "author": "Sebastian Klein",
            "filename": "Tordenskjold_Sebastian_Klein.cbz",
            "size_bytes": 3_000_000,
            "format": "cbz",
            "downloaded_at": "2026-12-06T12:00:00Z",
        },
    ]
    feed = generate_opds_feed(books, base_url="http://localhost:8088", api_key="ord_test")
    assert 'type="application/pdf"' in feed
    assert 'type="application/vnd.comicbook+zip"' in feed


def test_books_list_annotates_is_fixed_layout_and_convert_endpoint():
    db = Database()
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)

    fxl_bytes = _make_sample_epub(fxl=True)
    reflow_bytes = _make_sample_epub(fxl=False)
    fxl_md5 = "1" * 32
    reflow_md5 = "2" * 32

    (books_dir / "tordenskjold.epub").write_bytes(fxl_bytes)
    (books_dir / "roman.epub").write_bytes(reflow_bytes)
    db.save_downloaded_book(
        md5=fxl_md5,
        title="Danmarks skurke og helte - Tordenskjold",
        author="Sebastian Klein",
        filename="tordenskjold.epub",
        size_bytes=len(fxl_bytes),
        format="epub",
    )
    db.save_downloaded_book(
        md5=reflow_md5,
        title="Almindelig Roman",
        author="Forfatter",
        filename="roman.epub",
        size_bytes=len(reflow_bytes),
        format="epub",
    )

    cover_dir = _get_cover_cache_dir()
    cover_dir.mkdir(parents=True, exist_ok=True)
    (cover_dir / f"book_{fxl_md5}.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    client = TestClient(app)
    token = create_session_token(db)
    client.cookies.set("ordpresse_session", token)

    list_res = client.get("/api/books")
    assert list_res.status_code == 200
    by_md5 = {b["md5"]: b for b in list_res.json()}
    assert by_md5[fxl_md5]["is_fixed_layout"] is True
    assert by_md5[reflow_md5]["is_fixed_layout"] is False

    fake_pdf = b"%PDF-1.4\n%fake pdf payload\n"
    expected_out_md5 = hashlib.md5(fake_pdf).hexdigest()
    fake_result = FxlConvertResult(
        output_bytes=fake_pdf,
        output_format="pdf",
        page_count=1,
        viewport_width=1117,
        viewport_height=1600,
        processing_ms=120,
    )

    with patch(
        "ordpresse.web.routers.books.fxl_converter.convert_epub",
        new=AsyncMock(return_value=fake_result),
    ) as mock_conv:
        conv_res = client.post(
            f"/api/books/{fxl_md5}/convert",
            json={"output_format": "pdf", "refetch_source": False},
        )

    assert conv_res.status_code == 200
    data = conv_res.json()
    assert data["status"] == "ok"
    assert data["book"]["md5"] == expected_out_md5
    assert data["book"]["format"] == "pdf"
    assert data["book"]["page_count"] == 1
    assert mock_conv.await_count == 1
    assert (books_dir / data["book"]["filename"]).read_bytes() == fake_pdf
    assert (cover_dir / f"book_{expected_out_md5}.jpg").is_file()
    saved = db.get_downloaded_book(expected_out_md5)
    assert saved is not None
    assert saved["format"] == "pdf"

    # OPDS download for converted PDF should serve application/pdf
    dl_res = client.get(f"/opds/download/{expected_out_md5}")
    assert dl_res.status_code == 200
    assert dl_res.headers["content-type"].startswith("application/pdf")


def test_convert_endpoint_with_refetch_source():
    db = Database()
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)

    old_damaged_md5 = "3" * 32
    (books_dir / "damaged.epub").write_bytes(b"PK\x03\x04old-stripped-data")
    db.save_downloaded_book(
        md5=old_damaged_md5,
        title="Skadet FXL Bog",
        author="Forfatter",
        filename="damaged.epub",
        size_bytes=20,
        format="epub",
    )

    intact_fxl = _make_sample_epub(fxl=True)
    fake_cbz = b"PK\x03\x04cbz-bytes"
    fake_result = FxlConvertResult(
        output_bytes=fake_cbz,
        output_format="cbz",
        page_count=1,
        viewport_width=1117,
        viewport_height=1600,
        processing_ms=90,
    )

    from contextlib import asynccontextmanager

    mock_http_resp = MagicMock()
    mock_http_resp.status_code = 200
    mock_http_resp.content = intact_fxl
    mock_http_resp.headers = {"content-length": str(len(intact_fxl))}

    async def _fake_aiter_bytes(chunk_size=65536):
        yield intact_fxl

    mock_http_resp.aiter_bytes = _fake_aiter_bytes

    @asynccontextmanager
    async def _fake_stream(method, url, **kwargs):
        yield mock_http_resp

    mock_client_instance = AsyncMock()
    mock_client_instance.__aenter__.return_value = mock_client_instance
    mock_client_instance.get.return_value = mock_http_resp
    mock_client_instance.stream = _fake_stream

    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))

    with (
        patch(
            "ordpresse.web.routers.books.mirror_prober.resolve_download_ticket",
            new=AsyncMock(return_value={"status": "ok", "download_url": "https://annas-archive.li/dl/123"}),
        ),
        patch("ordpresse.web.routers.books.httpx.AsyncClient", return_value=mock_client_instance),
        patch(
            "ordpresse.web.routers.books.fxl_converter.convert_epub",
            new=AsyncMock(return_value=fake_result),
        ) as mock_conv,
    ):
        res = client.post(
            f"/api/books/{old_damaged_md5}/convert",
            json={"output_format": "cbz", "refetch_source": True},
        )

    assert res.status_code == 200
    assert res.json()["book"]["format"] == "cbz"
    assert res.json()["book"]["refetched_source"] is True
    assert (books_dir / "damaged.epub").read_bytes() == intact_fxl
    assert mock_conv.await_args.args[0] == intact_fxl


def test_normalize_title_and_author_helpers():
    assert normalize_book_title("The_Old_Man_and_the_Sea") == "The Old Man and the Sea"
    assert normalize_book_title("   ") == "Ukendt titel"
    assert normalize_author_name("Klein_Sebastian") == "Klein Sebastian"
    assert normalize_author_name("Lindgren, Astrid") == "Astrid Lindgren"
    assert normalize_author_name("Sebastian Klein (aut)") == "Sebastian Klein"
    assert normalize_author_name("Martin Luther King, Jr.") == "Martin Luther King, Jr."
    assert normalize_author_name("Ukendt") == "Ukendt forfatter"


def test_opds_feed_format_tags_for_duplicates_and_non_epub():
    books = [
        {
            "md5": "a" * 32,
            "title": "Guld og vand",
            "author": "Vilhelm Moberg",
            "filename": "Guld_og_vand_Vilhelm_Moberg.epub",
            "size_bytes": 500_000,
            "format": "epub",
            "downloaded_at": "2026-12-06T12:00:00Z",
        },
        {
            "md5": "b" * 32,
            "title": "Tordenskjold Test",
            "author": "Sebastian Klein",
            "filename": "Tordenskjold_Test_Sebastian_Klein.epub",
            "size_bytes": 20_000_000,
            "format": "epub",
            "downloaded_at": "2026-12-06T12:00:00Z",
        },
        {
            "md5": "c" * 32,
            "title": "Tordenskjold Test",
            "author": "Sebastian Klein",
            "filename": "Tordenskjold_Test_Sebastian_Klein.pdf",
            "size_bytes": 22_000_000,
            "format": "pdf",
            "downloaded_at": "2026-12-06T12:01:00Z",
        },
    ]
    feed = generate_opds_feed(books, base_url="http://localhost:8088", api_key="ord_test")
    assert "<title>Guld og vand</title>" in feed
    assert "<title>[EPUB] Tordenskjold Test</title>" in feed
    assert "<title>[PDF] Tordenskjold Test</title>" in feed


def test_api_normalize_books_renames_epub_and_linked_pdf():
    db = Database()
    books_dir = get_books_dir()
    books_dir.mkdir(parents=True, exist_ok=True)

    epub_bytes = _make_sample_epub(fxl=True, title="Emil fra Lønneberg", author="Lindgren, Astrid")
    epub_md5 = "4" * 32
    pdf_md5 = "5" * 32
    dirty_epub_fn = "emil.fra.loenneberg.e-bogsudgave.epub"
    dirty_pdf_fn = "emil.fra.loenneberg_Lindgren_Astrid.pdf"

    (books_dir / dirty_epub_fn).write_bytes(epub_bytes)
    (books_dir / dirty_pdf_fn).write_bytes(b"%PDF-1.4\n%test\n")

    db.save_downloaded_book(
        md5=epub_md5,
        title="Emil_fra_L_nneberg1._e-bogsudgave",
        author="Lindgren_Astrid",
        filename=dirty_epub_fn,
        size_bytes=len(epub_bytes),
        format="epub",
    )
    db.save_downloaded_book(
        md5=pdf_md5,
        title="Emil_fra_L_nneberg1._e-bogsudgave",
        author="Lindgren_Astrid",
        filename=dirty_pdf_fn,
        size_bytes=16,
        format="pdf",
        download_source=f"fxl_convert:{epub_md5}",
    )

    client = TestClient(app)
    client.cookies.set("ordpresse_session", create_session_token(db))

    res = client.post("/api/books/normalize")
    assert res.status_code == 200
    payload = res.json()
    assert payload["status"] == "ok"
    assert payload["updated"] >= 2
    changed_md5s = {c["md5"] for c in payload["changes"]}
    assert epub_md5 in changed_md5s
    assert pdf_md5 in changed_md5s

    epub_row = db.get_downloaded_book(epub_md5)
    pdf_row = db.get_downloaded_book(pdf_md5)
    assert epub_row["title"] == "Emil fra Lønneberg"
    assert epub_row["author"] == "Astrid Lindgren"
    assert epub_row["filename"] == "Emil_fra_Lønneberg_Astrid_Lindgren.epub"
    assert (books_dir / "Emil_fra_Lønneberg_Astrid_Lindgren.epub").is_file()
    assert not (books_dir / dirty_epub_fn).exists()

    assert pdf_row["title"] == "Emil fra Lønneberg"
    assert pdf_row["author"] == "Astrid Lindgren"
    assert pdf_row["filename"] == "Emil_fra_Lønneberg_Astrid_Lindgren.pdf"
    assert (books_dir / "Emil_fra_Lønneberg_Astrid_Lindgren.pdf").is_file()
    assert not (books_dir / dirty_pdf_fn).exists()

    raw_key, _ = db.create_api_key("Norm OPDS Test")
    opds_res = client.get(f"/opds?api_key={raw_key}")
    assert opds_res.status_code == 200
    assert "<title>[PDF] Emil fra Lønneberg</title>" in opds_res.text
    assert "<title>[EPUB] Emil fra Lønneberg</title>" in opds_res.text


def _png_bytes(width: int, height: int, bg_color: tuple[int, int, int], rect: tuple[int, int, int, int] | None = None, rect_color: tuple[int, int, int] = (20, 20, 20)) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), bg_color)
    if rect is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle(rect, fill=rect_color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_detect_content_bbox_norm():
    # White background with centered dark rectangle
    white_png = _png_bytes(200, 400, (255, 255, 255), rect=(20, 40, 179, 359))
    bbox = detect_content_bbox_norm(white_png)
    assert bbox == pytest.approx((20 / 200, 40 / 400, 180 / 200, 360 / 400), abs=1e-6)

    # Cream/off-white background with dark rectangle
    cream_png = _png_bytes(200, 400, (248, 244, 232), rect=(30, 60, 169, 339))
    cream_bbox = detect_content_bbox_norm(cream_png)
    assert cream_bbox == pytest.approx((30 / 200, 60 / 400, 170 / 200, 340 / 400), abs=1e-6)

    # Full-bleed multi-color image (different colors in corners/quadrants)
    from PIL import Image, ImageDraw

    full_img = Image.new("RGB", (200, 300), (200, 10, 10))
    draw = ImageDraw.Draw(full_img)
    draw.rectangle((100, 0, 199, 149), fill=(10, 200, 10))
    draw.rectangle((0, 150, 99, 299), fill=(10, 10, 200))
    draw.rectangle((100, 150, 199, 299), fill=(220, 220, 10))
    full_buf = io.BytesIO()
    full_img.save(full_buf, format="PNG")
    assert detect_content_bbox_norm(full_buf.getvalue()) == pytest.approx((0.0, 0.0, 1.0, 1.0), abs=1e-6)

    # Blank uniform page
    blank_png = _png_bytes(200, 400, (250, 248, 240))
    assert detect_content_bbox_norm(blank_png) is None


def test_compute_unified_crop_boxes():
    # Cover (full-bleed), body pages, half-empty chapter-end page, blank page
    page_bboxes = [
        (0.0, 0.0, 1.0, 1.0),
        (0.10, 0.12, 0.88, 0.85),
        (0.12, 0.10, 0.90, 0.86),
        (0.11, 0.11, 0.85, 0.42),
        None,
    ]
    page_sizes = [(1000, 1400)] * 5

    boxes = compute_unified_crop_boxes(page_bboxes, page_sizes, padding_ratio=0.015)
    assert boxes[0] is None
    expected = (0.10 - 0.015, 0.10 - 0.015, 0.90 + 0.015, 0.86 + 0.015)
    for b in boxes[1:]:
        assert b == pytest.approx(expected, abs=1e-6)

    # Alternating odd/even gutter margins -> unified box encompasses both shifts
    gutter_boxes = compute_unified_crop_boxes(
        [(0.06, 0.10, 0.84, 0.88), (0.16, 0.10, 0.94, 0.88)],
        [(1000, 1400), (1000, 1400)],
        padding_ratio=0.01,
    )
    assert gutter_boxes[0] == pytest.approx((0.05, 0.09, 0.95, 0.89), abs=1e-6)
    assert gutter_boxes[1] == pytest.approx((0.05, 0.09, 0.95, 0.89), abs=1e-6)

    # Mixed page sizes grouped independently
    mixed_boxes = compute_unified_crop_boxes(
        [(0.10, 0.10, 0.90, 0.80), (0.20, 0.20, 0.80, 0.70)],
        [(1000, 1400), (1200, 1400)],
        padding_ratio=0.01,
    )
    assert mixed_boxes[0] == pytest.approx((0.09, 0.09, 0.91, 0.81), abs=1e-6)
    assert mixed_boxes[1] == pytest.approx((0.19, 0.19, 0.81, 0.71), abs=1e-6)

    # Negligible margins (< 3% savings) -> None
    tiny_margin_boxes = compute_unified_crop_boxes(
        [(0.02, 0.02, 0.98, 0.98)],
        [(1000, 1400)],
        padding_ratio=0.015,
        min_trim_savings=0.03,
    )
    assert tiny_margin_boxes == [None]


def test_apply_crop_box_to_pdf_page_preserves_mediabox_and_flips_y():
    import importlib.util
    import sys
    from types import ModuleType, SimpleNamespace

    if importlib.util.find_spec("pypdf") is not None:
        from pypdf import PdfReader, PdfWriter

        writer = PdfWriter()
        page = writer.add_blank_page(width=750, height=1050)
        apply_crop_box_to_pdf_page(page, (0.1, 0.1, 0.9, 0.8))

        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)

        reader = PdfReader(buf)
        out_page = reader.pages[0]

        assert (
            float(out_page.mediabox.left),
            float(out_page.mediabox.bottom),
            float(out_page.mediabox.right),
            float(out_page.mediabox.top),
        ) == pytest.approx((0.0, 0.0, 750.0, 1050.0), abs=1e-3)

        assert (
            float(out_page.cropbox.left),
            float(out_page.cropbox.bottom),
            float(out_page.cropbox.right),
            float(out_page.cropbox.top),
        ) == pytest.approx((75.0, 210.0, 675.0, 945.0), abs=1e-3)
    else:
        fake_pypdf = ModuleType("pypdf")
        fake_generic = ModuleType("pypdf.generic")
        fake_generic.RectangleObject = lambda coords: tuple(coords)  # type: ignore[attr-defined]
        fake_pypdf.generic = fake_generic  # type: ignore[attr-defined]

        fake_page = SimpleNamespace(
            mediabox=SimpleNamespace(left=0.0, bottom=0.0, width=750.0, height=1050.0),
            cropbox=None,
        )
        with patch.dict(sys.modules, {"pypdf": fake_pypdf, "pypdf.generic": fake_generic}):
            apply_crop_box_to_pdf_page(fake_page, (0.1, 0.1, 0.9, 0.8))

        assert (
            fake_page.mediabox.left,
            fake_page.mediabox.bottom,
            fake_page.mediabox.width,
            fake_page.mediabox.height,
        ) == (0.0, 0.0, 750.0, 1050.0)
        assert fake_page.cropbox == pytest.approx((75.0, 210.0, 675.0, 945.0), abs=1e-3)
