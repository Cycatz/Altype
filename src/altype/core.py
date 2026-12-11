"""The engine-agnostic core: what a front end talks to.

    altype = Altype()
    altype.bindings()                        # keys that open each plugin, and keys in a list
    view = altype.open(request, "rewrite")   # its key was pressed
    view = altype.wait(view["session"], view["revision"])   # while view["pending"]
    view = altype.more(session, row) / altype.less(session, row)
    result = altype.pick(session, row)       # {"edit": ...}, {"view": ...}, or {"close": true}
    altype.close(session, "esc")

Every return value is plain JSON data, so the daemon sends it as is.
"""

from __future__ import annotations

import importlib.util
import itertools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from . import config as config_mod
from . import history, look, rules
from .ai import Transport, default_transport
from .command import RESERVED, CommandPlugin
from .model import Action, Candidate, Info, Request, Status
from .plugin import Plugin
from .session import Session

log = logging.getLogger("altype")

TONE_ICON = {"chat": "\U0001F4AC", "daily": "☕", "formal": "\U0001F4C4", "both": "☕\U0001F4C4"}
VERDICT_ICON = {True: "✅", False: "⚠️"}
def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def installed_plugins() -> dict[str, type[Plugin]]:
    found: dict[str, type[Plugin]] = {}
    for ep in entry_points(group="altype.plugins"):
        try:
            found[ep.name] = ep.load()
        except Exception:
            log.exception("cannot load plugin %s", ep.name)
    return found


def _load_plugin_file(path: Path, label: str) -> tuple[dict[str, type[Plugin]], list[str]]:
    """Load Plugin subclasses defined directly in a single .py file."""
    if not path.is_file():
        return {}, [f"{label}: file not found"]
    spec = importlib.util.spec_from_file_location(f"altype_local_{path.stem}_{abs(hash(str(path.resolve())))}", path)
    if spec is None or spec.loader is None:
        return {}, [f"{label}: cannot load"]
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        log.exception("cannot load %s", path)
        return {}, [f"{label}: cannot load: {e}"]
    found: dict[str, type[Plugin]] = {}
    for obj in vars(mod).values():
        if isinstance(obj, type) and issubclass(obj, Plugin) and obj is not Plugin and obj.__module__ == mod.__name__:
            found[obj.name or path.stem] = obj
    return found, []


def local_plugins(folder: Path) -> tuple[dict[str, type[Plugin]], list[str]]:
    """Loads drop-in .py files from `<config dir>/plugins/`. Each file can
    define one or more Plugin subclasses; a class with no `name` uses the
    file's stem (upper.py -> "upper")."""
    if not folder.is_dir():
        return {}, []
    found: dict[str, type[Plugin]] = {}
    problems: list[str] = []
    for path in sorted(folder.glob("*.py")):
        if path.name.startswith("_"):
            continue
        loaded, errs = _load_plugin_file(path, f"plugins/{path.name}")
        found.update(loaded)
        problems.extend(errs)
    return found, problems


class UnknownPlugin(ValueError):
    """open() was asked for a plugin that is not on, or opens no list."""


class Altype:
    def __init__(
        self,
        config_path: Path | None = None,
        plugins: dict[str, type[Plugin]] | None = None,
        transport: Transport | None = None,
        workers: int = 8,
        dry_run: bool = False,
    ) -> None:
        """`plugins` replaces the installed ones (for tests and embedding);
        `transport` replaces the HTTP call to the AI. With `dry_run`, AI
        requests are kept with the session (sent()) and nothing is sent."""
        self._config_path = config_path or config_mod.config_path()
        self._installed = plugins if plugins is not None else installed_plugins()
        self._local_stamp: tuple[Any, ...] | None = None
        self._local_classes: dict[str, type[Plugin]] = {}
        self._local_problems: list[str] = []
        self._py_cache: dict[Path, tuple[tuple[Any, ...], dict[str, type[Plugin]], list[str]]] = {}
        self._transport = transport or default_transport
        self._dry_run = dry_run
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="altype")
        self._lock = threading.RLock()
        self._sessions: dict[str, Session] = {}
        self._ids = itertools.count(1)
        self._stamp: tuple[Any, ...] | None = None
        self._plugins: dict[str, Plugin] = {}
        self.config = config_mod.load(self._config_path)
        self.problems: list[str] = []
        self.reload(force=True)

    # -- config --------------------------------------------------------------

    def _local_files(self) -> list[Path]:
        folder = self._config_path.parent / "plugins"
        if not folder.is_dir():
            return []
        return [p for p in sorted(folder.glob("*.py")) if not p.name.startswith("_")]

    def _files(self) -> list[Path]:
        return [
            self._config_path,
            *(e.path for e in self.config.plugins if e.path),
            *(e.py_path for e in self.config.plugins if e.py_path),
            *self._local_files(),
        ]

    @staticmethod
    def _stamp_of(files: list[Path]) -> tuple[Any, ...]:
        out = []
        for f in files:
            try:
                st = f.stat()
                out.append((str(f), st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((str(f), None, None))
        return tuple(out)

    def _current_stamp(self) -> tuple[Any, ...]:
        return self._stamp_of(self._files())

    def _rule_override_problems(self, plugins: dict[str, Plugin]) -> list[str]:
        """A rule can change a command plugin's settings: per place, but not
        how it runs (command, timeout, scope...): say so, not ignore it."""
        problems = []
        top = self.config.rules if isinstance(self.config.rules, dict) else {}
        for rname, rule in top.items():
            plugs = rule.get("plugins") if isinstance(rule, dict) else None
            if not isinstance(plugs, dict):
                continue
            for pname, over in plugs.items():
                if not isinstance(plugins.get(str(pname)), CommandPlugin) or not isinstance(over, dict):
                    continue
                for key in over:
                    if key in RESERVED and key != "settings":
                        problems.append(
                            f"{self.config.path.name}: rule {rname}: plugins.{pname}.{key}: has no effect,"
                            f" a rule changes only a command plugin's settings:")
        return problems

    def reload(self, force: bool = False) -> None:
        """Rereads config.yaml and the plugin files if any changed; keeps a
        plugin whose settings did not change."""
        with self._lock:
            if not force and self._stamp == self._current_stamp():
                return
            self.config = config_mod.load(self._config_path)
            local_stamp = self._stamp_of(self._local_files())
            if force or local_stamp != self._local_stamp:
                self._local_classes, self._local_problems = local_plugins(self._config_path.parent / "plugins")
                self._local_stamp = local_stamp
            self._stamp = self._current_stamp()
            classes = {**self._installed, **self._local_classes}
            problems = [*self.config.problems, *self._local_problems]
            plugins: dict[str, Plugin] = {}
            for entry in self.config.plugins:
                where = entry.path.name if entry.path else self.config.path.name
                if "command" in entry.settings or "pipe" in entry.settings:
                    cls = CommandPlugin
                elif entry.py_path is not None:
                    py_stamp = self._stamp_of([entry.py_path])
                    cached = self._py_cache.get(entry.py_path)
                    if force or cached is None or cached[0] != py_stamp:
                        loaded, errs = _load_plugin_file(entry.py_path, f"{where}: {entry.name}: {entry.py_path.name}")
                        cached = (py_stamp, loaded, errs)
                        self._py_cache[entry.py_path] = cached
                    _, py_classes, py_errs = cached
                    if py_errs:
                        problems.extend(py_errs)
                        continue
                    cls = py_classes.get(entry.name) or (next(iter(py_classes.values())) if py_classes else None)
                    if cls is None:
                        problems.append(f"{where}: {entry.name}: {entry.py_path.name} defines no Plugin subclass")
                        continue
                else:
                    lookup = entry.base or entry.name
                    cls = classes.get(lookup)
                    if cls is None:
                        problems.append(f"{where}: {entry.name}: no plugin named {lookup!r} is installed"
                                        f"{rules.did_you_mean(lookup, classes)}")
                        continue
                settings = {k: v for k, v in entry.settings.items() if k != "when"}
                if "when" in entry.settings:
                    problems += [f"{where}: {entry.name}: when: {p}" for p in rules.check_when(entry.settings["when"])]
                old = self._plugins.get(entry.name)
                if old is not None and old.settings == settings and type(old) is cls and old.folder == (entry.path or self.config.path).parent:
                    plugin = old
                else:
                    folder = (entry.path or self.config.path).parent
                    plugin = cls(settings, folder)
                    plugin.name = entry.name
                    try:
                        plugin.setup(self)
                    except Exception as e:
                        log.exception("plugin %s setup failed", entry.name)
                        problems.append(f"{entry.name}: cannot start: {e}")
                        continue
                plugin._when = entry.settings.get("when")  # type: ignore[attr-defined]
                try:
                    problems += [f"{where}: {p}" for p in plugin.check()]
                except Exception as e:
                    problems.append(f"{where}: check failed: {e}")
                plugins[entry.name] = plugin
            for name, old in self._plugins.items():
                if plugins.get(name) is not old:
                    self._teardown(old)
            problems += self._rule_override_problems(plugins)
            self._plugins = plugins
            self.problems = problems

    @staticmethod
    def _teardown(plugin: Plugin) -> None:
        try:
            plugin.teardown()
        except Exception:
            log.exception("plugin %s teardown failed", plugin.name)

    def check(self) -> list[str]:
        self.reload()
        return list(self.problems)

    def bindings(self) -> dict[str, Any]:
        """The keys a front end must catch: "open" maps each plugin to the
        keys that open its list; "keys" act inside a list."""
        self.reload()
        return {
            "open": {name: keys for name, keys in self.config.open.items() if name.partition(":")[0] in self._plugins},
            "keys": self.config.keys,
            "inherit_labels": self.config.inherit_labels(),
        }

    # -- sessions ------------------------------------------------------------

    def _session(self, session_id: str) -> Session | None:
        with self._lock:
            return self._sessions.get(str(session_id))

    def open(self, request: Request | dict[str, Any], plugin: str = "") -> dict[str, Any]:
        """Opens plugin `plugin`'s list (the first in open: if empty). The
        other plugins on here help it through hooks."""
        self.reload()
        if isinstance(request, dict):
            request = Request(**{k: v for k, v in request.items() if k in Request.__dataclass_fields__})
        name, _, arg = (plugin or next(iter(self.config.open), "")).partition(":")
        openers = [n for n, p in self._plugins.items() if p.opens]
        if name not in openers:
            raise UnknownPlugin(f"{name!r} is not a plugin that is on and opens a list"
                                f"{rules.did_you_mean(name, openers)}; see altype check")
        place = rules.place_of(request)
        active = [
            p for p in self._plugins.values()
            if getattr(p, "_when", None) is None or rules.when_matches(p._when, place)  # type: ignore[attr-defined]
        ]
        lead = next((p for p in active if p.name == name and p.opens), None)
        sid = str(next(self._ids))
        session = Session(sid, request, lead, active, self.config, self._pool, self._transport)
        session.arg = arg
        session.dry_run = self._dry_run
        with self._lock:
            self._sessions[sid] = session
            # Keep only recent sessions: a front end that crashed never closes its own.
            for old in list(self._sessions)[:-16]:
                self._sessions.pop(old).close()
        if lead is None:  # on, but its when: does not match here
            session.add(None, [Status(f"{name} is off here")])
        elif session.subject.main is None and lead.needs_text:
            session.add(None, [Status("No text here: type a sentence, or select some first")])
        else:
            session.call("open", only=lead)
        return self.view(session)

    def wait(self, session_id: str, revision: int, timeout: float = 10.0) -> dict[str, Any]:
        session = self._session(session_id)
        if session is None:
            return {"closed": True}
        session.wait(int(revision), timeout)
        return self.view(session)

    def more(self, session_id: str, row: str) -> dict[str, Any]:
        session = self._session(session_id)
        if session is None:
            return {"closed": True}
        session.details(row)
        return self.view(session)

    def less(self, session_id: str, row: str) -> dict[str, Any]:
        session = self._session(session_id)
        if session is None:
            return {"closed": True}
        with session.lock:
            session.expanded.pop(row, None)
        session.changed()
        return self.view(session)

    def submit(self, session_id: str, text: str) -> dict[str, Any]:
        session = self._session(session_id)
        if session is None:
            return {"closed": True}
        with session.lock:
            session.input = None
        if session.lead is not None:
            session.call("submit", text, only=session.lead)
        session.changed()
        return self.view(session)

    def change(self, session_id: str, text: str) -> dict[str, Any]:
        session = self._session(session_id)
        if session is None:
            return {"closed": True}
        if session.lead is not None:
            session.call("change", text, only=session.lead)
        return self.view(session)

    def pick(self, session_id: str, row: str) -> dict[str, Any]:
        session = self._session(session_id)
        if session is None:
            return {"close": True}
        if row == "keep":
            self._end(session, "kept")
            return {"close": True}
        item = session.find(row)
        if isinstance(item, Action):
            owner = next(p for p in session.plugins if p.name == item.plugin)
            session.call("action", item, only=owner)
            return {"view": self.view(session)}
        if not isinstance(item, Candidate):
            return {"view": self.view(session)}
        target = session.target(item)
        if target is None:
            return {"view": self.view(session)}
        edit = target.edit(item.text)
        self._drop(session)
        self._record(session, "pick", item)
        self._pool.submit(session.call, "picked", item)
        return {"edit": edit.to_json()}

    def close(self, session_id: str, how: str = "esc") -> dict[str, Any]:
        session = self._session(session_id)
        if session is not None:
            self._end(session, how)
        return {"close": True}

    def sent(self, session_id: str) -> list[dict[str, Any]]:
        """What the session sent out (or, in a dry run, would have), as it
        left: secrets masked."""
        session = self._session(session_id)
        if session is None:
            return []
        with session.lock:
            return [dict(e) for e in session.sent]

    def _drop(self, session: Session) -> None:
        session.close()
        with self._lock:
            self._sessions.pop(session.id, None)

    def _end(self, session: Session, how: str) -> None:
        self._drop(session)
        self._record(session, how)
        self._pool.submit(session.call, "closed", how)

    def _record(self, session: Session, how: str, picked: Candidate | None = None) -> None:
        """One history entry for a closed list, if history records here."""
        if not session.recording or session.dry_run:
            return
        cands = [i for i in session.sorted_items() if isinstance(i, Candidate)]
        window = session.request.window or {}
        limit, session.subject.context_limit = session.subject.context_limit, None
        context = session.subject.context(300)  # history is local: the AI limit does not apply
        session.subject.context_limit = limit
        with session.lock:
            verdict = session.verdict
            sent = [dict(e) for e in session.sent]
        entry: dict[str, Any] = {
            "plugin": session.lead.name if session.lead else None,
            "arg": session.arg,
            "app": session.request.app or window.get("app_id", ""),
            "title": window.get("title", ""),
            "program": window.get("program", ""),
            "text": session.subject.text,
            "context": context,
            "rows": [c.text for c in cands],
            "how": how,
            "picked": cands.index(picked) + 1 if picked in cands else None,
            "verdict": {"ok": verdict.ok, "comment": verdict.comment} if verdict else None,
            "sent": sent,
        }
        folder, keep = self.config.history_dir(), self.config.keep_days()
        patterns = session.subject.settings.mask_secrets
        self._pool.submit(history.write, folder, entry, keep, patterns)

    def shutdown(self) -> None:
        with self._lock:
            for s in self._sessions.values():
                s.close()
            self._sessions.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)
        for plugin in self._plugins.values():
            self._teardown(plugin)
        self._plugins = {}

    # -- the view ------------------------------------------------------------

    def view(self, session: Session) -> dict[str, Any]:
        """The list as data. Each row has plain fields (text, comment,
        lines) and "look": the same as styled segments, for front ends that
        draw bold and italic (see look.py)."""
        keys = self.config.keys
        label_keys = keys.get("pick-label", [])
        labelled_count = 0

        def next_label() -> str:
            # Pages hold one row per label key, and the labels start again
            # on each page, so every row you can pick gets one.
            nonlocal labelled_count
            labelled_count += 1
            return label_keys[(labelled_count - 1) % len(label_keys)] if label_keys else ""
        keep_key = (keys.get("keep") or [""])[0]
        rows: list[dict[str, Any]] = []

        with session.lock:
            verdict = session.verdict
            input_spec = dict(session.input) if session.input is not None else None
            expanded = {k: list(v) for k, v in session.expanded.items()}
        items = session.sorted_items()

        max_c = self.config.max_chars()
        judged = verdict is not None or bool(session.lead and session.lead.judges)
        if session.subject.main is not None and judged:
            first_line: look.Line = [look.seg("Keep yours", "bold")]
            comment: look.Line = []
            lines: list[look.Line] = [first_line]
            if verdict is not None:
                if verdict.ok is not None:
                    first_line.append(look.seg(f"  {VERDICT_ICON[verdict.ok]}"))
                    comment = [look.seg(VERDICT_ICON[verdict.ok])]
                if verdict.count > 1:
                    first_line.append(look.seg(f" {ordinal(verdict.count)} time", "bold"))
                    comment.append(look.seg(f" {ordinal(verdict.count)} time", "bold"))
                if verdict.comment:
                    lines.append([look.seg(verdict.comment)])
                rule = str((verdict.data.get("mistake") or {}).get("rule", "")) if verdict.count > 1 else ""
                lines += [[look.seg(x, "italic")] for x in ([rule] if rule else []) + verdict.notes]
            # Verdict icon sits inline on line 1 so it never collides with wrapped notes.
            row_data = self._row("keep", keep_key, lines, [], expanded, "keep", True, max_c)
            row_data["text"] = "Keep yours"
            row_data["comment"] = look.plain([comment])
            rows.append(row_data)

        for item in items:
            if isinstance(item, Candidate):
                lines = [[look.seg(item.display or item.text, "bold")]]
                lines += [look.as_line(x) for x in (item.note, *item.lines) if x]
                comment = [look.seg(x) for x in (" ".join(y for y in (TONE_ICON.get(item.tone, ""), item.tag) if y),) if x]
                rows.append(self._row(item.id, next_label(), lines, comment, expanded, "candidate", True, max_c))
            elif isinstance(item, Info):
                lines = [[look.seg(item.title)]] + [look.as_line(x) for x in (item.note, *item.lines) if x]
                rows.append(self._row(item.id, "", lines, [look.seg(item.tag)] if item.tag else [], expanded, "info", False, max_c))
            elif isinstance(item, Action):
                lines = [[look.seg(item.title, "italic")]]
                if item.note:
                    lines.append(look.as_line(item.note))
                rows.append(self._row(item.id, next_label(), lines, [], expanded, "action", True, max_c))
            elif isinstance(item, Status):
                rows.append(self._row(item.id, "", [[look.seg(item.title, "italic")]], [], expanded, "status", False, max_c))

        self._set_pages(rows, len(label_keys))
        header = self._header(session)
        keys_line = self._keys_line(
            sum(1 for r in rows if r["label"] and r["id"] != "keep"),
            has_input=input_spec is not None and not input_spec.get("live"),
        )
        hints = self.config.hints()
        view: dict[str, Any] = {
            "session": session.id,
            "revision": session.revision,
            "pending": session.pending,
            "header": look.plain(header),
            "subject": session.subject.text,
            "rows": rows,
            "keys": "" if hints == "off" else look.plain([keys_line]),
            "look": {
                "header": header,
                "keys": [] if hints == "off" else keys_line,
                "hints": hints,
            },
        }
        if input_spec is not None:
            view["input"] = input_spec
        return view

    def _header(self, session: Session) -> list[look.Line]:
        """Line 1: what the list does, with your text in bold ("Rewrite
        "I can't sleep""), then the plugin's own part in italic. Line 2: the
        first config problem, if any."""
        lines: list[look.Line] = []
        lead = session.lead
        part = session.call("header", only=lead) if lead else []
        part = part[0] if part else None
        extra = look.as_line(part, "italic") if part else []
        text = lead.subject_text(session.subject) if lead else ""
        if lead and lead.verb and text:
            max_c = self.config.max_chars()
            prefix_w = look.line_width([look.seg(f"{lead.verb} \u201c\u201d")])
            extra_w = (4 + look.line_width(extra)) if extra else 0
            if max_c > 0:
                budget = max_c - prefix_w - extra_w
                if extra and budget < 20:
                    # Put extra on its own line so the quoted text stays readable.
                    shown = look.truncate(text, max(20, max_c - prefix_w))
                    lines.append([look.seg(f"{lead.verb} "), look.seg(f"\u201c{shown}\u201d", "bold")])
                    lines.append(extra)
                else:
                    shown = look.truncate(text, max(20, budget))
                    lines.append([look.seg(f"{lead.verb} "), look.seg(f"\u201c{shown}\u201d", "bold")]
                                 + ([look.seg("    "), *extra] if extra else []))
            else:
                shown = look.truncate(text, 60)
                lines.append([look.seg(f"{lead.verb} "), look.seg(f"\u201c{shown}\u201d", "bold")]
                             + ([look.seg("    "), *extra] if extra else []))
        elif extra:
            lines.append(extra)
        if self.problems:
            more = f" (+{len(self.problems) - 1} more: altype check)" if len(self.problems) > 1 else ""
            where, _, problem = self.problems[0].partition(": ")
            lines.append([look.seg(f"\u26a0\ufe0f {where}: ", "bold"), look.seg(problem + more)])
        return lines

    def _keys_line(self, labelled: int, has_input: bool = False) -> look.Line:
        """Compact key hints: bold keys, italic labels."""
        keys = self.config.keys
        out: look.Line = []

        def add(names: list[Any], what: str = "") -> None:
            for i, name in enumerate(names):
                if i:
                    out.append(look.seg("/", "italic"))
                out.extend(name if isinstance(name, list) else look.key_segments(name))
            out.append(look.seg(f" {what}  " if what else "  ", "italic"))

        if has_input:
            if keys.get("pick"):
                add([keys["pick"][0]], "send")
            if keys.get("close"):
                add([keys["close"][0]], "close")
            if out:
                out[-1] = look.seg(out[-1][0].rstrip(), out[-1][1])
            return out

        up, down = (keys.get("up") or [""])[0], (keys.get("down") or [""])[0]
        if up and down:
            add([look.key_segments(up) + look.key_segments(down)], "move")
        if keys.get("more"):
            add([keys["more"][0]], "more")
        pick: list[Any] = [keys["pick"][0]] if keys.get("pick") else []
        digits = keys.get("pick-label", [])[: max(labelled, 0)]
        if digits:
            pick.append([look.seg(digits[0] if len(digits) == 1 else f"{digits[0]}-{digits[-1]}", "bold")])
        if pick:
            add(pick, "pick")
        if keys.get("close"):
            add([keys["close"][0]], "close")
        if out:
            out[-1] = look.seg(out[-1][0].rstrip(), out[-1][1])
        return out

    @staticmethod
    def _set_pages(rows: list[dict[str, Any]], per_page: int) -> None:
        """Gives each row its "page". A page holds `per_page` labelled rows.
        A status row (loading, a plugin error) is on every page (-1), so
        it is never out of sight. Another row with no label (Keep yours,
        info) goes on the page of the next labelled row, or of the last
        one when none follows."""
        n = 0
        for row in rows:
            labelled = bool(row["label"]) and row["id"] != "keep"
            row["page"] = n // per_page if labelled and per_page > 0 else None
            n += labelled
        following = None
        for row in reversed(rows):
            if row["page"] is None:
                row["page"] = following
            else:
                following = row["page"]
        last = 0
        for row in rows:
            if row["page"] is None:
                row["page"] = last
            last = row["page"]
        for row in rows:
            if row.get("kind") == "status":
                row["page"] = -1

    @staticmethod
    def _row(
        id: str, key: str, lines: list[look.Line], comment: look.Line,
        expanded: dict[str, list[str]], kind: str, pickable: bool, max_width: int = 0,
    ) -> dict[str, Any]:
        more = expanded.get(id)
        all_lines = lines + [[look.seg(x, "italic")] for x in (more or [])]
        plain_lines = [look.plain([line]) for line in all_lines[1:]]  # before wrapping
        if max_width > 0:
            wrapped: list[look.Line] = []
            for line in all_lines:
                wrapped.extend(look.wrap_line(line, max_width))
            all_lines = wrapped
        return {
            "id": id,
            "label": key,  # the key that picks it ("1"), or ""
            "text": look.plain(lines[:1]),
            "comment": look.plain([comment]),
            # Plain text, not wrapped: "look" holds the lines as drawn.
            "lines": plain_lines,
            "expanded": more is not None,
            "kind": kind,
            "pickable": pickable,
            "look": {
                "label": look.label(key) if key else look.BLANK_LABEL,
                "lines": all_lines,
                "comment": comment,
            },
        }


def wait_until_done(altype: Altype, view: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    """Waits for every revision until nothing is pending: for `altype try`
    and tests."""
    end = time.monotonic() + timeout
    while view.get("pending") and time.monotonic() < end:
        view = altype.wait(view["session"], view["revision"], timeout=end - time.monotonic())
    return view
