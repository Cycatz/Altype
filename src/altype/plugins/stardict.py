"""Read StarDict dictionaries (.ifo, .idx, .dict) without loading them.

The .idx holds entries sorted the StarDict way (ASCII case ignored, then
bytes): headword, NUL, then the offset and size of its text in .dict, as
two big-endian 32-bit numbers. Lookup is a binary search over a table of
where each entry starts, built once.
"""

from __future__ import annotations

import mmap
import re
import struct
from array import array
from pathlib import Path

ENTRY = re.compile(rb"[^\0]*\0.{8}", re.S)
TAG = re.compile(r"<[^>]+>")


class StarDictError(Exception):
    pass


class StarDict:
    def __init__(self, base: str | Path) -> None:
        """`base` is the path without an extension: ~/dict/cedict/cedict."""
        base = Path(base).expanduser()
        if base.suffix in (".ifo", ".idx", ".dict"):
            base = base.with_suffix("")
        self.base = base
        self.info = self._read_ifo(base.with_suffix(".ifo"))
        self.name = self.info.get("bookname", base.name)
        self.types = self.info.get("sametypesequence", "")
        if self.info.get("idxoffsetbits", "32") != "32":
            raise StarDictError(f"{base.name}: 64-bit offsets are not supported")
        dict_path = base.with_suffix(".dict")
        if not dict_path.exists():
            if base.with_suffix(".dict.dz").exists():
                raise StarDictError(f"{base.name}: unpack .dict.dz first (gunzip -S .dz)")
            raise StarDictError(f"{dict_path}: file not found")
        # mmap keeps its own handle, so the files can close at once.
        with open(base.with_suffix(".idx"), "rb") as f:
            self._idx = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        with open(dict_path, "rb") as f:
            self._dict = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        self._starts = array("I", (m.start() for m in ENTRY.finditer(self._idx)))

    @staticmethod
    def _read_ifo(path: Path) -> dict[str, str]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            raise StarDictError(f"{path}: file not found") from None
        if not lines or not lines[0].startswith("StarDict's dict ifo file"):
            raise StarDictError(f"{path}: not a StarDict .ifo file")
        return dict(line.split("=", 1) for line in lines[1:] if "=" in line)

    def __len__(self) -> int:
        return len(self._starts)

    def _word_at(self, i: int) -> bytes:
        start = self._starts[i]
        return self._idx[start : self._idx.find(b"\0", start)]

    @staticmethod
    def _key(word: bytes) -> tuple[bytes, bytes]:
        return word.lower(), word  # bytes.lower() changes ASCII only, as StarDict does

    def lookup(self, word: str) -> list[str]:
        """The texts of every entry whose headword is exactly `word`."""
        raw = word.encode("utf-8")
        want = self._key(raw)
        lo, hi = 0, len(self._starts)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._key(self._word_at(mid)) < want:
                lo = mid + 1
            else:
                hi = mid
        out = []
        i = lo
        # Entries that differ only in ASCII case sit together: check them all.
        while i < len(self._starts) and self._word_at(i).lower() == raw.lower():
            if self._word_at(i) == raw:
                start = self._starts[i] + len(raw) + 1
                offset, size = struct.unpack(">II", self._idx[start : start + 8])
                out.append(self._text(self._dict[offset : offset + size]))
            i += 1
        return out

    def _text(self, data: bytes) -> str:
        """An entry's text. With sametypesequence, the data is the fields
        without type marks; only text fields are kept, HTML tags removed."""
        if len(self.types) == 1:
            fields = [(self.types, data)]
        else:
            fields = []
            types = self.types
            pos = 0
            n = 0
            while pos < len(data):
                if types:
                    if n >= len(types):
                        break
                    kind = types[n]
                else:
                    kind = chr(data[pos])
                    pos += 1
                last = bool(types) and n == len(types) - 1
                if kind.islower():
                    end = len(data) if last else data.find(b"\0", pos)
                    end = len(data) if end < 0 else end
                    fields.append((kind, data[pos:end]))
                    pos = end + 1
                else:
                    if last:
                        size = len(data) - pos
                    else:
                        size = struct.unpack(">I", data[pos : pos + 4])[0]
                        pos += 4
                    pos += size
                n += 1
        texts = []
        for kind, raw in fields:
            if kind in "mtylkwhgx":
                text = raw.decode("utf-8", "replace")
                if kind in "hgx":
                    text = TAG.sub("", text.replace("<br>", "\n").replace("<br/>", "\n"))
                texts.append(text.strip())
        return "\n".join(t for t in texts if t)

    def close(self) -> None:
        self._idx.close()
        self._dict.close()
