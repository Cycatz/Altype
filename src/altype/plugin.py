"""The plugin interface. A plugin is a class with the hooks it needs; every
hook is optional. `s` is the plugin's view of the session (altype.session.
PluginSession): the subject, the place, its settings, and ways to add rows.

    from altype import Candidate, Plugin

    class Upper(Plugin):
        def open(self, s):
            s.add(Candidate(s.subject.text.upper(), note="shouting", tag="upper"))

altype finds plugins through the "altype.plugins" entry point group:

    [project.entry-points."altype.plugins"]
    upper = "my_package:Upper"

and runs those config.yaml lists under plugins:. Hooks run on the daemon's
threads, so guard shared state with a lock. A hook that raises becomes a
status row; it never breaks the list.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .ai import AIRequest
    from .core import Altype
    from .model import Candidate, Item, Subject, Verdict
    from .session import PluginSession


def no_dashes(text: str) -> str:
    """Em dashes, and en dashes used as dashes (with spaces), become commas:
    the AI slips them in even when told not to."""
    return re.sub(r"\s*\u2014\s*|\s+\u2013\s+", ", ", text)


def with_context(s: PluginSession, text_block: str, chars: int) -> str:
    """`text_block` with the text before it in front, marked as context only.
    `chars` is how much of it (0: none)."""
    context = s.subject.context(chars)
    if not context:
        return text_block
    return (
        "Earlier text, only so you know the situation (do not rewrite, review, or reply to it):\n"
        f"<context>\n{context}\n</context>\n\n{text_block}"
    )


class Plugin:
    name = ""
    title = ""  # its name in the menu; the plugin's name if empty
    description = ""  # short description shown under the title in the menu
    verb = ""  # the header's first word before your text: "Rewrite", "Translate"
    # False for a plugin that only helps other plugins' lists through hooks
    # (such as instructions): it opens no list, and the menu leaves it out.
    opens = True
    # False for a plugin that can open with no text before the cursor or
    # selected (such as menu, or ask when it prompts for a question).
    needs_text = True
    # True if this plugin sets a verdict on your text. The core shows the
    # "Keep yours" row (where the verdict goes) only when a plugin in the
    # list judges: in a dictionary-only list it would mean nothing more
    # than Esc.
    judges = False

    def __init__(self, settings: dict[str, Any], folder: Path | None = None) -> None:
        self.settings = settings
        self.folder = folder or Path.cwd()  # where this plugin's settings file is

    def path(self, value: Any) -> Path:
        """A path from the settings: ~ expanded, and relative to the
        folder of the plugin's settings file."""
        path = Path(str(value)).expanduser()
        return path if path.is_absolute() else self.folder / path

    def setup(self, altype: Altype) -> None:
        """Once, when altype starts or this plugin's settings change: load
        what is slow to load here (an index, a model)."""

    def teardown(self) -> None:
        """When altype stops, or this plugin is replaced after its settings
        changed: close what setup opened."""

    def check(self) -> list[str]:
        """Problems in this plugin's settings, in words."""
        return []

    def subject_text(self, subject: Subject) -> str:
        """The text this plugin works on, quoted in the header: the
        selection, else the sentence, unless the plugin picks other text."""
        return subject.text

    def header(self, s: PluginSession) -> Any:
        """A short part for the header, after your text: a string (drawn in
        italic) or styled segments, such as the rule and the tone."""
        return None

    def open(self, s: PluginSession) -> None:
        """Your list was opened (by its key, or from the menu): add rows
        now, or s.spawn() slow work. Only the plugin whose list it is adds
        rows; the others take part through the other hooks."""

    def ai_request(self, s: PluginSession, req: AIRequest) -> None:
        """Any AI request in this session, from any plugin: add to it."""

    def candidates(self, s: PluginSession, cands: list[Candidate]) -> None:
        """Candidates another plugin just added: tag or annotate them."""

    def verdict(self, s: PluginSession, verdict: Verdict) -> None:
        """Another plugin judged your text: add a count or a note."""

    def details(self, s: PluginSession, item: Item | None) -> list[str] | None:
        """→ on one of your rows (item None: the "Keep yours" row, when your
        verdict is on it). Lines to show under it, or None. May be slow: it
        runs on a worker thread."""
        return None

    def action(self, s: PluginSession, item: Item) -> None:
        """One of your Action rows was picked."""

    def submit(self, s: PluginSession, text: str) -> None:
        """The user typed text into an input prompt and pressed Enter."""

    def change(self, s: PluginSession, text: str) -> None:
        """The user edited text in a live input prompt (such as menu filtering)."""

    def picked(self, s: PluginSession, item: Item) -> None:
        """Any candidate was picked (from any plugin)."""

    def closed(self, s: PluginSession, how: str) -> None:
        """The list closed without a pick: "kept", "esc", "typing", "focus"."""
