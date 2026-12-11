"""Command plugins: run any executable or shell pipe as an Altype plugin.

A plugin entry under `plugins:` in config.yaml with `command:` (MCP/ACP style:
command + args + env + protocol) or its shorthand `pipe:` (shell string with
default protocol: text) becomes a CommandPlugin.

Protocols:
- jsonl (default for command): one-shot, JSON object in, JSON Lines out
- text (default for pipe): one-shot, plain text in, whole stdout is one row
- lines: one-shot, plain text in, one row per stdout line
- jsonrpc: long-running JSON-RPC 2.0 server over stdio (MCP/ACP framing)

See docs/command-plugins.org.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import selectors
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import rules, secrets
from .model import Action, Candidate, Info, Item, Status, Subject, Target, Verdict
from .plugin import Plugin
from .session import PluginSession

log = logging.getLogger("altype")

VERSION = 1
PROTOCOLS = ("jsonl", "text", "lines", "jsonrpc")
SCOPES = ("auto", "sentence", "line", "word", "selection")
APPLIES = ("replace", "after", "insert")
RESERVED = frozenset({
    "command", "args", "env", "pipe", "protocol", "scope", "apply",
    "title", "description", "verb", "status", "timeout", "needs_text", "judges", "when", "settings",
})


def error_line(stderr: str, rc: int) -> str:
    """The one line of a failed command's stderr worth showing: the first,
    or if a Python traceback is in it, the traceback's last line (the
    exception), even after other output."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return f"exited with status {rc}"
    if any(line.startswith("Traceback (most recent call last)") for line in lines):
        return lines[-1]
    return lines[0]


def _signal(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Send `sig` to the command and everything it started: `pipe:` runs
    sh -c, and stopping only sh would leave its children running."""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class _Pending:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: str | None = None


class _JsonRpcClient:
    """Long-running newline-delimited JSON-RPC 2.0 subprocess over stdio."""

    def __init__(self, cmd: list[str], cwd: str | None, env: dict[str, str] | None) -> None:
        self._cmd = cmd
        self._cwd = cwd
        self._env = env
        self._proc: subprocess.Popen[bytes] | None = None
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending: dict[int, _Pending] = {}
        self._sessions: dict[str, Callable[[str, dict[str, Any]], None]] = {}
        self._session_calls: dict[str, int] = {}
        self._reader: threading.Thread | None = None
        self._err_lines: list[str] = []

    def start(self, init_params: dict[str, Any], timeout: float) -> dict[str, Any]:
        proc = subprocess.Popen(
            self._cmd,
            cwd=self._cwd,
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # its own process group: see _signal
        )
        self._proc = proc
        self._err_lines.clear()
        self._reader = threading.Thread(target=self._read_loop, args=(proc,), daemon=True)
        self._reader.start()
        threading.Thread(target=self._read_err, args=(proc,), daemon=True).start()
        res = self.request("initialize", init_params, timeout=timeout)
        return res if isinstance(res, dict) else {}

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def register_session(self, session_id: str, on_event: Callable[[str, dict[str, Any]], None]) -> None:
        # Calls for one session can overlap (a follow-up picked while another
        # call is still running), so count them: the callback stays until the
        # last call ends, or rows for the later call would go nowhere.
        with self._lock:
            self._sessions[session_id] = on_event
            self._session_calls[session_id] = self._session_calls.get(session_id, 0) + 1

    def unregister_session(self, session_id: str) -> None:
        with self._lock:
            left = self._session_calls.get(session_id, 0) - 1
            if left > 0:
                self._session_calls[session_id] = left
                return
            self._session_calls.pop(session_id, None)
            self._sessions.pop(session_id, None)

    def _send(self, msg: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("server is not running")
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            proc.stdin.write(data)
            proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(msg)
        except (OSError, RuntimeError):
            pass

    def request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float,
        cancel_check: Callable[[], bool] | None = None,
        on_cancel: Callable[[], None] | None = None,
    ) -> Any:
        req_id = next(self._ids)
        waiter = _Pending()
        with self._lock:
            self._pending[req_id] = waiter
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            deadline = time.monotonic() + timeout
            while True:
                if cancel_check is not None and cancel_check():
                    if on_cancel is not None:
                        on_cancel()
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if on_cancel is not None:
                        on_cancel()
                    raise TimeoutError(f"timed out after {timeout:g}s")
                if waiter.event.wait(timeout=min(0.1, remaining)):
                    break
            if waiter.error is not None:
                raise RuntimeError(waiter.error)
            return waiter.result
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

    def _read_loop(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.debug("jsonrpc plugin ignoring non-JSON line: %s", line[:120])
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    req_id = msg["id"]
                    with self._lock:
                        waiter = self._pending.get(req_id)
                    if waiter is not None:
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            waiter.error = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        else:
                            waiter.result = msg.get("result")
                        waiter.event.set()
                elif msg.get("method") in ("altype/row", "altype/input", "altype/clear"):
                    method = str(msg["method"])
                    params = msg.get("params") or {}
                    sid = str(params.get("session") or "")
                    if sid and isinstance(params, dict):
                        with self._lock:
                            cb = self._sessions.get(sid)
                        if cb is not None:
                            cb(method, params)
        finally:
            err_msg = self._err_lines[0] if self._err_lines else "server closed connection"
            with self._lock:
                for waiter in self._pending.values():
                    if not waiter.event.is_set():
                        waiter.error = err_msg
                        waiter.event.set()

    def _read_err(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if line and len(self._err_lines) < 20:
                    self._err_lines.append(line)
        except OSError:
            pass

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None and proc.poll() is None:
                data = b'{"jsonrpc":"2.0","method":"shutdown"}\n'
                with self._write_lock:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                    proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            CommandPlugin._stop(proc)
        if self._reader is not None:
            self._reader.join(timeout=1.0)
            self._reader = None


class CommandPlugin(Plugin):
    """A plugin backed by an external command or its `pipe:` shorthand."""

    def __init__(self, settings: dict[str, Any], folder: Path | None = None) -> None:
        super().__init__(settings, folder)
        self.title = str(settings.get("title") or "")
        self.description = str(settings.get("description") or "")
        self.verb = str(settings.get("verb") or "")
        self.apply = str(settings.get("apply") or "replace")
        self.needs_text = bool(settings.get("needs_text", True))
        self.judges = bool(settings.get("judges", False))
        self._rpc: _JsonRpcClient | None = None
        self._rpc_lock = threading.Lock()
        self._rpc_sessions = itertools.count(1)
        self._session_tokens: dict[int, str] = {}

    def _is_pipe(self) -> bool:
        return "pipe" in self.settings

    def _protocol(self) -> str:
        default = "text" if self._is_pipe() else "jsonl"
        return str(self.settings.get("protocol") or default)

    def _scope(self) -> str:
        return str(self.settings.get("scope") or "auto")

    def _target_name(self, scope: str | None = None) -> str:
        s = scope or self._scope()
        return "main" if s == "auto" else s

    def _timeout(self) -> float:
        raw = self.settings.get("timeout", 15)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return -1.0

    def _argv(self) -> tuple[list[str] | str, bool] | None:
        if self._is_pipe():
            pipe = self.settings.get("pipe")
            if isinstance(pipe, str) and pipe.strip():
                return pipe, True
            return None
        cmd = self.settings.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        args = self.settings.get("args", [])
        if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
            return None
        prog = str(self.path(cmd)) if ("/" in cmd or cmd.startswith("~")) else cmd
        return [prog, *args], False

    def _env(self) -> dict[str, str] | None:
        extra = self.settings.get("env")
        if not isinstance(extra, dict) or not extra:
            return None
        merged = dict(os.environ)
        for k, v in extra.items():
            merged[str(k)] = str(v)
        return merged

    def _extra_settings(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        src = settings if settings is not None else self.settings
        raw = src.get("settings")
        out = dict(raw) if isinstance(raw, dict) else {}
        if settings is not None:
            for k, v in settings.items():
                if k not in RESERVED:
                    out[k] = v
        return out

    def check(self) -> list[str]:
        problems: list[str] = []
        for k in self.settings:
            if k not in RESERVED:
                problems.append(f"{self.name}: unknown key {k!r}{rules.did_you_mean(k, RESERVED)} (put plugin-specific keys under settings:)")
        if "settings" in self.settings and not isinstance(self.settings["settings"], dict):
            problems.append(f"{self.name}: settings: must be a mapping")
        if "command" in self.settings and "pipe" in self.settings:
            problems.append(f"{self.name}: set either command: or pipe:, not both")
        spec = self._argv()
        if spec is None:
            if self._is_pipe():
                problems.append(f"{self.name}: pipe: must be a non-empty command string")
            else:
                problems.append(f"{self.name}: command: must be a program string (with optional args: list of strings)")
        else:
            cmd, use_shell = spec
            if not use_shell:
                assert isinstance(cmd, list)
                prog = cmd[0]
                if "/" in prog:
                    p = Path(prog)
                    if not p.is_file():
                        problems.append(f"{self.name}: command not found: {prog}")
                    elif not os.access(p, os.X_OK):
                        problems.append(f"{self.name}: command is not executable: {prog}")
                elif shutil.which(prog) is None:
                    problems.append(f"{self.name}: command not found in PATH: {prog}")
        if "env" in self.settings and not isinstance(self.settings["env"], dict):
            problems.append(f"{self.name}: env: must be a mapping of name: value")
        proto = self._protocol()
        if proto not in PROTOCOLS:
            problems.append(f"{self.name}: protocol: must be one of {', '.join(PROTOCOLS)} (got {proto!r})")
        if proto == "jsonrpc" and self._is_pipe():
            problems.append(f"{self.name}: protocol: jsonrpc requires command:, not pipe:")
        scope = self._scope()
        if scope not in SCOPES:
            problems.append(f"{self.name}: scope: must be one of {', '.join(SCOPES)} (got {scope!r})")
        apply_mode = str(self.settings.get("apply") or "replace")
        if apply_mode not in APPLIES:
            problems.append(f"{self.name}: apply: must be one of {', '.join(APPLIES)} (got {apply_mode!r})")
        if "description" in self.settings and not isinstance(self.settings["description"], str):
            problems.append(f"{self.name}: description: must be a string")
        if self._timeout() <= 0:
            problems.append(f"{self.name}: timeout: must be a positive number")
        return problems

    # -- lifecycle (used by protocol: jsonrpc) -------------------------------

    def _ensure_rpc(self) -> _JsonRpcClient:
        with self._rpc_lock:
            if self._rpc is not None and self._rpc.alive():
                return self._rpc
            if self._rpc is not None:
                self._rpc.stop()
                self._rpc = None
            spec = self._argv()
            if spec is None or spec[1]:
                raise RuntimeError("protocol: jsonrpc requires command:")
            cmd = spec[0]
            assert isinstance(cmd, list)
            client = _JsonRpcClient(cmd, str(self.folder) if self.folder.is_dir() else None, self._env())
            timeout = self._timeout() if self._timeout() > 0 else 15.0
            caps = client.start({"v": VERSION, "name": self.name, "settings": self._extra_settings()}, timeout=timeout)
            if not self.title and caps.get("title"):
                self.title = str(caps["title"])
            if not self.description and caps.get("description"):
                self.description = str(caps["description"])
            if not self.verb and caps.get("verb"):
                self.verb = str(caps["verb"])
            if "apply" not in self.settings and caps.get("apply") in APPLIES:
                self.apply = str(caps["apply"])
            if "needs_text" not in self.settings and "needs_text" in caps:
                self.needs_text = bool(caps["needs_text"])
            if "judges" not in self.settings and "judges" in caps:
                self.judges = bool(caps["judges"])
            self._rpc = client
            return client

    def setup(self, altype: Any) -> None:
        if self._protocol() != "jsonrpc" or self.check():
            return
        self._ensure_rpc()

    def teardown(self) -> None:
        with self._rpc_lock:
            if self._rpc is not None:
                self._rpc.stop()
                self._rpc = None
        self._session_tokens.clear()

    # -- session hooks -------------------------------------------------------

    def _status(self) -> str | None:
        if "status" in self.settings:
            return str(self.settings.get("status") or "") or None
        return f"{self.title or self.name}..."

    def open(self, s: PluginSession) -> None:
        if blocked := s.config.never_send(s.place):
            s.add(Info(f"{self.name}: not sent (never_send rule {blocked!r} matches here)"))
            return
        if s.ai.dry_run:
            self._dry_run(s)
            return
        status = self._status()
        if self._protocol() == "jsonrpc":
            s.spawn(self._run_rpc, status=status)
        else:
            s.spawn(self._run, status=status)

    def submit(self, s: PluginSession, text: str) -> None:
        if self._protocol() != "jsonrpc" or s.ai.dry_run:
            return
        if blocked := s.config.never_send(s.place):
            s.add(Info(f"{self.name}: not sent (never_send rule {blocked!r} matches here)"))
            return
        s.spawn(self._run_rpc_submit, text, status=self._status())

    def action(self, s: PluginSession, item: Item) -> None:
        if self._protocol() != "jsonrpc" or s.ai.dry_run or not isinstance(item, Action):
            return
        if blocked := s.config.never_send(s.place):
            s.add(Info(f"{self.name}: not sent (never_send rule {blocked!r} matches here)"))
            return
        s.spawn(self._run_rpc_action, item, status=self._status())

    def closed(self, s: PluginSession, how: str) -> None:
        if self._protocol() != "jsonrpc":
            return
        sid = self._session_tokens.pop(id(s), None)
        if sid and self._rpc is not None and self._rpc.alive():
            self._rpc.notify("altype/close", {"session": sid, "how": how})

    def _dry_run(self, s: PluginSession) -> None:
        """--dry-run: run nothing, keep what the command would get. Altype
        cannot see where a command sends its input, so it may leave the machine."""
        spec = self._argv()
        if spec is None:
            s.add(Info(f"{self.name}: invalid command or pipe setting"))
            return
        cmd, _ = spec
        if self._protocol() == "jsonrpc":
            data = json.dumps({"method": "altype/open", "params": self._request_doc(s)}, ensure_ascii=False)
        else:
            data = self._payload(s).decode("utf-8")
        s.ai.note_sent({
            "to": "command",
            "plugin": self.name,
            "command": cmd if isinstance(cmd, str) else " ".join(cmd),
            "protocol": self._protocol(),
            "text": data,
        })
        s.add(Info(f"{self.name}: dry run, command not run"))

    def details(self, s: PluginSession, item: Item | None) -> list[str] | None:
        if self._protocol() != "jsonrpc":
            return None
        try:
            client = self._ensure_rpc()
        except Exception:
            return None
        sid = self._session_tokens.get(id(s), "")
        row_doc: dict[str, Any] | None = None
        if item is not None:
            row_doc = {
                "id": item.id,
                "text": item.text if isinstance(item, Candidate) else getattr(item, "title", ""),
                "data": dict(item.data),
            }
        timeout = self._timeout() if self._timeout() > 0 else 15.0
        try:
            res = client.request("altype/details", {"session": sid, "row": row_doc}, timeout=timeout)
        except Exception as e:
            return [f"{self.name}: {e}"]
        if isinstance(res, dict) and isinstance(res.get("lines"), list):
            return [str(x) for x in res["lines"]]
        return None

    def _base(self, s: PluginSession) -> Target | None:
        """The target the request's text comes from (the plugin's scope)."""
        return self._scope_target(s.subject)

    def _scope_target(self, subject: Subject) -> Target | None:
        name = self._target_name()
        return subject.main if name == "main" else getattr(subject, name, None)

    def subject_text(self, subject: Subject) -> str:
        target = self._scope_target(subject)
        return target.text if target is not None else subject.text

    def _request_doc(self, s: PluginSession) -> dict[str, Any]:
        scope = self._scope()
        target_obj = self._base(s)
        text = target_obj.text if target_obj is not None else s.subject.text
        req = s.subject.request
        patterns = s.subject.settings.mask_secrets
        return {
            "v": VERSION,
            "text": secrets.mask(text, patterns=patterns),
            "scope": scope,
            "before": secrets.mask(req.before, patterns=patterns),
            "selection": secrets.mask(req.selection, patterns=patterns),
            "composing": secrets.mask(req.composing, patterns=patterns),
            "app": req.app,
            # The window as the front end saw it, one string per field (not
            # the lists rules match against). Titles can hold secrets too.
            "window": {
                str(k): secrets.mask(v, patterns=patterns) if isinstance(v, str) else v
                for k, v in (req.window or {}).items()
            },
            "settings": self._extra_settings(s.settings),
        }

    def _payload(self, s: PluginSession) -> bytes:
        doc = self._request_doc(s)
        if self._protocol() != "jsonl":
            # One line of text ends in a newline, as Unix tools (tac, wc, read) expect.
            return (str(doc["text"]) + "\n").encode("utf-8")
        return (json.dumps(doc, ensure_ascii=False) + "\n").encode("utf-8")

    def _apply_target(self, s: PluginSession, apply_mode: str, raw_scope: str) -> Target | str:
        if apply_mode == "insert":
            return Target("", "before", 0)
        if apply_mode == "after":
            sel = s.subject.selection
            if sel is not None and sel.mode == "selection":
                gap = "" if not sel.text or sel.text[-1].isspace() else " "
                return Target(sel.text, "selection", 0, prefix=sel.text + gap)
            composing = s.request.composing
            before = s.request.before + composing
            gap = "" if not before or before[-1].isspace() else " "
            if composing:
                # Commit the composing text first, so the answer lands after
                # it. Typed at the cursor, it would land before the preedit.
                return Target("", "composing", 0, prefix=composing + gap)
            return Target("", "before", 0, prefix=gap)
        return self._target_name(raw_scope if raw_scope in SCOPES else self._scope())

    def _emit_obj(self, s: PluginSession, obj: dict[str, Any]) -> bool:
        if "verdict" in obj and isinstance(obj["verdict"], dict):
            v = obj["verdict"]
            ok = v.get("ok")
            if ok is not None:
                ok = bool(ok)
            s.set_verdict(Verdict(ok=ok, comment=str(v.get("comment") or v.get("summary") or "")))
            return True
        if "action" in obj:
            s.add(Action(
                title=str(obj.get("title") or obj["action"]),
                action=str(obj["action"]),
                note=str(obj.get("note") or ""),
                group=str(obj.get("group") or "action"),
                data=dict(obj["data"]) if isinstance(obj.get("data"), dict) else {},
            ))
            return True
        if "info" in obj:
            lines = [str(x) for x in obj.get("lines") or []]
            s.add(Info(
                title=str(obj["info"]),
                note=str(obj.get("note") or ""),
                tag=str(obj.get("tag") or ""),
                lines=lines,
                data=dict(obj["data"]) if isinstance(obj.get("data"), dict) else {},
            ))
            return True
        if "text" in obj:
            target: Target | str
            if "replace" in obj:
                part = self._part(s, obj["replace"])
                if isinstance(part, str):
                    s.add(Info(f"{self.name}: {part}"))
                    return False
                target = part
            else:
                raw_apply = str(obj.get("apply") or self.apply)
                apply_mode = raw_apply if raw_apply in APPLIES else self.apply
                raw_scope = str(obj.get("scope") or self._scope())
                target = self._apply_target(s, apply_mode, raw_scope)
            lines = [str(x) for x in obj.get("lines") or []]
            s.add(Candidate(
                text=str(obj["text"]),
                target=target,
                display=str(obj.get("display") or ""),
                note=str(obj.get("note") or ""),
                tag=str(obj.get("tag") if "tag" in obj else self.name),
                tone=str(obj.get("tone") or ""),
                lines=lines,
                group=str(obj.get("group") or "new"),
                data=dict(obj["data"]) if isinstance(obj.get("data"), dict) else {},
            ))
            return True
        return False

    def _part(self, s: PluginSession, span: Any) -> Target | str:
        """The target for a row's "replace": [start, end], counted in
        characters (code points) of the request's text; or why it cannot be."""
        if not (isinstance(span, list) and len(span) == 2
                and all(isinstance(n, int) and not isinstance(n, bool) for n in span)):
            return "replace: must be [start, end], two whole numbers"
        base = self._base(s)
        if base is None:
            return "replace: no text to replace here"
        if secrets.mask(base.text, patterns=s.subject.settings.mask_secrets) != base.text:
            # The plugin saw masked text, so its positions do not match yours.
            return "replace: not possible here, a secret in your text was masked"
        part = base.sub(span[0], span[1])
        if part is None:
            return f"replace: {span} is outside the text ({len(base.text)} characters)"
        return part

    def _emit_line(self, s: PluginSession, line: str, proto: str) -> bool:
        stripped = line.strip()
        if not stripped:
            return False
        if proto == "jsonl":
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as e:
                s.add(Info(f"{self.name}: invalid JSON: {e.msg}"))
                return False
            return self._emit_obj(s, obj) if isinstance(obj, dict) else False
        s.add(Candidate(text=stripped, target=self._apply_target(s, self.apply, self._scope()), tag=self.name))
        return True

    def _clear_rows(self, s: PluginSession) -> None:
        s.remove(*[i for i in s.items if i.plugin == self.name and not isinstance(i, Status)])

    def _handle_rpc_event(self, s: PluginSession, method: str, params: dict[str, Any]) -> None:
        if method == "altype/row":
            row = params.get("row")
            if isinstance(row, dict):
                self._emit_obj(s, row)
        elif method == "altype/input":
            prompt = params.get("prompt")
            s.set_input(None if prompt is None else str(prompt), live=bool(params.get("live", False)))
        elif method == "altype/clear":
            self._clear_rows(s)

    def _apply_rpc_result(self, s: PluginSession, res: Any) -> None:
        if not isinstance(res, dict):
            return
        if res.get("clear"):
            self._clear_rows(s)
        if isinstance(res.get("rows"), list):
            for row in res["rows"]:
                if isinstance(row, dict):
                    self._emit_obj(s, row)
        if "input" in res:
            inp = res["input"]
            if inp is None:
                s.set_input(None)
            elif isinstance(inp, dict):
                prompt = inp.get("prompt")
                s.set_input(None if prompt is None else str(prompt), live=bool(inp.get("live", False)))
            elif isinstance(inp, str):
                s.set_input(inp)

    def _call_rpc(self, s: PluginSession, method: str, params: dict[str, Any]) -> None:
        try:
            client = self._ensure_rpc()
        except Exception as e:
            s.add(Info(f"{self.name}: {e}"))
            return
        sid = str(params["session"])
        timeout = self._timeout() if self._timeout() > 0 else 15.0
        client.register_session(sid, lambda m, p: self._handle_rpc_event(s, m, p))
        try:
            res = client.request(
                method,
                params,
                timeout=timeout,
                cancel_check=lambda: s.closed,
                on_cancel=lambda: client.notify("altype/cancel", {"session": sid}),
            )
            self._apply_rpc_result(s, res)
        except Exception as e:
            if not s.closed:
                s.add(Info(f"{self.name}: {e}"))
        finally:
            client.unregister_session(sid)

    def _run_rpc(self, s: PluginSession) -> None:
        sid = str(next(self._rpc_sessions))
        self._session_tokens[id(s)] = sid
        self._call_rpc(s, "altype/open", {"session": sid, **self._request_doc(s)})

    def _run_rpc_submit(self, s: PluginSession, text: str) -> None:
        sid = self._session_tokens.get(id(s))
        if sid is None:
            sid = str(next(self._rpc_sessions))
            self._session_tokens[id(s)] = sid
        patterns = s.subject.settings.mask_secrets
        self._call_rpc(s, "altype/submit", {
            "session": sid,
            "text": secrets.mask(text, patterns=patterns),
            "settings": self._extra_settings(s.settings),
        })

    def _run_rpc_action(self, s: PluginSession, item: Action) -> None:
        sid = self._session_tokens.get(id(s))
        if sid is None:
            sid = str(next(self._rpc_sessions))
            self._session_tokens[id(s)] = sid
        self._call_rpc(s, "altype/action", {
            "session": sid,
            "action": item.action,
            "row": {"id": item.id, "title": item.title, "data": dict(item.data)},
            "settings": self._extra_settings(s.settings),
        })

    def _run(self, s: PluginSession) -> None:
        spec = self._argv()
        if spec is None:
            s.add(Info(f"{self.name}: invalid command or pipe setting"))
            return
        cmd, use_shell = spec
        proto = self._protocol()
        stream_lines = proto in ("jsonl", "lines")
        timeout = self._timeout()
        if timeout <= 0:
            timeout = 15.0
        payload = self._payload(s)

        try:
            proc = subprocess.Popen(
                cmd,
                shell=use_shell,
                cwd=str(self.folder) if self.folder.is_dir() else None,
                env=self._env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # its own process group: see _signal
            )
        except OSError as e:
            s.add(Info(f"{self.name}: {e.strerror or e}"))
            return

        def feed() -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(payload)
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        threading.Thread(target=feed, daemon=True).start()

        assert proc.stdout is not None and proc.stderr is not None
        out_fd = proc.stdout.fileno()
        err_fd = proc.stderr.fileno()
        os.set_blocking(out_fd, False)
        os.set_blocking(err_fd, False)

        sel = selectors.DefaultSelector()
        sel.register(out_fd, selectors.EVENT_READ, "out")
        sel.register(err_fd, selectors.EVENT_READ, "err")

        out_buf = bytearray()
        err_buf = bytearray()
        emitted = False
        timed_out = False
        deadline = time.monotonic() + timeout

        try:
            while sel.get_map():
                if s.closed:
                    self._stop(proc)
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    self._stop(proc)
                    break
                for key, _ in sel.select(timeout=min(0.1, remaining)):
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        sel.unregister(key.fd)
                        continue
                    if key.data == "out":
                        out_buf.extend(chunk)
                        if stream_lines:
                            while (nl := out_buf.find(b"\n")) != -1:
                                raw = bytes(out_buf[:nl])
                                del out_buf[: nl + 1]
                                if self._emit_line(s, raw.decode("utf-8", errors="replace"), proto):
                                    emitted = True
                    else:
                        if len(err_buf) < 16384:
                            err_buf.extend(chunk)
        finally:
            sel.close()
            try:
                proc.stdout.close()
                proc.stderr.close()
            except OSError:
                pass

        if s.closed:
            self._stop(proc)
            return

        if timed_out:
            s.add(Info(f"{self.name}: timed out after {timeout:g}s"))
            return

        try:
            rc = proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            self._stop(proc)
            rc = proc.returncode or -1

        tail = out_buf.decode("utf-8", errors="replace")
        if not stream_lines:
            text = tail.rstrip("\r\n")
            if text:
                s.add(Candidate(text=text, target=self._apply_target(s, self.apply, self._scope()), tag=self.name))
                emitted = True
        elif tail.strip():
            if self._emit_line(s, tail, proto):
                emitted = True

        if rc != 0 and not emitted:
            s.add(Info(f"{self.name}: {error_line(err_buf.decode('utf-8', errors='replace'), rc)}"))

    @staticmethod
    def _stop(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            _signal(proc, signal.SIGKILL)  # children it left behind, if any
            return
        _signal(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            _signal(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
