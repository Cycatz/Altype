"""Custom glossaries for AI plugins: YAML dicts, plain .txt word lists, and Rime dicts.

Small files (at most SMALL_DICT_LIMIT entries) are included in full. Larger
files (such as Rime dictionaries) are indexed in memory on load and filtered to
terms that appear in the current text (including close typos like "altyep" ->
"Altype"), so huge dictionaries stay fast and never flood the AI prompt.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

SMALL_DICT_LIMIT = 50
MAX_MATCHED_TERMS = 30
ASCII_WORD = re.compile(r"[a-z0-9]+")


def load_dict(path: Path) -> list[tuple[str, str]]:
    """Loads a YAML glossary (list of terms or term: note mapping) or a plain
    .txt word list (one word per line, like Hunspell personal dictionaries)."""
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".txt":
        seen: set[str] = set()
        entries: list[tuple[str, str]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("personal_ws-"):
                continue
            if line not in seen:
                seen.add(line)
                entries.append((line, ""))
        return entries
    data = yaml.safe_load(text)
    if isinstance(data, list):
        return [(str(x).strip(), "") for x in data if str(x).strip()]
    if isinstance(data, dict):
        return [(str(k).strip(), str(v).strip() if v is not None else "") for k, v in data.items() if str(k).strip()]
    return []


def load_rime_dict(path: Path) -> list[tuple[str, str]]:
    """Loads words from a Rime .dict.yaml or custom_phrase.txt file (first
    tab-separated column after '...' if present)."""
    text = path.read_text(encoding="utf-8")
    m = re.search(r"^\.\.\.\s*$", text, re.M)
    body = text[m.end():] if m else text
    seen: set[str] = set()
    entries: list[tuple[str, str]] = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        word = line.split("\t", 1)[0].strip()
        if word and word not in seen:
            seen.add(word)
            entries.append((word, ""))
    return entries


def _within_edit_distance(a: str, b: str, limit: int) -> bool:
    """True if optimal string alignment (Damerau-Levenshtein) distance <= limit."""
    la, lb = len(a), len(b)
    if abs(la - lb) > limit:
        return False
    prev2: list[int] | None = None
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        curr = [i] + [0] * lb
        row_min = i
        ai = a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == b[j - 1] else 1
            best = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and ai == b[j - 2] and a[i - 2] == b[j - 1]:
                best = min(best, prev2[j - 2] + 1)
            curr[j] = best
            if best < row_min:
                row_min = best
        if row_min > limit:
            return False
        prev2, prev = prev, curr
    return prev[lb] <= limit


class _IndexedDict:
    """In-memory index for one dictionary file."""

    def __init__(self, entries: list[tuple[str, str]]) -> None:
        self.entries = entries
        self.small = len(entries) <= SMALL_DICT_LIMIT
        self._words: dict[str, list[int]] = {}
        self._non_ascii: dict[str, list[int]] = {}
        # Fuzzy buckets for single-token ASCII terms (len >= 4): (len, first) and (len, last).
        self._fuzzy_first: dict[tuple[int, str], list[tuple[str, int]]] = {}
        self._fuzzy_last: dict[tuple[int, str], list[tuple[str, int]]] = {}
        if not self.small:
            for idx, (term, _note) in enumerate(entries):
                tlow = term.lower()
                tokens = ASCII_WORD.findall(tlow)
                if tokens:
                    self._words.setdefault(tokens[0], []).append(idx)
                    if len(tokens) == 1 and len(tlow) >= 4:
                        self._fuzzy_first.setdefault((len(tlow), tlow[0]), []).append((tlow, idx))
                        self._fuzzy_last.setdefault((len(tlow), tlow[-1]), []).append((tlow, idx))
                elif tlow:
                    self._non_ascii.setdefault(tlow[0], []).append(idx)

    def match(self, text: str) -> list[tuple[str, str]]:
        if self.small:
            return self.entries
        lower = text.lower()
        exact_words = list(dict.fromkeys(ASCII_WORD.findall(lower)))
        out: list[tuple[str, str]] = []
        seen_idx: set[int] = set()

        # 1. Exact substring / word matches first.
        candidates: list[int] = []
        cand_seen: set[int] = set()
        for word in exact_words:
            for idx in self._words.get(word, ()):
                if idx not in cand_seen:
                    cand_seen.add(idx)
                    candidates.append(idx)
        for ch in dict.fromkeys(c for c in lower if ord(c) > 127):
            for idx in self._non_ascii.get(ch, ()):
                if idx not in cand_seen:
                    cand_seen.add(idx)
                    candidates.append(idx)
        for idx in candidates:
            term, note = self.entries[idx]
            if term.lower() in lower:
                seen_idx.add(idx)
                out.append((term, note))
                if len(out) >= MAX_MATCHED_TERMS:
                    return out

        # 2. Fuzzy typo matches for ASCII words of length >= 4 (e.g. "altyep" -> "Altype").
        for word in exact_words:
            if len(word) < 4:
                continue
            limit = 1 if len(word) < 7 else 2
            for length in range(max(4, len(word) - limit), len(word) + limit + 1):
                buckets = (
                    self._fuzzy_first.get((length, word[0]), ()),
                    self._fuzzy_last.get((length, word[-1]), ()),
                )
                for bucket in buckets:
                    for tlow, idx in bucket:
                        if idx in seen_idx:
                            continue
                        if _within_edit_distance(word, tlow, limit):
                            seen_idx.add(idx)
                            out.append(self.entries[idx])
                            if len(out) >= MAX_MATCHED_TERMS:
                                return out
        return out


class Glossary:
    """Caches and queries `dict` (YAML or .txt) and `rime_dict` (Rime) files for a plugin."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, Path], tuple[int, _IndexedDict]] = {}

    @staticmethod
    def paths(plugin: Any, key: str) -> list[Path]:
        raw = plugin.settings.get(key)
        if not raw:
            return []
        items = raw if isinstance(raw, list) else [raw]
        return [plugin.path(p) for p in items if str(p).strip()]

    def check(self, plugin: Any) -> list[str]:
        problems: list[str] = []
        for key in ("dict", "rime_dict"):
            for path in self.paths(plugin, key):
                if not path.is_file():
                    problems.append(f"{key}: {path}: file not found")
        return problems

    def _get(self, kind: str, path: Path) -> _IndexedDict | None:
        if not path.is_file():
            return None
        mtime = path.stat().st_mtime_ns
        cache_key = (kind, path)
        cached = self._cache.get(cache_key)
        if cached is None or cached[0] != mtime:
            loader = load_rime_dict if kind == "rime" else load_dict
            cached = (mtime, _IndexedDict(loader(path)))
            self._cache[cache_key] = cached
        return cached[1]

    def prompt_block(self, plugin: Any, subject_text: str) -> str | None:
        sources = [("dict", p) for p in self.paths(plugin, "dict")] + [("rime", p) for p in self.paths(plugin, "rime_dict")]
        lines: list[str] = []
        seen: set[str] = set()
        for kind, path in sources:
            indexed = self._get(kind, path)
            if indexed is None:
                continue
            for term, note in indexed.match(subject_text):
                if term in seen:
                    continue
                seen.add(term)
                lines.append(f"- {term}: {note}" if note else f"- {term}")
        if not lines:
            return None
        return "Keep these exact spellings and terms when they apply:\n" + "\n".join(lines)
