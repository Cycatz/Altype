"""The dictionary plugin: look up the words before the cursor in StarDict
books, at once and without the AI.

    open:
      dictionary: [Alt+period]
    plugins:
      dictionary: dictionary.yaml

dictionary.yaml:

    books:
      - ~/dicts/cedict                          # Chinese -> English
      - ~/dicts/ecdict                          # English -> Chinese
    words: 3        # try the last 3 words joined, then 2, then 1
    senses: 3       # at most this many replacements per entry
    when:           # optional: only here (the core checks it)
      app: firefox|slack

A Chinese entry with English senses gives replacements you can pick:
"失眠" -> "suffer from insomnia" replaces only 失眠. Any other entry is a
row to read: "ubiquitous" -> "a. 無所不在的, 普遍存在的". → shows the whole entry.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path

from altype import rules
from altype.model import Candidate, Info, Item, Status, Target
from altype.plugin import Plugin
from altype.session import PluginSession

from .stardict import StarDict, StarDictError

SETTINGS = ("books", "words", "senses", "prompt")
PROMPT_MODES = ("auto", "always", "never")
CJK = re.compile(r"[぀-ヿ㐀-鿿豈-﫿\U00020000-\U0003ffff]")
READING = re.compile(r"\[[^\]]+\]")


def has_cjk(text: str) -> bool:
    return bool(CJK.search(text))


class Entry:
    """A dictionary text, split into its reading and its sense lines."""

    def __init__(self, book: str, text: str) -> None:
        self.book = book
        self.text = text
        lines = [x.strip() for x in text.splitlines() if x.strip()]
        self.reading = ""
        if len(lines) > 1 and not has_cjk(lines[0]) and len(lines[0]) < 50:
            first = lines.pop(0)
            found = READING.search(first)
            self.reading = found.group(0) if found and first.startswith("*") else first
        # Leave out tag lines such as "(托雅寶 12706/21022)" and section marks such as "【失眠】".
        self.senses = [
            re.sub(r"^\d+\.\s*", "", x) for x in lines
            if not (x.startswith("(") and x.endswith(")")) and not (x.startswith("【") and x.endswith("】"))
        ]


def replacement(sense: str) -> str:
    """A sense as text to type: "to suffer from insomnia (medicine)" ->
    "suffer from insomnia"."""
    text = sense.split(";")[0]
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", text).strip()
    text = re.sub(r"^to ", "", text)
    return re.sub(r"\s+", " ", text)


def usable(sense: str) -> bool:
    return not re.match(r"^(CL:|variant of|see |old variant|surname |abbr\. for|also written)", sense)


class Dictionary(Plugin):
    name = "dictionary"
    title = "Dictionary"
    needs_text = False

    def setup(self, altype: object) -> None:
        self._books: list[StarDict] = []
        self._problems: list[str] = []
        self._lock = threading.Lock()
        books = self.settings.get("books") or []
        for book in books if isinstance(books, list) else []:
            path = book.get("path") if isinstance(book, dict) else book
            try:
                self._books.append(StarDict(self.path(path)))
            except (StarDictError, OSError) as e:
                self._problems.append(f"books: {e}")

    def teardown(self) -> None:
        with self._lock:
            for book in self._books:
                book.close()
            self._books = []

    def check(self) -> list[str]:
        problems = [f"unknown setting {k!r}{rules.did_you_mean(k, SETTINGS)}" for k in self.settings if k not in SETTINGS]
        if not isinstance(self.settings.get("books"), list) or not self.settings.get("books"):
            problems.append("books: list the StarDict files, without .ifo")
        for key in ("words", "senses"):
            value = self.settings.get(key, 3)
            if not isinstance(value, int) or not 1 <= value <= 9:
                problems.append(f"{key}: must be a number from 1 to 9")
        prompt = self.settings.get("prompt", "auto")
        if prompt not in PROMPT_MODES:
            problems.append(f"prompt: must be {', '.join(PROMPT_MODES)}")
        return problems + getattr(self, "_problems", [])

    def lookup(self, text: str) -> list[Entry]:
        entries = []
        with self._lock:  # one lookup at a time over the shared mmaps
            for book in self._books:
                texts = book.lookup(text) or (book.lookup(text.lower()) if text.lower() != text else [])
                entries += [Entry(book.name, t) for t in texts]
        return entries

    def find(self, s: PluginSession) -> tuple[Target, list[Entry]] | None:
        """The best entry among the last few words. Chinese or Japanese
        first: in "I can't 失眠 tonight" you typed 失眠 because you did not know
        the English. Then the longest: in "我又失眠了" that is 失眠, not the
        particle 了 after it. Ties go to the later one."""
        reach = int(self.settings.get("words", 3))
        count = len(s.subject.words)
        best: tuple[tuple[bool, int], Target, list[Entry]] | None = None
        for last in range(count - 1, max(count - reach, 0) - 1, -1):
            for first in range(max(last - reach + 1, 0), last + 1):
                target = s.subject.words_target(first, last)
                if target is None:
                    continue
                rank = (has_cjk(target.text), len(target.text))
                if best and rank <= best[0]:
                    continue
                entries = self.lookup(target.text)
                if entries:
                    best = (rank, target, entries)
                    break  # the longest span ending at `last` found
        return (best[1], best[2]) if best else None

    def header(self, s: PluginSession) -> str | None:
        query = s.data.get("query")
        return f"Dict: {query}" if query else None

    def open(self, s: PluginSession) -> None:
        mode = self.settings.get("prompt", "auto")
        if mode == "always" or (mode == "auto" and not s.subject.text):
            s.data["prompted"] = True
            s.set_input("Dict: ")
            return
        if not s.subject.text:
            s.add(Status("No text here: type a sentence, or select some first"))
            return
        found = self.find(s)
        if found is None:
            return
        target, entries = found
        self._show(s, target, entries)

    def submit(self, s: PluginSession, text: str) -> None:
        word = text.strip()
        if not word:
            s.set_input("Dict: ")
            return
        s.data["query"] = word
        entries = self.lookup(word)
        if not entries:
            s.add(Status(f"No entry for {word!r}"))
            return
        self._show(s, Target(word, "before", 0), entries)

    def _show(self, s: PluginSession, target: Target, entries: list[Entry]) -> None:
        rows: list[Candidate | Info] = []
        most = int(self.settings.get("senses", 3))
        for entry in entries:
            senses = [x for x in entry.senses if usable(x)]
            if has_cjk(target.text) and senses and not any(has_cjk(x) for x in senses):
                seen: set[str] = set()
                for sense in senses:
                    text = replacement(sense)
                    if text and text not in seen and len(seen) < most:
                        seen.add(text)
                        rows.append(Candidate(
                            text, target=target, note=f"{target.text} {entry.reading}".strip(),
                            tag="dict", group="fix", data={"entry": entry.text},
                        ))
            elif entry.senses:
                rows.append(Info(
                    "; ".join(entry.senses[:2]), note=f"{target.text} {entry.reading}".strip(),
                    tag="dict", data={"entry": entry.text},
                ))
        s.add(*rows)

    def details(self, s: PluginSession, item: Item | None) -> list[str] | None:
        if item is None:
            return None
        text = str(getattr(item, "data", {}).get("entry", ""))
        return Entry("", text).senses[:8] or None
