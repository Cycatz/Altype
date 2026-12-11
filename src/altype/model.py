"""The data that moves between front ends, the core, and plugins."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Words that end in a period without ending a sentence. Compared without
# case and without their dots: "e.g." matches "eg".
ABBREVIATIONS = (
    "e.g", "i.e", "etc", "vs", "cf", "approx", "incl", "Mr", "Mrs", "Ms", "Dr", "Prof",
    "St", "No", "Fig", "Eq", "Sec", "Ch", "vol", "p", "pp", "a.m", "p.m",
)
# A sentence end, then a space, then a lowercase letter: ICU does not split here.
LOWERCASE_START = re.compile(r"""[.!?]+["')\]]*\s+(?=[a-z])""")


@dataclass(frozen=True)
class TextSettings:
    """How altype finds sentences: config.yaml's text: section."""

    split_lowercase: bool = True  # a lowercase word after . ! ? starts a sentence
    abbreviations: tuple[str, ...] = ABBREVIATIONS  # never split after these
    # Use text copied since you last typed, like a selection. Off unless a
    # place turns it on: apps that copy what you select (Claude Code) need
    # it, but the clipboard can hold a password.
    clipboard: bool = False
    # Mask secret-looking strings (the gitleaks patterns) in what is sent to
    # the AI and what history records. Keys altype read are always masked.
    mask_secrets: bool = True


@dataclass(frozen=True)
class Request:
    """What the front end saw when a key opened a list."""

    before: str = ""  # text before the cursor
    selection: str = ""  # selected text, if any
    composing: str = ""  # text still being composed (such as Rime's), if any
    # Text you selected somewhere since you last typed (the primary
    # selection): terminal output, a web page. It cannot be replaced where
    # it is, so a pick types the result at the cursor.
    primary: str = ""
    clipboard: str = ""  # text copied since you last typed; used only where text.clipboard is on
    app: str = ""  # the front end's name for the app
    window: dict[str, Any] = field(default_factory=dict)  # title, app_id, pid, program, command, cwd


@dataclass(frozen=True)
class Target:
    """A piece of your text that a pick can replace.

    A pick removes text, then types `prefix + new text + suffix`:
    - mode "before": delete `delete` characters before the cursor;
    - mode "selection": replace the selection;
    - mode "composing": clear the composing text, then delete `delete`
      characters before it (committed text the target starts in).
    `prefix` and `suffix` are text that removing also took with it, typed
    back: a later word ("了" after "失眠"), the space after a sentence, or
    composing text before the target.
    """

    text: str
    mode: str = "before"
    delete: int = 0
    prefix: str = ""
    suffix: str = ""

    def edit(self, new: str) -> Edit:
        return Edit(self.mode, self.delete, self.prefix + new + self.suffix)

    def sub(self, start: int, end: int) -> Target | None:
        """Characters [start, end) of this target's text as a target of its
        own: a pick replaces only them and types the rest back. None if the
        range is outside the text."""
        if not 0 <= start <= end <= len(self.text):
            return None
        text, head, tail = self.text[start:end], self.text[:start], self.text[end:] + self.suffix
        if self.mode == "selection":
            return Target(text, "selection", 0, self.prefix + head, tail)
        if self.mode == "composing":
            # Committed text (the first `delete` characters) is deleted
            # only from `start` on; composing text before `start` is typed back.
            keep = min(start, self.delete)
            return Target(text, "composing", self.delete - keep, self.prefix + self.text[keep:start], tail)
        if self.delete == 0:  # a pick inserts at the cursor (primary selection)
            return Target(text, "before", 0)
        return Target(text, "before", self.delete - start, "", tail)


class Subject:
    """The text the list is about, as targets a candidate can replace.

    Words and sentences come from ICU (through icu4py): the Unicode rules
    for English, and dictionary-based word breaking for Chinese and
    Japanese, so "我今天又失眠了" splits into 我, 今天, 又, 失眠, 了.
    """

    def __init__(self, request: Request, locale: str = "en", text: TextSettings | None = None) -> None:
        self.request = request
        self.locale = locale
        self.settings = text or TextSettings()
        # The most context any plugin may send from here: ai.rules context.
        self.context_limit: int | None = None
        self.selection: Target | None = None
        self.from_primary = False  # the selection is the primary selection
        if request.selection.strip():
            self.selection = Target(request.selection.strip(), "selection")
        elif request.primary.strip():
            self.selection = Target(request.primary.strip(), "before", 0)  # a pick inserts
            self.from_primary = True
        elif self.settings.clipboard and request.clipboard.strip():
            self.selection = Target(request.clipboard.strip(), "before", 0)
            self.from_primary = True
        full = request.before + request.composing
        self._full = full
        self._trailing = full[len(full.rstrip()):]
        self._spans: list[tuple[int, int]] = []
        self.sentence = self._last_sentence()
        self.line = self._last_line()
        self.words = self._words()

    @property
    def main(self) -> Target | None:
        """The selection, else the sentence."""
        return self.selection or self.sentence

    def context(self, chars: int) -> str:
        """Up to `chars` characters of the text before the subject, starting
        at a word: what the user wrote just before, so the AI can tell
        casual chat from a paper. Empty for 0. Never more than context_limit
        (an ai.rules setting for this place)."""
        if self.context_limit is not None:
            chars = min(chars, self.context_limit)
        if chars <= 0:
            return ""
        if self.from_primary:
            return ""  # the text before the cursor is not about it
        if self.selection is not None:
            before = self.request.before
        elif self.sentence is not None:
            full = self._full.rstrip()
            before = full[: len(full) - len(self.sentence.text)]
        else:
            return ""
        before = before.rstrip()
        if len(before) <= chars:
            return before.strip()
        cut = before[-chars:]
        space = cut.find(" ")
        return (cut[space + 1 :] if 0 <= space < len(cut) // 2 else cut).strip()

    @property
    def text(self) -> str:
        return self.main.text if self.main else ""

    @property
    def word(self) -> Target | None:
        """The last word before the cursor."""
        return self.words[-1] if self.words else None

    @property
    def trailing(self) -> str:
        """Whitespace after the text, put back after a pick."""
        return self._trailing

    def _target(self, start: int, end: int) -> Target:
        """Characters [start, end) of before+composing as a Target. Text
        between `end` and the cursor goes too, so it is typed back."""
        before, composing = self.request.before, self.request.composing
        text = self._full[start:end]
        suffix = self._full[end:]
        if composing:
            # Clearing the composing text removes all of it; deleting
            # reaches into committed text only if the target starts there.
            prefix = self._full[len(before):start] if start > len(before) else ""
            return Target(text, "composing", max(0, len(before) - start), prefix, suffix)
        return Target(text, "before", len(before) - start, "", suffix)

    def _last_sentence(self) -> Target | None:
        from icu4py.breakers import SentenceBreaker

        text = self._full.rstrip()
        if not text.strip():
            return None
        pos = 0
        last = (0, len(text))
        for piece in SentenceBreaker(text, self.locale):
            if piece.strip():
                last = (pos, pos + len(piece))
            pos += len(piece)
        start, end = last
        if self.settings.split_lowercase:
            start = self._lowercase_start(text, start, end)
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        return self._target(start, end)

    def _last_line(self) -> Target | None:
        """The last line before the cursor, whole: for plugins with their own
        syntax, where ? or ... is not a sentence end ("sandy ? beach")."""
        text = self._full.rstrip()
        start = text.rfind("\n") + 1
        end = len(text)
        while start < end and text[start].isspace():
            start += 1
        if start == end:
            return None
        return self._target(start, end)

    def _lowercase_start(self, text: str, start: int, end: int) -> int:
        """Where the last sentence starts if "sounds good. see you" counts
        as two sentences: after the last . ! ? followed by a lowercase word,
        unless the word before it is an abbreviation ("e.g. this")."""
        skip = {a.lower().replace(".", "") for a in self.settings.abbreviations}
        for m in reversed(list(LOWERCASE_START.finditer(text, start, end))):
            word = text[start : m.start()].split()[-1:] or [""]
            if word[0].lower().replace(".", "") not in skip:
                return m.end()
        return start

    def _words(self) -> list[Target]:
        """The words of the main text, in order, punctuation and spaces left out."""
        from icu4py.breakers import WordBreaker

        self._spans: list[tuple[int, int]] = []
        if self.main is None:
            return []
        pos = 0
        for piece in WordBreaker(self.main.text, self.locale):
            if any(ch.isalnum() for ch in piece):
                self._spans.append((pos, pos + len(piece)))
            pos += len(piece)
        return [t for a, b in self._spans if (t := self.part(a, b)) is not None]

    def words_target(self, first: int, last: int) -> Target | None:
        """words[first] to words[last] (inclusive, negative counts from the
        end) as one target, with what is between them: for a dictionary
        entry that ICU split in two ("又" + "失眠")."""
        n = len(self._spans)
        first, last = first % n if n else 0, last % n if n else 0
        if not n or first > last:
            return None
        return self.part(self._spans[first][0], self._spans[last][1])

    def part(self, start: int, end: int) -> Target | None:
        """Characters [start, end) of the main text (the selection, else the
        sentence) as a target: for a fix that changes only a few words."""
        main = self.main
        if main is None or not 0 <= start <= end <= len(main.text):
            return None
        if self.from_primary:
            return Target(main.text[start:end], "before", 0)  # inserts at the cursor
        if main.mode == "selection":
            return Target(main.text[start:end], "selection", 0, main.text[:start], main.text[end:])
        full = self._full.rstrip()
        offset = len(full) - len(main.text)
        return self._target(offset + start, offset + end)

    def last_words(self, count: int) -> Target | None:
        """The last `count` words as one target."""
        if not 0 < count <= len(self._spans):
            return None
        return self.words_target(-count, -1)


# Sort order of rows across plugins, lowest first.
GROUPS = {"verdict": 10, "fix": 20, "info": 30, "known": 40, "new": 50, "status": 80, "action": 90}


@dataclass
class Candidate:
    """A replacement you can pick."""

    text: str
    target: Target | str = "main"  # a Target, or "main" / "sentence" / "word" / "selection"
    display: str = ""  # what the row shows, if not `text` (such as the start of a long reply)
    note: str = ""
    tag: str = ""  # the small word on the right: whose it is
    tone: str = ""  # chat, daily, formal, both, or "" for no icon
    lines: list[str] = field(default_factory=list)  # more lines under the note
    group: str = "new"
    data: dict[str, Any] = field(default_factory=dict)  # the plugin's own
    id: str = ""  # set by the core
    plugin: str = ""  # set by the core


@dataclass
class Info:
    """A row to read, not pick: a dictionary gloss, a warning."""

    title: str
    note: str = ""
    tag: str = ""
    lines: list[str] = field(default_factory=list)
    group: str = "info"
    data: dict[str, Any] = field(default_factory=dict)
    id: str = ""
    plugin: str = ""


@dataclass
class Action:
    """A row that runs the plugin's action() hook when picked, such as "Ask again"."""

    title: str
    action: str
    note: str = ""
    group: str = "action"
    data: dict[str, Any] = field(default_factory=dict)
    id: str = ""
    plugin: str = ""


@dataclass
class Status:
    """A line that says what is going on, such as "AI is rewriting..."."""

    title: str
    group: str = "status"
    id: str = ""
    plugin: str = ""


Item = Candidate | Info | Action | Status


@dataclass
class Verdict:
    """A judgment of your own text, shown on the "Keep yours" row."""

    ok: bool | None  # None: no judgment (for example, not English)
    comment: str = ""
    data: dict[str, Any] = field(default_factory=dict)  # the judging plugin's own
    count: int = 0  # how often this happened before (other plugins may set it)
    notes: list[str] = field(default_factory=list)  # extra lines (other plugins may add)
    plugin: str = ""  # set by the core


@dataclass(frozen=True)
class Edit:
    """What a pick does to your text: remove the target, type `text`."""

    mode: str  # before, selection, composing
    delete: int
    text: str

    def to_json(self) -> dict[str, Any]:
        return {"mode": self.mode, "delete": self.delete, "text": self.text}
