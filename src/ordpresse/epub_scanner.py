"""In-memory EPUB token extractor with soft-hyphen sanitization and line-break rejoining."""

from collections import Counter
import io
import logging
from pathlib import Path, PurePosixPath
from typing import BinaryIO, List, Set, Union
import zipfile
from bs4 import BeautifulSoup

from ordpresse.orthography import extract_word_tokens, sanitize_text

logger = logging.getLogger(__name__)

MAX_ZIP_ENTRIES = 2000
MAX_ENTRY_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024


def _is_safe_member_name(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        return False
    return ".." not in PurePosixPath(name).parts


def _read_bounded_member(zf: zipfile.ZipFile, item: zipfile.ZipInfo, max_bytes: int) -> bytes:
    if item.file_size > max_bytes:
        raise ValueError(f"ZIP-entry '{item.filename}' overstiger maksgrænsen ({max_bytes} bytes).")
    chunks: List[bytes] = []
    total = 0
    with zf.open(item, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"ZIP-entry '{item.filename}' overstiger dekomprimeringsgrænsen ({max_bytes} bytes).")
            chunks.append(chunk)
    return b"".join(chunks)


class EpubScanner:
    """Scans EPUB files, extracting clean Danish word tokens."""

    def __init__(self, count_frequencies: bool = True):
        self.count_frequencies = count_frequencies

    def scan_file_counts(self, epub_source: Union[Path, str, BinaryIO, bytes]) -> Counter:
        """Scan EPUB and return a Counter of lowercased word tokens with frequencies."""
        if isinstance(epub_source, (str, Path)):
            zf = zipfile.ZipFile(str(epub_source), "r")
        elif isinstance(epub_source, bytes):
            zf = zipfile.ZipFile(io.BytesIO(epub_source), "r")
        else:
            zf = zipfile.ZipFile(epub_source, "r")

        tokens_counter: Counter = Counter()

        try:
            infolist = zf.infolist()
            if len(infolist) > MAX_ZIP_ENTRIES:
                raise ValueError(f"EPUB indeholder for mange filer ({len(infolist)} > {MAX_ZIP_ENTRIES}).")

            total_read_bytes = 0
            for item in infolist:
                if item.is_dir() or not _is_safe_member_name(item.filename):
                    continue
                filename = item.filename.lower()
                if filename.startswith("meta-inf/"):
                    continue
                # Process HTML, XHTML, XML content files
                if filename.endswith((".xhtml", ".html", ".htm", ".xml")):
                    content_bytes = _read_bounded_member(zf, item, MAX_ENTRY_BYTES)
                    total_read_bytes += len(content_bytes)
                    if total_read_bytes > MAX_TOTAL_BYTES:
                        raise ValueError("EPUB overstiger maksgrænsen for samlet tekstindhold.")
                    try:
                        # Try decoding utf-8
                        try:
                            html_text = content_bytes.decode("utf-8")
                        except UnicodeDecodeError:
                            html_text = content_bytes.decode("latin-1", errors="replace")

                        # Strip HTML tags
                        soup = BeautifulSoup(html_text, "html.parser")
                        # Remove script/style tags
                        for tag in soup(["script", "style", "head", "title"]):
                            tag.decompose()
                        raw_text = soup.get_text(separator=" ")

                        # Extract tokens using orthography sanitization rules
                        file_tokens = extract_word_tokens(raw_text)
                        tokens_counter.update(file_tokens)
                    except Exception as exc:
                        logger.warning(f"Kunne ikke scanne EPUB-entry '{item.filename}': {exc}")
                        continue
        finally:
            zf.close()

        return tokens_counter

    def scan_file(self, epub_source: Union[Path, str, BinaryIO, bytes]) -> List[str]:
        """Scan EPUB and return unique lowercased word tokens."""
        counts = self.scan_file_counts(epub_source)
        return sorted(counts.keys())


def scan_epub_token_counts(epub_source: Union[Path, str, BinaryIO, bytes]) -> Counter:
    """Helper function to extract token frequency Counter from an EPUB."""
    scanner = EpubScanner()
    return scanner.scan_file_counts(epub_source)


def scan_epub_tokens(epub_source: Union[Path, str, BinaryIO, bytes]) -> List[str]:
    """Helper function to quickly extract unique tokens from an EPUB."""
    scanner = EpubScanner()
    return scanner.scan_file(epub_source)
