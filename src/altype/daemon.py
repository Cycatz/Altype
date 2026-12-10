"""altype serve: the core on a Unix socket, for front ends in other languages.

One JSON request per connection, one JSON reply, each on one line:

    -> {"v": 1, "method": "open", "params": {"request": {...}, "plugin": "rewrite"}}
    <- {"ok": true, "result": {...the View...}}
    <- {"ok": false, "error": "..."}

Methods and their params (all results are what Altype returns):
    bindings  {}
    check     {}
    open      {"request": {before, selection, composing, app, window}, "plugin"}
              (no window, or an empty one: the daemon asks wininfo)
    wait      {"session", "revision", "timeout"}       long poll: returns at the next revision
    more      {"session", "row"}
    less      {"session", "row"}
    pick      {"session", "row"}
    submit    {"session", "text"}
    change    {"session", "text"}
    close     {"session", "how"}
"""

from __future__ import annotations

import json
import logging
import os
import socketserver
from pathlib import Path
from typing import Any

from . import secrets, window
from .core import Altype

log = logging.getLogger("altype")
VERSION = 1


def socket_path() -> Path:
    """ALTYPE_SOCK, else $XDG_RUNTIME_DIR/altype.sock."""
    env = os.environ.get("ALTYPE_SOCK")
    if env:
        return Path(env)
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "altype.sock"


def handle(altype: Altype, message: dict[str, Any]) -> dict[str, Any]:
    if message.get("v", VERSION) != VERSION:
        return {"ok": False, "error": f"protocol version {message.get('v')} is not {VERSION}"}
    method = message.get("method")
    p = message.get("params") or {}
    req = p.get("request") or {}
    log.info("%s %s", method, {k: v for k, v in {
        "plugin": p.get("plugin"), "session": p.get("session"), "row": p.get("row"),
        "before": len(str(req.get("before", ""))) if req else None,
        "selection": bool(req.get("selection")) if req else None,
        "primary": bool(req.get("primary")) if req else None,
        "clipboard": bool(req.get("clipboard")) if req else None,
        "program": (req.get("window") or {}).get("program") if req else None,
    }.items() if v not in (None, "")})
    try:
        if method == "bindings":
            result: Any = altype.bindings()
        elif method == "check":
            result = {"problems": altype.check()}
        elif method == "open":
            request = dict(p.get("request") or {})
            if not window.known(request.get("window")):
                request["window"] = window.active() or request.get("window") or {}
            result = altype.open(request, str(p.get("plugin") or ""))
        elif method == "wait":
            result = altype.wait(str(p["session"]), int(p.get("revision", 0)), min(float(p.get("timeout", 10)), 30.0))
        elif method in ("more", "less", "pick"):
            result = getattr(altype, method)(str(p["session"]), str(p["row"]))
        elif method in ("submit", "change"):
            result = getattr(altype, method)(str(p["session"]), str(p["text"]))
        elif method == "close":
            result = altype.close(str(p["session"]), str(p.get("how") or "esc"))
        else:
            return {"ok": False, "error": f"unknown method {method!r}"}
    except KeyError as e:
        return {"ok": False, "error": f"missing param {e.args[0]!r}"}
    except Exception as e:
        log.exception("%s failed", method)
        return {"ok": False, "error": secrets.mask(f"{e.__class__.__name__}: {e}")}
    return {"ok": True, "result": result}


class Handler(socketserver.StreamRequestHandler):
    server: Server

    def handle(self) -> None:
        line = self.rfile.readline(1 << 20)
        if not line.strip():
            return
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("not an object")
        except ValueError as e:
            reply: dict[str, Any] = {"ok": False, "error": f"bad JSON: {e}"}
        else:
            reply = handle(self.server.altype, message)
        try:
            self.wfile.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass  # the front end moved on (a newer request, or the list closed)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: Path, altype: Altype) -> None:
        self.altype = altype
        if path.exists() or path.is_symlink():
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        old = os.umask(0o077)  # only you can talk to it: it sees what you type
        try:
            super().__init__(str(path), Handler)
        finally:
            os.umask(old)


def call(method: str, params: dict[str, Any] | None = None, path: Path | None = None, timeout: float = 40) -> Any:
    """A client call: for tests and scripts."""
    import socket

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path or socket_path()))
        sock.sendall(json.dumps({"v": VERSION, "method": method, "params": params or {}}).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data)
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error"))
    return reply["result"]


def serve(path: Path | None = None, altype: Altype | None = None) -> None:
    path = path or socket_path()
    altype = altype or Altype()
    with Server(path, altype) as server:
        log.info("altype listening on %s", path)
        try:
            server.serve_forever()
        finally:
            altype.shutdown()
            path.unlink(missing_ok=True)
