"""altype serve: the same core over a Unix socket."""

import json
import socket
import threading

import pytest
from test_core import ALL, Slow

from altype.daemon import Server, call


@pytest.fixture
def server(make_altype, tmp_path):
    altype = make_altype({"triggers": {"slow": "F1", "prompted": "F2", "menu": "F3"},
                        "plugins": {"slow": {}, "tagger": {}, "prompted": {}, "menu": {}},
                        "keys": {"close": ["Escape", "Control+g"]}}, plugins=ALL)
    path = tmp_path / "altype.sock"
    srv = Server(path, altype)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield path
    srv.shutdown()
    srv.server_close()


def test_socket_is_private(server):
    assert server.stat().st_mode & 0o077 == 0


def test_open_wait_pick(server):
    Slow.gate.clear()
    assert call("bindings", path=server)["keys"]["close"] == ["Escape", "Control+g"]
    view = call("open", {"request": {"before": "hi"}, "plugin": "slow"}, path=server)
    assert view["pending"]
    Slow.gate.set()
    while view["pending"]:
        view = call("wait", {"session": view["session"], "revision": view["revision"]}, path=server)
    by_text = {r["text"]: r for r in view["rows"]}
    assert set(by_text) == {"Keep yours", "calm down", "Again"}
    result = call("pick", {"session": view["session"], "row": by_text["calm down"]["id"]}, path=server)
    assert result == {"edit": {"mode": "before", "delete": 2, "text": "calm down"}}


def test_submit_rpc(server):
    view = call("open", {"request": {"before": ""}, "plugin": "prompted"}, path=server)
    assert view["input"] == {"prompt": "Ask: "}
    view = call("submit", {"session": view["session"], "text": "hello"}, path=server)
    assert "input" not in view
    assert [r["text"] for r in view["rows"]] == ["ans:hello"]


def test_change_rpc_filters_menu(server):
    view = call("open", {"request": {"before": "hi"}, "plugin": "menu"}, path=server)
    assert view["input"] == {"prompt": "Altype Menu: ", "live": True}
    view = call("change", {"session": view["session"], "text": "pro"}, path=server)
    assert [r["text"] for r in view["rows"]] == ["Prompted"]


def test_reload_cli(server, monkeypatch, capsys):
    import shutil
    import subprocess

    from altype.cli import main

    called = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/fcitx5-remote" if name == "fcitx5-remote" else None)
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, **kw: called.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    assert main(["reload", "--socket", str(server)]) == 0
    assert called == [["/usr/bin/fcitx5-remote", "-r"]]
    assert capsys.readouterr().out.strip() == "reloaded"


def test_errors_are_replies(server):
    with pytest.raises(RuntimeError, match="unknown method 'nope'"):
        call("nope", path=server)
    with pytest.raises(RuntimeError, match="UnknownPlugin: 'nope' is not a plugin"):
        call("open", {"request": {"before": "x"}, "plugin": "nope"}, path=server)
    with pytest.raises(RuntimeError, match="missing param 'row'"):
        call("pick", {"session": "1"}, path=server)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(str(server))
        sock.sendall(b"{not json\n")
        reply = json.loads(sock.makefile().readline())
    assert reply["ok"] is False and reply["error"].startswith("bad JSON")


class _Recorder:
    def __init__(self):
        self.requests = []

    def open(self, request, plugin=""):
        self.requests.append(request)
        return {}


def test_open_fills_missing_window(monkeypatch):
    from altype import daemon, window

    seen = {"title": "Inbox", "app_id": "org.mozilla.firefox", "program": "firefox"}
    monkeypatch.setattr(window, "active", lambda: dict(seen))
    rec = _Recorder()
    # A front end that sends no window (IBus), or an empty one, gets wininfo's.
    daemon.handle(rec, {"method": "open", "params": {"request": {"before": "hi", "app": "rime"}}})
    daemon.handle(rec, {"method": "open", "params": {"request": {"window": {"title": "", "app_id": ""}}}})
    # A front end that knows the window (fcitx5) keeps its own.
    mine = {"title": "notes", "app_id": "kate"}
    daemon.handle(rec, {"method": "open", "params": {"request": {"window": mine}}})
    assert [r["window"] for r in rec.requests] == [seen, seen, mine]


def test_open_without_wininfo_keeps_request(monkeypatch):
    from altype import daemon, window

    monkeypatch.setattr(window, "active", lambda: {})
    rec = _Recorder()
    daemon.handle(rec, {"method": "open", "params": {"request": {"window": {"pid": 3}}}})
    assert rec.requests[0]["window"] == {"pid": 3}
