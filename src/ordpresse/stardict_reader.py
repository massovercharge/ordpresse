"""StarDict binary search reader implementing GLib g_ascii_strcasecmp sorting law.

Provides pure-Python binary search over .idx and .syn files for KOReader compatibility.
"""

from pathlib import Path
import struct
from typing import Dict, List, Optional, Tuple


def stardict_sort_key(word: str) -> Tuple[bytes, bytes]:
    """GLib g_ascii_strcasecmp sorting law for StarDict binary search (.idx & .syn).
    
    KOReader and sdcv sort by GLib's g_ascii_strcasecmp, which ONLY lowercases
    ASCII bytes 0x41..0x5A ('A'-'Z') and treats non-ASCII bytes (UTF-8 >= 0x80,
    such as Danish 'Æ', 'Ø', 'Å') as raw unsigned bytes.
    Python's bytes.lower() implements exact ASCII-only case folding byte-for-byte!
    """
    raw_bytes = word.encode("utf-8")
    return (raw_bytes.lower(), raw_bytes)


class StarDictReader:
    """Binary search reader for StarDict v2.4.2 files to verify exact lookup offsets."""

    def __init__(self, ifo_path: Path | str):
        self.ifo_path = Path(ifo_path)
        stem = self.ifo_path.stem
        self.idx_path = self.ifo_path.with_name(f"{stem}.idx")
        self.syn_path = self.ifo_path.with_name(f"{stem}.syn")
        self.dict_dz_path = self.ifo_path.with_name(f"{stem}.dict.dz")
        self.dict_raw_path = self.ifo_path.with_name(f"{stem}.dict")

        if not self.idx_path.exists():
            raise FileNotFoundError(f"Missing {self.idx_path}")

        # Parse .ifo metadata
        self.metadata: Dict[str, str] = {}
        for line in self.ifo_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                self.metadata[k.strip()] = v.strip()

        self.wordcount = int(self.metadata.get("wordcount", 0))
        self.synwordcount = int(self.metadata.get("synwordcount", 0))

        # Load .idx entries into an indexed table of records: (headword, offset, size)
        idx_bytes = self.idx_path.read_bytes()
        self.idx_entries: List[Tuple[str, int, int]] = []
        pos = 0
        total_idx_len = len(idx_bytes)
        while pos < total_idx_len:
            null_pos = idx_bytes.find(b"\x00", pos)
            if null_pos == -1 or null_pos + 9 > total_idx_len:
                break
            word = idx_bytes[pos:null_pos].decode("utf-8", errors="replace")
            offset, size = struct.unpack(">II", idx_bytes[null_pos + 1 : null_pos + 9])
            self.idx_entries.append((word, offset, size))
            pos = null_pos + 9

        # Load .syn entries if present: (synonym, entry_index)
        self.syn_entries: List[Tuple[str, int]] = []
        if self.syn_path.exists():
            syn_bytes = self.syn_path.read_bytes()
            pos = 0
            total_syn_len = len(syn_bytes)
            while pos < total_syn_len:
                null_pos = syn_bytes.find(b"\x00", pos)
                if null_pos == -1 or null_pos + 5 > total_syn_len:
                    break
                syn_word = syn_bytes[pos:null_pos].decode("utf-8", errors="replace")
                entry_idx = struct.unpack(">I", syn_bytes[null_pos + 1 : null_pos + 5])[0]
                self.syn_entries.append((syn_word, entry_idx))
                pos = null_pos + 5

        # Load .dict or decompressed .dict.dz payload
        if self.dict_raw_path.exists():
            self._dict_bytes = self.dict_raw_path.read_bytes()
        elif self.dict_dz_path.exists():
            import gzip
            self._dict_bytes = gzip.decompress(self.dict_dz_path.read_bytes())
        else:
            self._dict_bytes = b""

    def _decode_dict_slice(self, offset: int, size: int) -> Optional[str]:
        if offset < 0 or size < 0 or (offset + size) > len(self._dict_bytes):
            return None
        return self._dict_bytes[offset : offset + size].decode("utf-8", errors="replace")

    def binary_search_idx(self, query: str) -> Optional[Tuple[str, int, int]]:
        """Binary search .idx entries using GLib g_ascii_strcasecmp primary sort key."""
        target_fold = query.encode("utf-8").lower()
        low = 0
        high = len(self.idx_entries) - 1

        while low <= high:
            mid = (low + high) // 2
            word, offset, size = self.idx_entries[mid]
            mid_fold = word.encode("utf-8").lower()

            if mid_fold == target_fold:
                return (word, offset, size)
            elif mid_fold < target_fold:
                low = mid + 1
            else:
                high = mid - 1

        return None

    def binary_search_syn_all(self, query: str) -> List[int]:
        """Return all matching .syn entry indices using GLib g_ascii_strcasecmp primary sort key."""
        target_fold = query.encode("utf-8").lower()
        low = 0
        high = len(self.syn_entries) - 1
        found_idx: Optional[int] = None

        while low <= high:
            mid = (low + high) // 2
            syn_word, _entry_idx = self.syn_entries[mid]
            mid_fold = syn_word.encode("utf-8").lower()

            if mid_fold == target_fold:
                found_idx = mid
                break
            elif mid_fold < target_fold:
                low = mid + 1
            else:
                high = mid - 1

        if found_idx is None:
            return []

        matches: List[int] = []
        i = found_idx
        while i >= 0 and self.syn_entries[i][0].encode("utf-8").lower() == target_fold:
            i -= 1
        i += 1
        while i < len(self.syn_entries) and self.syn_entries[i][0].encode("utf-8").lower() == target_fold:
            matches.append(self.syn_entries[i][1])
            i += 1
        return matches

    def binary_search_syn(self, query: str) -> Optional[int]:
        """Binary search .syn entries using GLib g_ascii_strcasecmp sort key."""
        matches = self.binary_search_syn_all(query)
        return matches[0] if matches else None

    def lookup_entry(self, query: str) -> Optional[Tuple[str, str]]:
        """Look up word in .idx, or fall back to .syn, returning (headword, html_definition)."""
        q = query.strip()
        if not q:
            return None

        # 1. Direct .idx lookup
        res = self.binary_search_idx(q)
        if res:
            hw, offset, size = res
            text = self._decode_dict_slice(offset, size)
            if text is not None:
                return (hw, text)

        # 2. Case-folded .idx lookup (lowercase)
        if q != q.lower():
            res_lower = self.binary_search_idx(q.lower())
            if res_lower:
                hw, offset, size = res_lower
                text = self._decode_dict_slice(offset, size)
                if text is not None:
                    return (hw, text)

        # 3. Direct .syn lookup
        entry_idx = self.binary_search_syn(q)
        if entry_idx is not None and 0 <= entry_idx < len(self.idx_entries):
            hw, offset, size = self.idx_entries[entry_idx]
            text = self._decode_dict_slice(offset, size)
            if text is not None:
                return (hw, text)

        # 4. Case-folded .syn lookup (lowercase)
        if q != q.lower():
            entry_idx_lower = self.binary_search_syn(q.lower())
            if entry_idx_lower is not None and 0 <= entry_idx_lower < len(self.idx_entries):
                hw, offset, size = self.idx_entries[entry_idx_lower]
                text = self._decode_dict_slice(offset, size)
                if text is not None:
                    return (hw, text)

        return None

    def lookup(self, query: str) -> Optional[str]:
        """Look up word in .idx, or fall back to .syn, returning HTML definition."""
        entry = self.lookup_entry(query)
        return entry[1] if entry else None
