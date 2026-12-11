"""One open list: its subject, rows, verdict, and the plugins taking part."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from . import config as config_mod
from . import rules, secrets
from .ai import AIBlocked, AIError, Cancelled, SessionAI, Transport
from .model import GROUPS, Action, Candidate, Item, Request, Status, Subject, Target, Verdict

if TYPE_CHECKING:
    from .config import Config
    from .plugin import Plugin

log = logging.getLogger("altype")


class Session:
    def __init__(
        self,
        id: str,
        request: Request,
        lead: Plugin | None,
        plugins: list[Plugin],
        config: Config,
        pool: ThreadPoolExecutor,
        transport: Transport,
    ) -> None:
        self.id = id
        self.request = request
        self.lead = lead  # whose list this is; the others only help
        self.arg = ""  # what came after ":" in the open key's name ("prompts:shorten")
        self.plugins = plugins
        self.config = config
        self.place = rules.place_of(request)
        self.subject = Subject(request, text=config.text_settings(self.place))
        self.recording = config.records(self.place)  # history keeps this list
        self.dry_run = False  # altype try --dry-run: keep requests, send nothing
        self.sent: list[dict[str, Any]] = []  # what left the machine, as it left
        self.items: list[Item] = []
        self.verdict: Verdict | None = None
        self.input: dict[str, Any] | None = None  # {"prompt": "Ask: "} while waiting for typed input
        self.expanded: dict[str, list[str]] = {}  # row id -> lines (["…"] while loading)
        self.revision = 0
        self.running = 0  # spawned work still going
        self.closed = False
        self.lock = threading.RLock()
        self.changed_cond = threading.Condition(self.lock)
        self._pool = pool
        self._seq = 0
        self._order = {p.name: i for i, p in enumerate(plugins)}
        self.handles = {p.name: PluginSession(self, p, transport) for p in plugins}

    # -- state changes; each one makes a new revision -----------------------

    def changed(self) -> None:
        with self.lock:
            self.revision += 1
            self.changed_cond.notify_all()

    def wait(self, revision: int, timeout: float) -> None:
        """Returns when the revision is past `revision`, nothing is running,
        or `timeout` seconds pass."""
        with self.lock:
            self.changed_cond.wait_for(
                lambda: self.revision > revision or (self.running == 0 and not self.loading()) or self.closed,
                timeout,
            )

    def loading(self) -> bool:
        return any(lines == ["…"] for lines in self.expanded.values())

    @property
    def pending(self) -> bool:
        with self.lock:
            return self.running > 0 or self.loading()

    def add(self, plugin: Plugin | None, items: list[Item]) -> None:
        """Rows from the lead plugin, or from the core (plugin None). A
        helper's rows are dropped: helpers take part through hooks."""
        with self.lock:
            if self.closed or (plugin is not None and plugin is not self.lead):
                return
            for item in items:
                self._seq += 1
                name = plugin.name if plugin else "altype"
                item.id = item.id or f"{name}:{self._seq}"
                item.plugin = name
                item._seq = self._seq  # type: ignore[union-attr]
                self.items.append(item)
        cands = [i for i in items if isinstance(i, Candidate)]
        if cands and plugin is not None:
            self.call("candidates", cands, skip=plugin)
        self.changed()

    def remove(self, items: list[Item]) -> None:
        with self.lock:
            ids = {i.id for i in items}
            self.items = [i for i in self.items if i.id not in ids]
            for row in ids:
                self.expanded.pop(row, None)
        self.changed()

    def set_verdict(self, plugin: Plugin, verdict: Verdict) -> None:
        verdict.plugin = plugin.name
        with self.lock:
            if self.closed or plugin is not self.lead:
                return
            self.verdict = verdict
            self.expanded.pop("keep", None)
        self.call("verdict", verdict, skip=plugin)
        self.changed()

    def set_input(self, plugin: Plugin, prompt: str | None, live: bool = False) -> None:
        with self.lock:
            if self.closed or plugin is not self.lead:
                return
            if prompt is None:
                self.input = None
            else:
                spec: dict[str, Any] = {"prompt": prompt}
                if live:
                    spec["live"] = True
                self.input = spec
        self.changed()

    def sorted_items(self) -> list[Item]:
        with self.lock:
            return sorted(
                self.items,
                key=lambda i: (GROUPS.get(i.group, 60), self._order.get(i.plugin, 99), getattr(i, "_seq", 0)),
            )

    def find(self, row: str) -> Item | None:
        with self.lock:
            return next((i for i in self.items if i.id == row), None)

    # -- running plugin code -------------------------------------------------

    def call(self, hook: str, *args: Any, only: Plugin | None = None, skip: Plugin | None = None) -> list[Any]:
        """Runs `hook` on each plugin (or only one) in config order. A hook
        that raises becomes a status row."""
        results = []
        for plugin in [only] if only else self.plugins:
            if plugin is skip:
                continue
            try:
                results.append(getattr(plugin, hook)(self.handles[plugin.name], *args))
            except Exception as e:  # a plugin's bug must not break the list
                self.failed(plugin, hook, e)
        return results

    def note_sent(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.sent.append(entry)

    def failed(self, plugin: Plugin, where: str, e: Exception) -> None:
        if isinstance(e, Cancelled):
            return
        if isinstance(e, AIBlocked):
            text = f"AI not used here: {e}"
        elif isinstance(e, AIError):
            text = f"AI: {e}"
        else:
            log.exception("plugin %s failed in %s", plugin.name, where)
            text = f"{plugin.name} failed: {e.__class__.__name__}: {e}"
        self.add(None, [Status(secrets.mask(text), group="status")])

    def spawn(self, plugin: Plugin, fn: Callable[..., Any], args: tuple[Any, ...], status: str | None) -> None:
        shown = Status(status) if status else None
        with self.lock:
            if self.closed:
                return
            self.running += 1
        if shown:
            self.add(plugin, [shown])
        lead = self.lead

        def run() -> None:
            try:
                fn(self.handles[plugin.name], *args)
            except Exception as e:
                if self.lead is lead:  # not for a list the menu replaced
                    self.failed(plugin, fn.__name__, e)
            finally:
                with self.lock:
                    self.running -= 1
                if shown:
                    self.remove([shown])
                else:
                    self.changed()

        self._pool.submit(run)

    def run_ai_request_hooks(self, req: Any) -> None:
        self.call("ai_request", req)

    def details(self, row: str) -> None:
        """→ on a row: ask its plugin for lines, on a worker thread."""
        if row == "keep":
            owner = next((p for p in self.plugins if self.verdict and p.name == self.verdict.plugin), None)
            item = None
        else:
            item = self.find(row)
            owner = next((p for p in self.plugins if item and p.name == item.plugin), None)
        if owner is None or isinstance(item, Status):
            return
        with self.lock:
            if row in self.expanded:
                return
            self.expanded[row] = ["…"]
        self.changed()

        def run() -> None:
            try:
                lines = owner.details(self.handles[owner.name], item)
            except Exception as e:
                if isinstance(e, Cancelled):
                    return
                lines = [secrets.mask(f"{e}" if isinstance(e, AIError) else f"{owner.name} failed: {e}")]
            with self.lock:
                if lines:
                    self.expanded[row] = [str(x) for x in lines]
                else:
                    self.expanded.pop(row, None)
            self.changed()

        self._pool.submit(run)

    def start(self, lead: Plugin | None) -> None:
        """Makes `lead` the list's plugin, with no rows yet, and opens it:
        for the menu, which replaces its own list with another's."""
        with self.lock:
            self.lead = lead
            self.arg = ""
            self.items = []
            self.verdict = None
            self.input = None
            self.expanded = {}
        if lead is not None:
            if self.subject.main is None and lead.needs_text:
                self.add(None, [Status("No text here: type a sentence, or select some first")])
            else:
                self.call("open", only=lead)
        self.changed()

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.changed_cond.notify_all()

    # -- targets -------------------------------------------------------------

    def target(self, cand: Candidate) -> Target | None:
        t = cand.target
        if isinstance(t, Target):
            return t
        if t not in ("main", "sentence", "word", "selection", "line"):
            return None
        found = {
            "main": self.subject.main,
            "sentence": self.subject.sentence,
            "word": self.subject.word,
            "selection": self.subject.selection,
            "line": self.subject.line,
        }[t]
        # No such text here (an empty field, a needs_text: false plugin):
        # a pick types the row at the cursor.
        return found if found is not None else Target("", "before", 0)


class PluginSession:
    """What a plugin's hook gets as `s`: the session, seen by one plugin."""

    def __init__(self, session: Session, plugin: Plugin, transport: Transport) -> None:
        self._session = session
        self._plugin = plugin
        self.data: dict[str, Any] = {}  # this plugin's scratch space for the session
        self.ai = SessionAI(self, transport)

    @property
    def subject(self) -> Subject:
        return self._session.subject

    @property
    def request(self) -> Request:
        return self._session.request

    @property
    def place(self) -> rules.Place:
        return self._session.place

    @property
    def arg(self) -> str:
        """What came after ":" in the name the list was opened by: "shorten"
        for prompts:shorten. Empty if none, or after the menu switched."""
        return self._session.arg

    def openers(self) -> list[tuple[str, str]]:
        """(name, title) of each plugin that can open a list here, but this one."""
        return [(name, title) for name, title, _desc in self.opener_info()]

    def opener_info(self) -> list[tuple[str, str, str]]:
        """(name, title, description) of each plugin that can open a list here, but this one."""
        has_text = self._session.subject.main is not None
        return [
            (p.name, p.title or p.name, p.description)
            for p in self._session.plugins
            if p.opens and p is not self._plugin and (has_text or not p.needs_text)
        ]

    def switch(self, name: str) -> None:
        """Replace this list with plugin `name`'s list, for the same text."""
        lead = next((p for p in self._session.plugins if p.name == name), None)
        self._session.start(lead)

    @property
    def settings(self) -> dict[str, Any]:
        overrides = self._session.config.plugin_overrides(self._plugin.name, self._session.place)
        if not overrides:
            return self._plugin.settings
        return config_mod.merge_plugin(self._plugin.settings, overrides)

    @property
    def config(self) -> Config:
        return self._session.config

    @property
    def closed(self) -> bool:
        return self._session.closed

    @property
    def items(self) -> list[Item]:
        """Every row so far, from all plugins, in display order."""
        return self._session.sorted_items()

    @property
    def verdict(self) -> Verdict | None:
        return self._session.verdict

    def add(self, *items: Item) -> None:
        self._session.add(self._plugin, list(items))

    def remove(self, *items: Item) -> None:
        self._session.remove(list(items))

    def update(self) -> None:
        """Call after changing fields of rows already added."""
        self._session.changed()

    def set_verdict(self, verdict: Verdict) -> None:
        self._session.set_verdict(self._plugin, verdict)

    def set_input(self, prompt: str | None, live: bool = False) -> None:
        """Wait for the user to type text into a prompt (or None to clear it).
        With `live=True`, each edit calls `change(s, text)` while keeping list
        navigation active (for filtering)."""
        self._session.set_input(self._plugin, prompt, live=live)

    def spawn(self, fn: Callable[..., Any], *args: Any, status: str | None = None) -> None:
        """Runs fn(s, *args) on a worker thread. `status` shows a row such
        as "AI is rewriting…" until fn returns."""
        self._session.spawn(self._plugin, fn, args, status)

    def rule(self, key: str = "rules") -> tuple[str, dict[str, Any]] | None:
        """The first of this plugin's rules (settings[key]) that matches here."""
        return rules.match(self.settings.get(key), self.place)

    def run_ai_request_hooks(self, req: Any) -> None:
        self._session.run_ai_request_hooks(req)

    def note_sent(self, entry: dict[str, Any]) -> None:
        self._session.note_sent(entry)

    @property
    def dry_run(self) -> bool:
        return self._session.dry_run

    def action_rows(self) -> list[Action]:
        return [i for i in self.items if isinstance(i, Action) and i.plugin == self._plugin.name]
