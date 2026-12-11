"""The core with small fake plugins: hooks, rows, picks, and keys."""

import threading
import time

import pytest

from conftest import AI_SETTINGS, FakeAI, done, row, texts

from altype import Action, Candidate, Info, Plugin, Verdict
from altype.core import UnknownPlugin
from altype.plugins.menu import Menu


class Upper(Plugin):
    title = "Shout"

    def open(self, s):
        s.add(Candidate(s.subject.text.upper(), note="shouting", tag="upper", tone="chat"))


class Tagger(Plugin):
    """A helper: tags the lead's candidates and adds to verdicts."""

    opens = False

    def open(self, s):
        s.add(Info("a helper's row, never shown"))

    def candidates(self, s, cands):
        for c in cands:
            if c.text.isupper():
                c.tag = "yours"
                c.group = "known"

    def verdict(self, s, verdict):
        verdict.count = 2
        verdict.notes.append("rule: say it softly")


class Slow(Plugin):
    """A plugin with slow work, a verdict, an action, and details."""

    judges = True
    gate = threading.Event()

    def open(self, s):
        s.spawn(self.work, status="thinking…")

    def work(self, s):
        self.gate.wait(5)
        s.set_verdict(Verdict(False, "too loud"))
        s.add(Candidate("calm down", note="softer"), Action("Again", "again"))

    def action(self, s, item):
        s.data["again"] = s.data.get("again", 0) + 1
        s.add(Info(f"asked {s.data['again']} times"))

    def details(self, s, item):
        return ["why: " + (item.text if item else "your text")]


class Broken(Plugin):
    def open(self, s):
        raise ValueError("oops")

    def candidates(self, s, cands):
        raise ValueError("helper oops")


class Watcher(Plugin):
    opens = False
    events: list = []

    def picked(self, s, item):
        Watcher.events.append(("picked", item.text))

    def closed(self, s, how):
        Watcher.events.append(("closed", how))


class Prompted(Plugin):
    title = "Prompted"
    needs_text = False

    def open(self, s):
        s.set_input("Ask: ")

    def submit(self, s, text):
        if not text.strip():
            s.set_input("Ask: ")
            return
        from altype import Target

        s.add(Candidate(f"ans:{text}", target=Target("", "before", 0)))


class Many(Plugin):
    """More rows than there are label keys: two pages."""

    def open(self, s):
        s.add(*(Candidate(f"row {i}") for i in range(1, 13)))


ALL = {
    "upper": Upper, "tagger": Tagger, "slow": Slow, "broken": Broken,
    "watcher": Watcher, "menu": Menu, "prompted": Prompted, "many": Many,
}


def config(lead, *helpers, **extra):
    """`lead` opens with F1; helpers are on too."""
    return {"triggers": {lead: ["F1"]}, "plugins": {n: {} for n in (lead, *helpers)}, **extra}


def test_only_the_lead_adds_rows_and_helpers_tag_them(make_altype):
    altype = make_altype(config("upper", "tagger"), plugins=ALL)
    view = altype.open({"before": "hi there"}, "upper")
    assert texts(view) == ["HI THERE"]  # no plugin judges: no "Keep yours"
    hi = row(view, "HI THERE")
    assert hi["comment"] == "\U0001F4AC yours" and hi["lines"] == ["shouting"] and hi["label"] == "1"
    assert view["keys"] == "↑↓ move  → more  Enter/1 pick  Esc close"  # no keep row, no keep key


def test_slow_work_arrives_as_new_revisions(make_altype):
    Slow.gate.clear()
    altype = make_altype(config("slow", "tagger"), plugins=ALL)
    view = altype.open({"before": "HEY"}, "slow")
    assert view["pending"] and texts(view) == ["Keep yours", "thinking…"]
    assert row(view, "Keep yours")["label"] == "0"
    Slow.gate.set()
    view = done(altype, view)
    assert not view["pending"]
    assert texts(view) == ["Keep yours", "calm down", "Again"]
    keep = row(view, "Keep yours")
    assert keep["comment"] == "⚠️ 2nd time"
    assert keep["lines"] == ["too loud", "rule: say it softly"]
    assert keep["look"]["lines"][0] == [["Keep yours", "bold"], ["  ⚠️", ""], [" 2nd time", "bold"]] and keep["look"]["label"] == "0  "


def test_pick_returns_an_edit_and_tells_plugins(make_altype):
    Watcher.events = []
    altype = make_altype(config("upper", "watcher"), plugins=ALL)
    view = altype.open({"before": "Hello. Hi there  "}, "upper")
    result = altype.pick(view["session"], row(view, "HI THERE")["id"])
    assert result == {"edit": {"mode": "before", "delete": 10, "text": "HI THERE  "}}
    time.sleep(0.2)
    assert Watcher.events == [("picked", "HI THERE")]
    assert altype.wait(view["session"], 0) == {"closed": True}


def test_keep_and_esc_close_and_tell_plugins(make_altype):
    Watcher.events = []
    altype = make_altype(config("upper", "watcher"), plugins=ALL)
    view = altype.open({"before": "hi"}, "upper")
    assert altype.pick(view["session"], "keep") == {"close": True}
    view = altype.open({"before": "hi"}, "upper")
    altype.close(view["session"], "esc")
    time.sleep(0.2)
    assert Watcher.events == [("closed", "kept"), ("closed", "esc")]


def test_actions_and_details(make_altype):
    Slow.gate.set()
    altype = make_altype(config("slow"), plugins=ALL)
    view = done(altype, altype.open({"before": "x"}, "slow"))
    again = row(view, "Again")
    view = altype.pick(view["session"], again["id"])["view"]
    view = altype.pick(view["session"], again["id"])["view"]
    assert "asked 2 times" in texts(view)
    view = done(altype, altype.more(view["session"], row(view, "calm down")["id"]))
    calm = row(view, "calm down")
    assert calm["expanded"] and calm["lines"] == ["softer", "why: calm down"]
    view = done(altype, altype.more(view["session"], "keep"))
    assert row(view, "Keep yours")["lines"][-1] == "why: your text"
    view = altype.less(view["session"], calm["id"])
    assert row(view, "calm down")["lines"] == ["softer"]


def test_broken_plugins_become_status_rows(make_altype):
    altype = make_altype(config("broken"), plugins=ALL)
    assert texts(altype.open({"before": "hi"}, "broken")) == ["broken failed: ValueError: oops"]
    altype = make_altype(config("upper", "broken"), plugins=ALL)
    view = altype.open({"before": "hi"}, "upper")
    assert texts(view) == ["HI", "broken failed: ValueError: helper oops"]


def test_open_keys_and_when(make_altype):
    altype = make_altype({
        "triggers": {"upper": ["Alt+slash", "F8"], "slow": "Alt+period", "tagger": "F9"},
        "plugins": {"upper": {}, "slow": {"when": {"app": "^slack$"}}, "tagger": {}},
    }, plugins=ALL)
    assert altype.bindings()["open"] == {"upper": ["Alt+slash", "F8"], "slow": ["Alt+period"], "tagger": ["F9"]}
    assert texts(altype.open({"before": "hi"})) == ["HI"]  # the first under open:
    assert texts(altype.open({"before": "hi", "app": "kitty"}, "slow")) == ["slow is off here"]
    with pytest.raises(UnknownPlugin, match=r"'upper\.' is not a plugin .* \(did you mean upper\?\)"):
        altype.open({"before": "hi"}, "upper.")
    with pytest.raises(UnknownPlugin):
        altype.open({"before": "hi"}, "tagger")  # a helper opens nothing


def test_menu_lists_plugins_and_switches(make_altype):
    Slow.gate.set()
    altype = make_altype(config("menu", "upper", "slow", "tagger", "watcher"), plugins=ALL)
    view = altype.open({"before": "hey"}, "menu")
    assert texts(view) == ["Shout", "slow"]  # helpers are left out
    view = altype.pick(view["session"], row(view, "slow")["id"])["view"]
    view = done(altype, view)
    assert texts(view) == ["Keep yours", "calm down", "Again"]


def test_menu_and_input_plugin_open_with_no_text(make_altype):
    altype = make_altype(config("menu", "upper", "prompted"), plugins=ALL)
    view = altype.open({"before": ""}, "menu")
    assert texts(view) == ["Prompted"]  # plugins that need text are left out
    view = altype.pick(view["session"], row(view, "Prompted")["id"])["view"]
    assert view["input"] == {"prompt": "Ask: "}
    assert "send" in view["keys"] and "close" in view["keys"]

    # Empty submit re-prompts; non-empty submit clears input and adds rows.
    view = altype.submit(view["session"], "   ")
    assert view["input"] == {"prompt": "Ask: "}
    view = altype.submit(view["session"], "hi")
    assert "input" not in view
    assert texts(view) == ["ans:hi"]
    assert altype.pick(view["session"], row(view, "ans:hi")["id"]) == {
        "edit": {"mode": "before", "delete": 0, "text": "ans:hi"}
    }


def test_menu_with_no_text_and_no_no_text_plugins_says_so(make_altype):
    altype = make_altype(config("menu", "upper"), plugins=ALL)
    assert texts(altype.open({"before": ""}, "menu")) == ["No text here: type a sentence, or select some first"]


def test_menu_filters_live_by_name_and_title(make_altype):
    altype = make_altype(config("menu", "upper", "slow", "prompted"), plugins=ALL)
    view = altype.open({"before": "hey"}, "menu")
    assert view["input"] == {"prompt": "Altype Menu: ", "live": True}
    assert texts(view) == ["Shout", "slow", "Prompted"]

    # Matches title ("Shout") and name ("upper"), case-insensitively.
    view = altype.change(view["session"], "sh")
    assert texts(view) == ["Shout"]
    view = altype.change(view["session"], "UPP")
    assert texts(view) == ["Shout"]

    # No match shows a status row; clearing restores all rows.
    view = altype.change(view["session"], "zzz")
    assert texts(view) == ["No match for 'zzz'"]
    view = altype.change(view["session"], "")
    assert texts(view) == ["Shout", "slow", "Prompted"]


def test_menu_custom_prompt(make_altype):
    cfg = {"triggers": {"menu": ["F1"]}, "plugins": {"menu": {"prompt": "Actions: "}, "upper": {}}}
    altype = make_altype(cfg, plugins=ALL)
    view = altype.open({"before": "hey"}, "menu")
    assert view["input"] == {"prompt": "Actions: ", "live": True}


def test_ui_max_chars_wraps_long_rows_and_validates(make_altype):
    altype = make_altype({"ui": {"max_chars": 24}, **config("upper")}, plugins=ALL)
    assert altype.check() == []
    view = altype.open({"before": "this is a long sentence that should wrap nicely"}, "upper")
    r = view["rows"][0]
    assert len(r["look"]["lines"]) >= 2
    assert all(len("".join(seg[0] for seg in line)) <= 24 for line in r["look"]["lines"])
    # Picking still commits the full unwrapped text.
    edit = altype.pick(view["session"], r["id"])["edit"]
    assert edit["text"] == "THIS IS A LONG SENTENCE THAT SHOULD WRAP NICELY"

    # max_chars: 0 disables wrapping; invalid value is reported.
    altype_off = make_altype({"ui": {"max_chars": 0}, **config("upper")}, plugins=ALL)
    assert altype_off.check() == []
    view_off = altype_off.open({"before": "this is a long sentence that should not wrap at all"}, "upper")
    assert len(view_off["rows"][0]["look"]["lines"]) == 2  # candidate + note, neither wrapped

    altype_bad = make_altype({"ui": {"max_chars": 5, "hints": "side"}, **config("upper")}, plugins=ALL)
    problems = " | ".join(altype_bad.check())
    assert "ui.max_chars" in problems and "ui.hints" in problems

    altype_off_hints = make_altype({"ui": {"hints": "off"}, **config("upper")}, plugins=ALL)
    assert altype_off_hints.check() == []
    view_hidden = altype_off_hints.open({"before": "hi"}, "upper")
    assert view_hidden["keys"] == "" and view_hidden["look"]["hints"] == "off"


def test_config_changes_are_picked_up(make_altype, tmp_path):
    Slow.gate.set()
    altype = make_altype(config("slow"), plugins=ALL)
    assert altype.check() == []
    (tmp_path / "config.yaml").write_text("triggers: {slow: F1}\nplugins:\n  slow: {}\n  nope: {}\nkeys:\n  keep: [k]\n")
    assert altype.check() == ["config.yaml: nope: no plugin named 'nope' is installed"]
    view = altype.open({"before": "hi"}, "slow")
    assert row(view, "Keep yours")["label"] == "k"
    assert view["look"]["header"] == [[["⚠️ config.yaml: ", "bold"], ["nope: no plugin named 'nope' is installed", ""]]]


class Asker(Plugin):
    def open(self, s):
        s.spawn(self.ask)

    def ask(self, s):
        reply = s.ai.json("rewrite", "be nice", "hi")
        s.add(Info(reply["lines"][0]))


def test_never_send_blocks_the_ai(make_altype):
    ai = FakeAI()
    altype = make_altype(
        config("asker", privacy={"never_send": {"passwords": {"when": {"app": "keepassxc"}}}}),
        plugins={"asker": Asker},
        transport=ai,
    )
    view = done(altype, altype.open({"before": "hunter2", "app": "keepassxc"}, "asker"))
    assert "AI not used here: not sent: never_send rule 'passwords' matches here" in texts(view)
    assert ai.requests == []


def test_closing_drops_answers_that_come_late(make_altype):
    gate = threading.Event()
    ran = threading.Event()

    class Late(Plugin):
        def open(self, s):
            def work(s):
                ran.set()
                gate.wait(5)
                s.add(Candidate("late"))
            s.spawn(work)

    altype = make_altype(config("late"), plugins={"late": Late})
    view = altype.open({"before": "hi"}, "late")
    assert ran.wait(2)
    altype.close(view["session"])
    gate.set()
    time.sleep(0.2)
    assert view["session"] not in altype._sessions


def test_no_text_says_so(make_altype):
    altype = make_altype(config("upper"), plugins=ALL)
    assert texts(altype.open({"before": "   "}, "upper")) == ["No text here: type a sentence, or select some first"]


def test_dropin_plugin_loads_and_reloads(make_altype, tmp_path):
    plugin_file = tmp_path / "plugins" / "upper.py"
    plugin_file.parent.mkdir()
    plugin_file.write_text(
        "from altype import Candidate, Plugin\n"
        "class Upper(Plugin):\n"
        "    def open(self, s):\n"
        "        s.add(Candidate(s.subject.text.upper()))\n"
    )
    (tmp_path / "plugins" / "_ignored.py").write_text("raise RuntimeError('never loaded')\n")
    altype = make_altype({"triggers": {"upper": "Alt+u"}, "plugins": {"upper": {}}}, plugins={})
    assert altype.check() == []
    assert texts(done(altype, altype.open({"before": "hello"}))) == ["HELLO"]

    # Editing the file reloads the plugin on the next open.
    plugin_file.write_text(
        "from altype import Candidate, Plugin\n"
        "class Upper(Plugin):\n"
        "    def open(self, s):\n"
        "        s.add(Candidate(s.subject.text.upper() + '!'))\n"
    )
    assert texts(done(altype, altype.open({"before": "hello"}))) == ["HELLO!"]


def test_broken_dropin_plugin_is_reported(make_altype, tmp_path):
    plugin_file = tmp_path / "plugins" / "bad.py"
    plugin_file.parent.mkdir()
    plugin_file.write_text("def broken(:\n")
    altype = make_altype({"triggers": {"upper": "Alt+u"}, "plugins": {"upper": {}}}, plugins={"upper": Upper})
    problems = altype.check()
    assert any("plugins/bad.py: cannot load:" in p for p in problems)
    assert texts(done(altype, altype.open({"before": "hi"}))) == ["HI"]


def test_rows_past_the_label_keys_go_on_the_next_page(make_altype):
    altype = make_altype(config("many"), plugins=ALL)
    v = done(altype, altype.open({"before": "hi"}, "many"))
    rows = [r for r in v["rows"] if r["kind"] == "candidate"]
    assert [r["label"] for r in rows] == [*"123456789", *"123"]
    assert [r["page"] for r in rows] == [0] * 9 + [1] * 3
    assert "Page" not in v["keys"]  # paging keys are not in the hints


def test_rows_without_labels_join_the_page_of_the_next_labelled_row():
    from altype.core import Altype

    rows = [{"label": "", "id": "i"}, {"label": "1", "id": "a"}, {"label": "2", "id": "b"},
            {"label": "1", "id": "c"}, {"label": "", "id": "s"}]
    Altype._set_pages(rows, 2)
    assert [r["page"] for r in rows] == [0, 0, 0, 1, 1]


def test_status_rows_are_on_every_page():
    from altype.core import Altype

    rows = [{"label": "1", "id": "a", "kind": "candidate"}, {"label": "1", "id": "b", "kind": "candidate"},
            {"label": "", "id": "s", "kind": "status"}]
    Altype._set_pages(rows, 1)
    assert [r["page"] for r in rows] == [0, 1, -1]
