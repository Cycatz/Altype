"""Tests for command plugins (plumber spec v1)."""

from __future__ import annotations

import os
import stat
import sys
import time
from pathlib import Path

from conftest import done, row, texts


def make_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_command_json_args_env_candidates_info_and_verdict(tmp_path: Path, make_altype):
    script = make_script(
        tmp_path / "scripts" / "fixer.py",
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "req = json.load(sys.stdin)\n"
        "assert req['v'] == 1\n"
        "flag = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "prefix = os.environ.get('FIX_PREFIX', '') + req['settings'].get('prefix', '')\n"
        "print(json.dumps({'verdict': {'ok': False, 'comment': f\"from {req['app']} {flag}\"}}), flush=True)\n"
        "print(json.dumps({'text': prefix + req['text'].upper(), 'note': req['scope'], 'tag': 'fx'}), flush=True)\n"
        "print(json.dumps({'info': 'extra gloss', 'note': 'detail'}), flush=True)\n",
    )
    altype = make_altype({
        "plugins": {
            "fix": {
                "title": "Fixer",
                "command": "./scripts/fixer.py",
                "args": ["--strict"],
                "env": {"FIX_PREFIX": "E:"},
                "judges": True,
                "settings": {"prefix": "OK:"},
            },
        },
    })
    assert altype.check() == []
    view = done(altype, altype.open({"before": "Hi. teh cat", "app": "firefox"}, "fix"))
    assert "E:OK:TEH CAT" in texts(view)
    cand = row(view, "E:OK:TEH CAT")
    assert cand["pickable"] is True
    assert cand["comment"] == "fx"
    assert cand["lines"] == ["auto"]
    gloss = row(view, "extra gloss")
    assert gloss["pickable"] is False
    keep = row(view, "Keep yours")
    assert "⚠️" in keep["comment"]
    assert any("from firefox --strict" in line for line in keep["lines"])
    pick = altype.pick(view["session"], cand["id"])
    assert pick["edit"] == {"mode": "before", "delete": 7, "text": "E:OK:TEH CAT"}
    assert script.is_file()


def test_command_streams_rows(tmp_path: Path, make_altype):
    make_script(
        tmp_path / "stream.py",
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'text': 'first'}), flush=True)\n"
        "time.sleep(0.25)\n"
        "print(json.dumps({'text': 'second'}), flush=True)\n",
    )
    altype = make_altype({"plugins": {"s": {"command": "./stream.py"}}})
    view = altype.open({"before": "hello"}, "s")
    end = time.monotonic() + 5
    while "first" not in texts(view) and time.monotonic() < end:
        view = altype.wait(view["session"], view["revision"], timeout=1)
    assert "first" in texts(view)
    final = done(altype, view)
    assert texts(final) == ["first", "second"]


def test_pipe_text_shell_oneliner(make_altype):
    altype = make_altype({
        "plugins": {
            "upper": {
                "pipe": "tr a-z A-Z",
            },
        },
    })
    assert altype.check() == []
    view = done(altype, altype.open({"before": "Hi. hello world"}, "upper"))
    assert texts(view) == ["HELLO WORLD"]
    pick = altype.pick(view["session"], row(view, "HELLO WORLD")["id"])
    assert pick["edit"] == {"mode": "before", "delete": 11, "text": "HELLO WORLD"}


def test_pipe_lines_and_word_scope(make_altype):
    altype = make_altype({
        "plugins": {
            "spell": {
                "pipe": "awk '{print $0; print toupper($0)}'",
                "protocol": "lines",
                "scope": "word",
            },
        },
    })
    assert altype.check() == []
    view = done(altype, altype.open({"before": "hello wrld"}, "spell"))
    assert texts(view) == ["wrld", "WRLD"]
    pick = altype.pick(view["session"], row(view, "WRLD")["id"])
    assert pick["edit"] == {"mode": "before", "delete": 4, "text": "WRLD"}


def test_command_with_protocol_text(make_altype):
    altype = make_altype({
        "plugins": {
            "upper": {
                "command": "tr",
                "args": ["a-z", "A-Z"],
                "protocol": "text",
            },
        },
    })
    assert altype.check() == []
    view = done(altype, altype.open({"before": "hello world"}, "upper"))
    assert texts(view) == ["HELLO WORLD"]


def test_close_terminates_slow_command(tmp_path: Path, make_altype):
    pid_file = tmp_path / "child.pid"
    make_script(
        tmp_path / "slow.py",
        f"#!{sys.executable}\n"
        f"import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n",
    )
    altype = make_altype({"plugins": {"slow": {"command": "./slow.py", "timeout": 10}}})
    view = altype.open({"before": "hello"}, "slow")
    end = time.monotonic() + 3
    while not pid_file.exists() and time.monotonic() < end:
        time.sleep(0.02)
    assert pid_file.exists()
    pid = int(pid_file.read_text())
    altype.close(view["session"])
    end = time.monotonic() + 3
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            break
    else:
        raise AssertionError(f"command process {pid} was not terminated on close")


def test_timeout_and_nonzero_exit(make_altype):
    altype = make_altype({
        "plugins": {
            "hang": {"pipe": "sleep 5", "timeout": 0.2},
            "boom": {"pipe": "echo 'bad input' >&2; exit 2"},
        },
    })
    v1 = done(altype, altype.open({"before": "hello"}, "hang"))
    assert any("timed out" in t for t in texts(v1))
    v2 = done(altype, altype.open({"before": "hello"}, "boom"))
    assert any("bad input" in t for t in texts(v2))


def test_check_reports_bad_command_config(make_altype):
    altype = make_altype({
        "plugins": {
            "missing": {"command": "./nope.sh"},
            "badpipe": {"pipe": "cat", "protocol": "xml", "scope": "line", "timeout": 0},
            "both": {"command": "cat", "pipe": "cat"},
            "bad_rpc_pipe": {"pipe": "cat", "protocol": "jsonrpc"},
        },
    })
    problems = "\n".join(altype.check())
    assert "command not found" in problems
    assert "protocol:" in problems
    assert "scope:" in problems
    assert "timeout:" in problems
    assert "not both" in problems
    assert "requires command:" in problems


def test_jsonrpc_warm_server_streaming_details_and_shutdown(tmp_path: Path, make_altype):
    pid_file = tmp_path / "rpc.pid"
    make_script(
        tmp_path / "scripts" / "rpc_server.py",
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "calls = 0\n"
        "def send(obj):\n"
        "    print(json.dumps(obj), flush=True)\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    mid = msg.get('id')\n"
        "    p = msg.get('params') or {}\n"
        "    if m == 'initialize':\n"
        "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'title': 'RPC Server', 'judges': True}})\n"
        "    elif m == 'altype/open':\n"
        "        calls += 1\n"
        "        sid = p['session']\n"
        "        send({'jsonrpc': '2.0', 'method': 'altype/row', 'params': {'session': sid, 'row': {'text': f'stream-{calls}', 'data': {'k': p['text']}}}})\n"
        "        time.sleep(0.15)\n"
        "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'rows': [{'text': f'final-{calls}'}]}})\n"
        "    elif m == 'altype/details':\n"
        "        k = (p.get('row') or {}).get('data', {}).get('k', '')\n"
        "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'lines': [f'detail for {k}']}})\n"
        "    elif m == 'shutdown':\n"
        "        break\n",
    )
    altype = make_altype({
        "plugins": {
            "srv": {
                "command": "./scripts/rpc_server.py",
                "protocol": "jsonrpc",
            },
        },
    })
    assert altype.check() == []
    pid = int(pid_file.read_text())

    # First call: streams stream-1, then final-1; details hook works.
    v1 = altype.open({"before": "hello"}, "srv")
    end = time.monotonic() + 5
    while "stream-1" not in texts(v1) and time.monotonic() < end:
        v1 = altype.wait(v1["session"], v1["revision"], timeout=1)
    assert "stream-1" in texts(v1)
    v1 = done(altype, v1)
    assert "final-1" in texts(v1)
    r1 = row(v1, "stream-1")
    v1_more = done(altype, altype.more(v1["session"], r1["id"]))
    assert any("detail for hello" in line for line in row(v1_more, "stream-1")["lines"])
    altype.close(v1["session"])

    # Second call: same warm process (calls == 2, same PID).
    v2 = done(altype, altype.open({"before": "again"}, "srv"))
    assert "stream-2" in texts(v2)
    assert "final-2" in texts(v2)
    assert int(pid_file.read_text()) == pid

    # Shutdown cleanly terminates the server.
    altype.shutdown()
    end = time.monotonic() + 3
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            break
    else:
        raise AssertionError(f"jsonrpc server {pid} did not exit on shutdown")


def test_jsonrpc_cancel_notification(tmp_path: Path, make_altype):
    cancel_file = tmp_path / "canceled.txt"
    make_script(
        tmp_path / "scripts" / "cancel_server.py",
        f"#!{sys.executable}\n"
        "import json, os, sys, threading, time\n"
        "def send(obj):\n"
        "    print(json.dumps(obj), flush=True)\n"
        "def slow(mid):\n"
        "    time.sleep(2)\n"
        "    send({'jsonrpc': '2.0', 'id': mid, 'result': {}})\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    mid = msg.get('id')\n"
        "    if m == 'initialize':\n"
        "        send({'jsonrpc': '2.0', 'id': mid, 'result': {}})\n"
        "    elif m == 'altype/open':\n"
        "        threading.Thread(target=slow, args=(mid,), daemon=True).start()\n"
        "    elif m == 'altype/cancel':\n"
        f"        with open({str(cancel_file)!r}, 'w') as f:\n"
        "            f.write(msg['params']['session'])\n"
        f"        os.rename({str(cancel_file)!r}, {str(cancel_file)!r} + '.done')\n"
        "    elif m == 'shutdown':\n"
        "        break\n",
    )
    altype = make_altype({"plugins": {"c": {"command": "./scripts/cancel_server.py", "protocol": "jsonrpc"}}})
    v = altype.open({"before": "hello"}, "c")
    time.sleep(0.1)
    altype.close(v["session"])
    done_file = tmp_path / "canceled.txt.done"
    end = time.monotonic() + 3
    while not done_file.exists() and time.monotonic() < end:
        time.sleep(0.05)
    assert done_file.exists()
    assert done_file.read_text().strip() != ""


def test_triggers_section_rejects_old_open(make_altype):
    a1 = make_altype({
        "triggers": {"upper": ["Alt+u"]},
        "plugins": {"upper": {"pipe": "tr a-z A-Z"}},
    })
    assert a1.check() == []
    assert a1.bindings()["open"] == {"upper": ["Alt+u"]}

    a2 = make_altype({
        "open": {"upper": ["Alt+u"]},
        "plugins": {"upper": {"pipe": "tr a-z A-Z"}},
    })
    assert any("unknown section 'open'" in p for p in a2.check())


def test_use_yaml_file_with_inline_overrides(tmp_path: Path, make_altype):
    (tmp_path / "base.yaml").write_text("pipe: 'tr a-z A-Z'\nscope: sentence\ntitle: Base\n")
    altype = make_altype({
        "plugins": {
            "shout-word": {
                "use": "base.yaml",
                "scope": "word",
                "title": "Shout word",
            },
        },
    })
    assert altype.check() == []
    view = done(altype, altype.open({"before": "hello wrld"}, "shout-word"))
    assert texts(view) == ["WRLD"]
    pick = altype.pick(view["session"], row(view, "WRLD")["id"])
    assert pick["edit"] == {"mode": "before", "delete": 4, "text": "WRLD"}


def test_use_another_plugin_inherits_class_and_settings(tmp_path: Path, make_altype):
    (tmp_path / "base.yaml").write_text("pipe: 'tr a-z A-Z'\nscope: sentence\n")
    altype = make_altype({
        "plugins": {
            "upper": "base.yaml",
            "upper-word": {
                "use": "upper",
                "scope": "word",
            },
        },
    })
    assert altype.check() == []
    v1 = done(altype, altype.open({"before": "hello wrld"}, "upper"))
    assert texts(v1) == ["HELLO WRLD"]
    v2 = done(altype, altype.open({"before": "hello wrld"}, "upper-word"))
    assert texts(v2) == ["WRLD"]


def test_use_cycle_is_reported(make_altype):
    altype = make_altype({
        "plugins": {
            "a": {"use": "b"},
            "b": {"use": "a"},
        },
    })
    assert any("cycle" in p for p in altype.check())


def test_command_overrides_builtin_plugin_name(make_altype):
    from altype.plugins.dictionary import Dictionary

    altype = make_altype(
        {"plugins": {"dictionary": {"pipe": "tr a-z A-Z"}}},
        plugins={"dictionary": Dictionary},
    )
    assert altype.check() == []
    view = done(altype, altype.open({"before": "hello"}, "dictionary"))
    assert texts(view) == ["HELLO"]


def test_ui_labels_auto_and_override(make_altype):
    a_default = make_altype({"plugins": {}})
    assert a_default.check() == []
    assert a_default.bindings()["inherit_labels"] is True

    a_override = make_altype({"ui": {"labels": "override"}, "plugins": {}})
    assert a_override.check() == []
    assert a_override.bindings()["inherit_labels"] is False

    a_bad = make_altype({"ui": {"labels": "custom"}, "plugins": {}})
    assert any("ui.labels:" in p for p in a_bad.check())


def test_privacy_never_send_blocks_command_plugin(make_altype):
    altype = make_altype({
        "privacy": {"never_send": {"pw": {"when": {"app": "keepassxc"}}}},
        "plugins": {"upper": {"pipe": "tr a-z A-Z"}},
    })
    assert altype.check() == []
    view = done(altype, altype.open({"before": "secret", "app": "KeePassXC"}, "upper"))
    assert any("never_send" in t for t in texts(view))
    assert "SECRET" not in texts(view)


def test_top_level_rules_override_core_and_plugin_settings(tmp_path: Path, make_altype):
    make_script(
        tmp_path / "scripts" / "echo_tone.py",
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "tone = req['settings'].get('tone', 'casual')\n"
        "print(json.dumps({'text': f\"{tone}:{req['text']}\"}), flush=True)\n",
    )
    altype = make_altype({
        "rules": {
            "passwords": {
                "when": {"app": "keepassxc"},
                "never_send": True,
            },
            "claude": {
                "when": {"app": "claude"},
                "clipboard": True,
            },
            "email": {
                "when": {"app": "thunderbird"},
                "plugins": {"echo": {"tone": "formal"}},
            },
        },
        "plugins": {
            "echo": {
                "command": "./scripts/echo_tone.py",
                "settings": {"tone": "casual"},
            },
        },
    })
    assert altype.check() == []
    # Normal app: casual
    v1 = done(altype, altype.open({"before": "hi", "app": "firefox"}, "echo"))
    assert texts(v1) == ["casual:hi"]
    # Matching rule overrides plugin setting to formal
    v2 = done(altype, altype.open({"before": "hi", "app": "Thunderbird"}, "echo"))
    assert texts(v2) == ["formal:hi"]
    # Matching clipboard rule uses clipboard text
    v3 = done(altype, altype.open({"before": "", "clipboard": "copied", "app": "claude"}, "echo"))
    assert texts(v3) == ["casual:copied"]
    # Matching never_send rule blocks the plugin
    v4 = done(altype, altype.open({"before": "pw", "app": "KeePassXC"}, "echo"))
    assert any("never_send" in t for t in texts(v4))


def test_command_settings_deep_merge_and_unknown_key_check(tmp_path: Path, make_altype):
    make_script(
        tmp_path / "scripts" / "echo_settings.py",
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "s = req['settings']\n"
        "print(json.dumps({'text': f\"{s.get('a')}:{s.get('b')}\"}), flush=True)\n",
    )
    altype = make_altype({
        "plugins": {
            "base": {"command": "./scripts/echo_settings.py", "settings": {"a": 1, "b": 2}},
            "child": {"use": "base", "settings": {"b": 9}},
        },
    })
    assert altype.check() == []
    view = done(altype, altype.open({"before": "hi"}, "child"))
    assert texts(view) == ["1:9"]

    bad = make_altype({
        "plugins": {
            "typo": {"command": "./scripts/echo_settings.py", "timout": 5},
        },
    })
    probs = "\n".join(bad.check())
    assert "unknown key 'timout'" in probs
    assert "did you mean timeout?" in probs
