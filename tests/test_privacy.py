"""Privacy canaries: a fake key and a canary text must never show up where
they do not belong (the log, what is sent, history), and history keeps only
what it should.

CANARY_KEY plays your real API key (read through api_key_command), FOREIGN
is a secret altype never read (a GitHub token in your text), and CANARY_TEXT
is your writing.
"""

from __future__ import annotations

import io
import json
import logging
import stat
import time
from pathlib import Path

import pytest

from conftest import done, texts

from altype import Candidate, Plugin, secrets
from altype import logs
from altype.cli import main as cli_main

CANARY_KEY = "canary-key-7f3a9c2e5b1d"
FOREIGN = "ghp_" + "Zq8RtY2mXw4LpN6vBc0JkH5gFd3SaQ7eUi9o"  # a GitHub token shape, random letters
CANARY_TEXT = "CANARY-TEXT my secret plan"
AI = {"base_url": "http://fake/v1", "model": "fake", "api_key_command": f"echo {CANARY_KEY}"}


@pytest.fixture(autouse=True)
def fresh_secrets():
    secrets.forget_all()
    yield
    secrets.forget_all()


class Echo(Plugin):
    """Records a cleaned outbound request and returns two candidates."""

    verb = "Echo"

    def open(self, s):
        s.spawn(self.work)

    def work(self, s):
        cleaned = s.ai.clean(s.subject.text)
        entry = {
            "to": "ai",
            "purpose": "echo",
            "profile": "",
            "model": "fake",
            "messages": [{"role": "user", "content": cleaned}],
            "reply": "ok",
        }
        s.ai.note_sent(entry)
        if s.ai.dry_run:
            return
        s.add(Candidate("calm one"), Candidate("calm two"))


class Leaky(Plugin):
    """Raises with the key and the text in its message."""

    def open(self, s):
        from altype import ai

        key = ai.api_key(ai.profile_settings(AI))
        raise RuntimeError(f"boom {key} {FOREIGN} {s.subject.text}")


def history_lines(folder: Path) -> list[dict]:
    out = []
    for path in sorted(folder.glob("*.jsonl")):
        out += [json.loads(line) for line in path.read_text().splitlines()]
    return out


def wait_for(predicate, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not predicate() and time.monotonic() < end:
        time.sleep(0.02)


# -- masking -------------------------------------------------------------------


def test_mask_leaves_writing_alone():
    for text in ("I can't 失眠 tonight, see you tomorrow",
                 "the key is that we ship on friday: passwords are hard",
                 "commit 3f2a9c1b8e7d6f5a4b3c2d1e0f9a8b7c6d5e4f3a fixed it",
                 "see https://example.com/docs?page=2"):
        assert secrets.mask(text) == text


def test_mask_known_and_pattern_secrets():
    secrets.remember(CANARY_KEY)
    assert secrets.mask(f"use {CANARY_KEY} now") == "use *** now"
    assert secrets.mask(f"token {FOREIGN} here") == "token *** here"
    # Without patterns, only the known key goes.
    assert secrets.mask(f"{CANARY_KEY} {FOREIGN}", patterns=False) == f"*** {FOREIGN}"


# -- the normal log ------------------------------------------------------------


def test_log_masks_keys_and_never_has_your_text(make_altype):
    stream = io.StringIO()
    logs.setup(verbose=2, stream=stream)
    try:
        altype = make_altype({"triggers": {"leaky": "x"}, "plugins": {"leaky": {}}}, plugins={"leaky": Leaky})
        view = done(altype, altype.open({"before": "hello there"}, "leaky"))
        logging.getLogger("httpx").info("HTTP Request: POST https://llm.example.org/v1 \"200 OK\"")
    finally:
        logging.getLogger().handlers.clear()
    out = stream.getvalue()
    assert "boom" in out  # the traceback is there
    assert CANARY_KEY not in out and FOREIGN not in out
    assert "llm.example.org" not in out  # the HTTP library stays quiet
    status = " ".join(texts(view))
    assert CANARY_KEY not in status and FOREIGN not in status


# -- what is sent ----------------------------------------------------------------


def test_requests_mask_secrets(make_altype):
    seen = []

    class Capture(Plugin):
        def open(self, s):
            seen.append(s.ai.clean(s.subject.text))

    altype = make_altype({"triggers": {"cap": "x"}, "plugins": {"cap": {}}}, plugins={"cap": Capture})
    secrets.remember(CANARY_KEY)
    done(altype, altype.open({"before": f"my token is {FOREIGN} and key {CANARY_KEY}"}, "cap"))
    sent = seen[0]
    assert FOREIGN not in sent and CANARY_KEY not in sent
    assert "my token is ***" in sent


def test_mask_secrets_off_keeps_patterns_but_not_known_keys(make_altype):
    seen = []

    class Capture(Plugin):
        def open(self, s):
            seen.append(s.ai.clean(s.subject.text))

    altype = make_altype({"privacy": {"mask_secrets": False}, "triggers": {"cap": "x"}, "plugins": {"cap": {}}},
                       plugins={"cap": Capture})
    secrets.remember(CANARY_KEY)
    done(altype, altype.open({"before": f"{FOREIGN} {CANARY_KEY}"}, "cap"))
    sent = seen[0]
    assert FOREIGN in sent and CANARY_KEY not in sent


def test_dry_run_prints_and_sends_nothing(tmp_path, capsys, monkeypatch):
    import yaml

    from altype import core

    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"triggers": {"echo": "x"}, "plugins": {"echo": {}}}))
    monkeypatch.setattr(core, "installed_plugins", lambda: {"echo": Echo})
    assert cli_main(["--config", str(cfg), "try", f"rewrite {FOREIGN} please", "-p", "echo", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "to the AI: echo" in out and "rewrite *** please" in out
    assert FOREIGN not in out


# -- history ---------------------------------------------------------------------


def history_config(tmp_path, extra=None):
    return {"privacy": {"never_send": {"pw": {"when": {"app": "keepassxc"}}}},
            "history": {"dir": str(tmp_path / "hist"), **(extra or {})},
            "triggers": {"echo": "x"}, "plugins": {"echo": {}}}


def test_no_history_section_records_nothing(make_altype, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    altype = make_altype({"triggers": {"echo": "x"}, "plugins": {"echo": {}}}, plugins={"echo": Echo})
    view = done(altype, altype.open({"before": CANARY_TEXT}, "echo"))
    altype.close(view["session"])
    time.sleep(0.2)
    assert not (tmp_path / "state").exists()


def test_history_records_a_pick_with_its_content(make_altype, tmp_path):
    altype = make_altype(history_config(tmp_path), plugins={"echo": Echo})
    secrets.remember(CANARY_KEY)
    request = {"before": f"Earlier text. {CANARY_TEXT} {FOREIGN}", "app": "kate", "window": {"title": "notes.org", "program": "kate"}}
    view = done(altype, altype.open(request, "echo"))
    pick = next(r for r in view["rows"] if r["text"] == "calm two")
    altype.pick(view["session"], pick["id"])
    folder = tmp_path / "hist"
    wait_for(lambda: history_lines(folder) if folder.exists() else False)
    (entry,) = history_lines(folder)
    assert CANARY_TEXT in entry["text"] and entry["title"] == "notes.org"
    assert entry["rows"] == ["calm one", "calm two"] and entry["picked"] == 2 and entry["how"] == "pick"
    assert entry["sent"][0]["purpose"] == "echo" and "reply" in entry["sent"][0]
    raw = "".join(p.read_text() for p in folder.glob("*.jsonl"))
    assert FOREIGN not in raw and CANARY_KEY not in raw
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in folder.glob("*.jsonl"))


def test_history_skips_never_send_and_rules(make_altype, tmp_path):
    rules = {"rules": {"work": {"when": {"app": "Slack"}, "record": False}}}
    altype = make_altype(history_config(tmp_path, rules), plugins={"echo": Echo})
    for app in ("keepassxc", "Slack"):
        view = done(altype, altype.open({"before": CANARY_TEXT, "app": app}, "echo"))
        altype.close(view["session"])
    view = done(altype, altype.open({"before": "fine to keep", "app": "kate"}, "echo"))
    altype.close(view["session"], "esc")
    folder = tmp_path / "hist"
    wait_for(lambda: history_lines(folder) if folder.exists() else False)
    entries = history_lines(folder)
    assert [e["app"] for e in entries] == ["kate"] and entries[0]["how"] == "esc"
    assert CANARY_TEXT not in json.dumps(entries)


def test_history_prunes_old_days(tmp_path):
    import datetime

    from altype import history

    folder = tmp_path / "h"
    folder.mkdir()
    today = datetime.date.today()
    old = folder / f"{(today - datetime.timedelta(days=20)).isoformat()}.jsonl"
    recent = folder / f"{(today - datetime.timedelta(days=3)).isoformat()}.jsonl"
    other = folder / "notes.txt"
    for p in (old, recent, other):
        p.write_text("{}\n")
    history._pruned.clear()
    history.write(folder, {"text": "x"}, keep_days=14)
    assert not old.exists() and recent.exists() and other.exists()


def test_history_keep_forever_skips_pruning(make_altype, tmp_path):
    import datetime

    from altype import history

    altype = make_altype(history_config(tmp_path, {"keep": "forever"}), plugins={"echo": Echo})
    assert altype.check() == []
    assert altype.config.keep_days() is None

    folder = tmp_path / "hist"
    folder.mkdir()
    old = folder / f"{(datetime.date.today() - datetime.timedelta(days=400)).isoformat()}.jsonl"
    old.write_text("{}\n")
    history._pruned.clear()
    history.write(folder, {"text": "x"}, keep_days=None)
    assert old.exists()


def test_check_reports_bad_history_rules(make_altype):
    altype = make_altype({
        "history": {"keep": "two weeks", "record": "yes", "rules": {"a": {"when": {"app": "x"}, "recrod": False}}},
    })
    problems = " | ".join(altype.check())
    assert "history.keep" in problems and "history.record" in problems
    assert "recrod" in problems
