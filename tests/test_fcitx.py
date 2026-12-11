"""fcitx5-altype end to end: a private fcitx5 with the module, a private
D-Bus, and a altype daemon with the fake plugins from test_core. This test
plays the app: it talks to fcitx's D-Bus frontend like a toolkit does, sends
keys, and reads back the list fcitx draws and the text it commits.

Skipped unless fcitx5 is installed and the module is built
(cmake -S fcitx5-altype -B fcitx5-altype/build && cmake --build fcitx5-altype/build).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from test_core import ALL, Slow

from altype.daemon import Server

jeepney = pytest.importorskip("jeepney")
from jeepney import DBusAddress, MatchRule, message_bus, new_method_call  # noqa: E402
from jeepney.io.blocking import open_dbus_connection  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "fcitx5-altype" / "build"
pytestmark = pytest.mark.skipif(
    not shutil.which("fcitx5") or not (BUILD / "altype.so").exists() or not shutil.which("dbus-daemon"),
    reason="needs fcitx5, dbus-daemon, and the built module",
)

IM = "org.fcitx.Fcitx.InputMethod1"
IC = "org.fcitx.Fcitx.InputContext1"
CAP_SURROUNDING = 1 << 6
CAP_CLIENT_PANEL = 1 << 39
ALT = 1 << 3
KEYS = {"slash": 0x2F, "Return": 0xFF0D, "Escape": 0xFF1B, "BackSpace": 0xFF08,
        "Down": 0xFF54, "Up": 0xFF52, "Right": 0xFF53, "Left": 0xFF51,
        "Page_Down": 0xFF56, "Page_Up": 0xFF55,
        "0": 0x30, "1": 0x31, "2": 0x32, "a": 0x61, "h": 0x68, "i": 0x69, "o": 0x6F,
        "p": 0x70, "r": 0x72, "s": 0x73, "x": 0x78,
        "question": 0x3F, "F1": 0xFFBE, "F2": 0xFFBF, "F3": 0xFFC0, "F4": 0xFFC1}


@pytest.fixture
def bus(tmp_path):
    proc = subprocess.Popen(
        ["dbus-daemon", "--config-file=/usr/share/dbus-1/session.conf", "--nofork", "--print-address=1",
         f"--address=unix:path={tmp_path}/bus"],
        stdout=subprocess.PIPE, text=True,
    )
    address = proc.stdout.readline().strip()
    yield address
    proc.terminate()
    proc.wait(5)
    proc.stdout.close()


@pytest.fixture
def stack(bus, tmp_path, make_altype):
    """The daemon (in this process) and fcitx5 (a child) on the private bus."""
    altype = make_altype({
        "triggers": {"upper": ["Alt+slash"], "slow": ["F1"], "prompted": ["F2"], "menu": ["F3"]},
        "plugins": {"upper": {}, "slow": {}, "tagger": {}, "prompted": {}, "menu": {}},
    }, plugins=ALL)
    sock = tmp_path / "altype.sock"
    server = Server(sock, altype)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    addon = tmp_path / "data" / "fcitx5" / "addon"
    addon.mkdir(parents=True)
    shutil.copy(BUILD / "altype.conf", addon / "altype.conf")
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env.update(DBUS_SESSION_BUS_ADDRESS=bus, XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CONFIG_HOME=str(tmp_path / "config"), ALTYPE_SOCK=str(sock))
    log = open(tmp_path / "fcitx.log", "w")
    fcitx = subprocess.Popen(
        ["fcitx5", "--disable=all", "--enable=dbus,dbusfrontend,keyboard,altype"],
        env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    client = Client(bus)
    try:
        client.wait_for_fcitx()
        yield client
    finally:
        client.close()
        fcitx.terminate()
        fcitx.wait(5)
        log.close()
        server.shutdown()
        server.server_close()
        if os.environ.get("ALTYPE_SHOW_FCITX_LOG"):
            print((tmp_path / "fcitx.log").read_text())


class Client:
    """An app with one input field, talking to fcitx like a toolkit does."""

    def __init__(self, address: str) -> None:
        self.conn = open_dbus_connection(bus=address)
        self.signals: list[tuple[str, tuple]] = []
        rule = MatchRule(type="signal", interface=IC)
        self.conn.send_and_get_reply(message_bus.AddMatch(rule))
        self.queue = self.conn.filter(rule, bufsize=1000).__enter__()  # the deque signals land in
        self.ic: DBusAddress | None = None

    def wait_for_fcitx(self) -> None:
        end = time.monotonic() + 15
        while time.monotonic() < end:
            reply = self.conn.send_and_get_reply(message_bus.NameHasOwner("org.fcitx.Fcitx5"))
            if reply.body[0]:
                break
            time.sleep(0.1)
        im = DBusAddress("/org/freedesktop/portal/inputmethod", bus_name="org.fcitx.Fcitx5", interface=IM)
        reply = self.conn.send_and_get_reply(new_method_call(im, "CreateInputContext", "a(ss)", ([("program", "test")],)))
        path = reply.body[0]
        self.ic = DBusAddress(path, bus_name="org.fcitx.Fcitx5", interface=IC)
        self.call("SetCapability", "t", (CAP_SURROUNDING | CAP_CLIENT_PANEL,))
        self.call("FocusIn")

    def call(self, method: str, signature: str = "", body: tuple = ()) -> tuple:
        return self.conn.send_and_get_reply(new_method_call(self.ic, method, signature, body)).body

    def reload_config(self) -> None:
        ctrl = DBusAddress("/controller", bus_name="org.fcitx.Fcitx5", interface="org.fcitx.Fcitx.Controller1")
        self.conn.send_and_get_reply(new_method_call(ctrl, "ReloadConfig"))

    def surrounding(self, text: str, cursor: int | None = None, anchor: int | None = None) -> None:
        cursor = len(text) if cursor is None else cursor
        self.call("SetSurroundingText", "suu", (text, cursor, cursor if anchor is None else anchor))

    def key(self, name: str, state: int = 0) -> bool:
        sym = KEYS[name]
        handled = self.call("ProcessKeyEvent", "uuubu", (sym, 0, state, False, 0))[0]
        self.call("ProcessKeyEvent", "uuubu", (sym, 0, state, True, 0))
        return handled

    def collect(self, until, timeout: float = 5) -> None:
        """Reads signals until `until(self)` is true."""
        end = time.monotonic() + timeout
        while not until(self):
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"signals so far: {self.signals}")
            try:
                msg = self.conn.recv_until_filtered(self.queue, timeout=left)
            except TimeoutError:
                continue
            self.signals.append((msg.header.fields[3], msg.body))  # 3: member

    def ui(self) -> dict | None:
        """The last list fcitx drew, or None."""
        for member, body in reversed(self.signals):
            if member == "UpdateClientSideUI":
                pre, cur, aux_up, aux_down, cands, index, *_ = body
                return {
                    "preedit": "".join(t for t, _ in pre),
                    "cursor": cur,
                    "header": "".join(t for t, _ in aux_up),
                    "keys": "".join(t for t, _ in aux_down),
                    "rows": [(label, text) for label, text in cands],
                    "index": index,
                }
        return None

    def wait_rows(self, check, timeout: float = 5) -> dict:
        self.collect(lambda c: (u := c.ui()) is not None and check(u), timeout)
        return self.ui()

    def edits(self) -> list[tuple]:
        return [(m, b) for m, b in self.signals if m in ("CommitString", "DeleteSurroundingText", "ForwardKey")]

    def close(self) -> None:
        self.conn.close()


def texts(ui: dict) -> list[str]:
    # fcitx puts a row's comment after its text, with a space.
    return [text.split("\n")[0].strip() for _label, text in ui["rows"]]


def test_open_pick_and_replace(stack):
    stack.surrounding("Hello. hi there")
    assert stack.key("slash", ALT)  # the module eats its key
    ui = stack.wait_rows(lambda u: "HI THERE" in texts(u))  # the last sentence only
    assert ui["rows"][0][0] == "1  "
    assert ui["keys"] == ""  # keys placed at bottom by default
    assert texts(ui)[-1].endswith("Esc close")
    assert stack.key("1")
    stack.collect(lambda c: any(m == "CommitString" for m, _ in c.edits()))
    assert stack.edits() == [("DeleteSurroundingText", (-8, 8)), ("CommitString", ("HI THERE",))]


def test_slow_rows_arrive_and_keep_closes(stack):
    Slow.gate.clear()
    stack.surrounding("too loud")
    stack.key("F1")
    ui = stack.wait_rows(lambda u: "thinking…" in texts(u))
    assert texts(ui)[0] == "Keep yours"
    Slow.gate.set()
    ui = stack.wait_rows(lambda u: "calm down" in texts(u))
    assert texts(ui)[0].startswith("Keep yours") and texts(ui)[1:-1] == ["calm down", "Again"]
    assert "too loud" in ui["rows"][0][1]  # the verdict under Keep yours

    assert ui["index"] == 0  # the highlight starts on Keep yours
    stack.key("Down")
    stack.key("Right")  # → on calm down
    ui = stack.wait_rows(lambda u: "why: calm down" in u["rows"][1][1])
    stack.key("0")  # keep yours
    stack.collect(lambda c: c.ui() is not None and c.ui()["rows"] == [])
    assert stack.edits() == []


def test_other_keys_close_the_list_and_pass_through(stack):
    stack.surrounding("hi")
    stack.key("slash", ALT)
    stack.wait_rows(lambda u: "HI" in texts(u))
    assert not stack.key("a")  # not eaten: the app types it
    stack.collect(lambda c: c.ui() is not None and c.ui()["rows"] == [])


def test_daemon_down_says_so(stack, tmp_path):
    (tmp_path / "altype.sock").unlink()
    stack.surrounding("hi")
    stack.key("slash", ALT)
    ui = stack.wait_rows(lambda u: any("not running" in t for t in texts(u)))
    assert len(ui["rows"]) == 1


def test_input_mode_types_submits_and_inserts_only_answer(stack):
    stack.surrounding("")
    assert stack.key("F2")
    ui = stack.wait_rows(lambda u: u["header"] == "Ask: ")
    assert ui["preedit"] == "" and ui["index"] == -1  # only non-pickable footer row

    # Typing edits the local prompt buffer without closing or touching the app.
    assert stack.key("h")
    assert stack.key("x")
    assert stack.key("BackSpace")
    assert stack.key("i")
    assert stack.key("question")
    ui = stack.wait_rows(lambda u: u["preedit"] == "hi?")
    assert ui["cursor"] == 3 and stack.edits() == []

    # Enter sends submit; picking inserts only the answer.
    assert stack.key("Return")
    ui = stack.wait_rows(lambda u: "ans:hi?" in texts(u))
    assert ui["preedit"] == ""
    assert stack.key("1")
    stack.collect(lambda c: any(m == "CommitString" for m, _ in c.edits()))
    assert stack.edits() == [("CommitString", ("ans:hi?",))]


def test_input_mode_esc_closes_without_touching_app(stack):
    stack.surrounding("")
    assert stack.key("F2")
    stack.wait_rows(lambda u: u["header"] == "Ask: ")
    assert stack.key("h")
    assert stack.key("i")
    stack.wait_rows(lambda u: u["preedit"] == "hi")
    assert stack.key("Escape")
    stack.collect(lambda c: c.ui() is not None and c.ui()["header"] == "" and c.ui()["preedit"] == "")
    assert stack.edits() == []


def test_menu_live_filter_and_pick(stack):
    stack.surrounding("hi")
    assert stack.key("F3")
    ui = stack.wait_rows(lambda u: texts(u)[:-1] == ["Shout", "slow", "Prompted"])
    assert ui["header"] == "Altype Menu: "

    # Typing filters the menu live; Enter picks the highlighted match.
    assert stack.key("s")
    assert stack.key("h")
    ui = stack.wait_rows(lambda u: texts(u)[:-1] == ["Shout"])
    assert ui["preedit"] == "sh"
    assert stack.key("Return")
    ui = stack.wait_rows(lambda u: "HI" in texts(u))
    assert ui["preedit"] == ""
    assert stack.key("1")
    stack.collect(lambda c: any(m == "CommitString" for m, _ in c.edits()))
    assert stack.edits() == [("DeleteSurroundingText", (-2, 2)), ("CommitString", ("HI",))]


def test_reload_config_refreshes_key_bindings(stack, tmp_path):
    stack.surrounding("hi")
    assert not stack.key("F4")
    (tmp_path / "config.yaml").write_text("triggers:\n  upper: [F4]\nplugins:\n  upper: {}\n")
    stack.reload_config()
    assert stack.key("F4")
    ui = stack.wait_rows(lambda u: "HI" in texts(u))
    assert "HI" in texts(ui)


@pytest.mark.parametrize("secret", [1 << 3, 1 << 36], ids=["password", "sensitive"])
def test_password_fields_are_never_read(stack, secret):
    """The trigger key goes to the app in a password field, and what was typed
    there is not kept for a list opened later."""
    stack.call("SetCapability", "t", (CAP_CLIENT_PANEL | secret,))
    for name in ("s", "o", "a", "p"):
        stack.key(name)
    assert not stack.key("slash", ALT)
    # The same field stops being secret, with no focus change in between.
    stack.call("SetCapability", "t", (CAP_CLIENT_PANEL,))
    for name in ("h", "i"):
        stack.key(name)
    assert stack.key("slash", ALT)
    stack.wait_rows(lambda u: "HI" in texts(u))
    assert "SOAP" not in str(stack.signals)


def test_terminal_edit_keeps_the_typed_copy_right(stack):
    """An app without surrounding text (a terminal): altype keeps its own copy
    of what you typed. A pick must drop the replaced characters from it, so
    the next list sees only what is on screen."""
    stack.call("SetCapability", "t", (CAP_CLIENT_PANEL,))
    stack.call("FocusIn")
    for name in ("h", "i"):
        assert not stack.key(name)  # goes to the app; altype keeps a copy
    assert stack.key("slash", ALT)
    stack.wait_rows(lambda u: "HI" in texts(u))
    assert stack.key("1")
    stack.collect(lambda c: any(m == "CommitString" for m, _ in c.edits()))
    backspaces = [b for m, b in stack.edits() if m == "ForwardKey"]
    assert len(backspaces) == 2  # one press per character; the frontend adds the release
    assert stack.edits()[-1] == ("CommitString", ("HI",))
    # On screen now: "HI". The next list must see that, not "hiHI".
    stack.signals.clear()
    assert stack.key("slash", ALT)
    ui = stack.wait_rows(lambda u: any(t in texts(u) for t in ("HI", "HIHI")))
    assert "HIHI" not in texts(ui)


def test_a_key_during_a_terminal_edit_comes_after_it(stack):
    """A key typed while the BackSpaces are still being paced must not land
    between them: the edit finishes before fcitx answers for the key."""
    stack.call("SetCapability", "t", (CAP_CLIENT_PANEL,))
    stack.call("FocusIn")
    for name in ("h", "i"):
        assert not stack.key(name)
    assert stack.key("slash", ALT)
    stack.wait_rows(lambda u: "HI" in texts(u))
    stack.signals.clear()
    assert stack.key("1")
    # The edit starts when the daemon answers the pick: wait for its first BackSpace.
    stack.collect(lambda c: any(m == "ForwardKey" for m, _ in c.edits()))
    assert not stack.key("o")  # while it is still paced; the app types it after fcitx answers
    # Signals sent before that answer are already here or queued: the whole edit.
    seen = [m for m, _ in stack.signals] + [msg.header.fields[3] for msg in stack.queue]
    assert seen.count("ForwardKey") == 2
    assert "CommitString" in seen


def test_rows_past_the_labels_page_with_page_keys_and_down(stack, tmp_path):
    (tmp_path / "config.yaml").write_text("triggers:\n  many: [F4]\nplugins:\n  many: {}\n")
    stack.reload_config()
    stack.surrounding("hi")
    assert stack.key("F4")
    first = [f"row {i}" for i in range(1, 10)]
    ui = stack.wait_rows(lambda u: texts(u)[:-1] == first)
    assert [label.strip() for label, _ in ui["rows"][:-1]] == list("123456789")
    assert "Page" not in texts(ui)[-1]  # the key hints, on every page

    assert stack.key("Page_Down")
    ui = stack.wait_rows(lambda u: texts(u)[:-1] == ["row 10", "row 11", "row 12"])
    assert ui["index"] == 0
    assert stack.key("Page_Down")  # the last page: it stays
    assert stack.key("Page_Up")
    ui = stack.wait_rows(lambda u: texts(u)[:-1] == first)

    # Down on the last row of a page goes on to the next page.
    for _ in range(9):
        assert stack.key("Down")
    ui = stack.wait_rows(lambda u: texts(u)[:-1] == ["row 10", "row 11", "row 12"])
    assert stack.key("Up")
    ui = stack.wait_rows(lambda u: texts(u)[:-1] == first and u["index"] == 8)

    # A label picks the row with that label on the page shown.
    assert stack.key("Page_Down")
    stack.wait_rows(lambda u: texts(u)[:-1] == ["row 10", "row 11", "row 12"])
    assert stack.key("2")
    stack.collect(lambda c: any(m == "CommitString" for m, _ in c.edits()))
    assert ("CommitString", ("row 11",)) in stack.edits()
