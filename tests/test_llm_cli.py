"""Tests for the standalone altype-llm command plugin (plugins/altype-llm)."""

from __future__ import annotations

import ast
import http.server
import io
import json
import sys
import threading
from pathlib import Path

import pytest
from conftest import done, row, texts

import altype_llm
from altype import llm_cli as legacy_llm_cli
from altype_llm import cli as llm_cli
from altype_llm import presets


def test_altype_llm_has_zero_imports_from_altype():
    pkg_dir = Path(__file__).resolve().parent.parent / "plugins" / "altype-llm" / "src" / "altype_llm"
    py_files = list(pkg_dir.rglob("*.py"))
    assert py_files
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "altype" and not alias.name.startswith("altype."), (
                        f"{path.name} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "altype" and not mod.startswith("altype."), (
                    f"{path.name} imports from {mod}"
                )


def test_run_request_presets_and_config_yaml(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("api: anthropic\nmodel: claude-haiku-4-5\napi_key_command: echo k\n")
    base_ai = llm_cli.load_ai_config(cfg)
    seen: list[tuple[dict, list[dict]]] = []

    def fake(settings, messages, max_tokens):
        seen.append((settings, messages))
        return json.dumps({"rows": [{"text": "I had an apple.", "note": "past tense"}]})

    rows = llm_cli.run_request({"text": "i has apple"}, "rewrite", "", "", base_ai, transport=fake)
    assert rows == [{"text": "I had an apple.", "note": "past tense", "tag": "", "tone": "daily"}]
    assert seen[0][0]["api"] == "anthropic"
    assert seen[0][0]["model"] == "claude-haiku-4-5"

    rows_ask = llm_cli.run_request(
        {"text": "2+2?"},
        "ask",
        "",
        "",
        base_ai,
        transport=lambda s, m, t: json.dumps({"reply": "4", "follow_up": "What about 2+3?"}),
    )
    assert rows_ask == [
        {"text": "4", "note": "reply", "tag": "ask", "apply": "after"},
        {"action": "follow", "title": "Ask: What about 2+3?", "group": "new", "data": {"question": "What about 2+3?"}},
    ]


def test_serve_jsonrpc_in_process(monkeypatch):
    reqs = [
        # `action:` still works as a backward-compatible alias for `preset:`.
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"settings": {"model": "m", "action": "fix"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "altype/open", "params": {"session": "7", "text": "hi"}},
        {"jsonrpc": "2.0", "method": "shutdown"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    rc = llm_cli.main(
        [],
        transport=lambda s, m, t: json.dumps({"rows": [{"text": "Hi.", "note": "cap"}]}),
    )
    assert rc == 0
    msgs = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    assert msgs[0] == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "title": "Fix grammar",
            "description": "Fix grammar and spelling while keeping your wording",
        },
    }
    assert msgs[1] == {
        "jsonrpc": "2.0",
        "method": "altype/row",
        "params": {"session": "7", "row": {"text": "Hi.", "note": "cap", "tag": "fix"}},
    }
    assert msgs[2] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_ask_interactive_prompt_and_followup_jsonrpc(monkeypatch):
    seen_users: list[str] = []
    replies = iter([
        json.dumps({"reply": "Paris is the capital.", "follow_up": "How big is Paris?"}),
        json.dumps({"reply": "About 2 million people.", "follow_up": "What river runs through it?"}),
    ])

    def fake_transport(settings, messages, max_tokens):
        seen_users.append(messages[-1]["content"])
        return next(replies)

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"settings": {"model": "m", "preset": "ask"}}},
        # Empty text opens an inline prompt (input: auto).
        {"jsonrpc": "2.0", "id": 2, "method": "altype/open", "params": {"session": "9", "text": ""}},
        # Empty submit re-prompts.
        {"jsonrpc": "2.0", "id": 3, "method": "altype/submit", "params": {"session": "9", "text": "   "}},
        # Submitting a question returns reply (apply: insert because prompted) + follow-up action.
        {"jsonrpc": "2.0", "id": 4, "method": "altype/submit", "params": {"session": "9", "text": "Capital of France?"}},
        # Picking the follow-up action clears rows and sends the next turn with history.
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "altype/action",
            "params": {"session": "9", "action": "follow", "row": {"data": {"question": "How big is Paris?"}}},
        },
        {"jsonrpc": "2.0", "method": "altype/close", "params": {"session": "9", "how": "esc"}},
        {"jsonrpc": "2.0", "method": "shutdown"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    rc = llm_cli.main([], transport=fake_transport)
    assert rc == 0
    msgs = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    init_res = msgs[0]["result"]
    assert init_res["title"] == "Ask"
    assert init_res["needs_text"] is False
    assert init_res["apply"] == "after"
    assert "description" in init_res

    input_notifs = [m for m in msgs if m.get("method") == "altype/input"]
    assert len(input_notifs) == 2
    assert input_notifs[0]["params"] == {"session": "9", "prompt": "Ask: "}

    clear_notifs = [m for m in msgs if m.get("method") == "altype/clear"]
    assert len(clear_notifs) == 1

    rows = [m["params"]["row"] for m in msgs if m.get("method") == "altype/row"]
    assert rows[0] == {"text": "Paris is the capital.", "note": "reply", "tag": "ask", "apply": "insert"}
    assert rows[1]["action"] == "follow"
    assert rows[2]["text"] == "About 2 million people."
    assert "Q: Capital of France?\nA: Paris is the capital." in seen_users[1]


def test_altype_llm_subprocess_end_to_end_anthropic(tmp_path: Path, make_altype):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            assert self.path == "/v1/messages"
            assert self.headers.get("x-api-key") == "test-key"
            raw_user = body["messages"][0]["content"]
            inner = raw_user.split("<text>\n", 1)[1].split("\n</text>", 1)[0] if "<text>\n" in raw_user else raw_user
            reply = json.dumps({"rows": [{"text": inner.upper(), "note": "mock"}]})
            payload = json.dumps({"content": [{"type": "text", "text": reply}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        cfg_yaml = tmp_path / "plugins" / "altype-llm" / "config.yaml"
        cfg_yaml.parent.mkdir(parents=True)
        cfg_yaml.write_text(
            f"api: anthropic\nbase_url: http://127.0.0.1:{port}\nmodel: claude-haiku\napi_key_command: echo test-key\n"
        )
        altype = make_altype({
            "plugins": {
                "rw-jsonl": {
                    "command": sys.executable,
                    "args": ["-m", "altype_llm", "--jsonl", "--config", str(cfg_yaml), "rewrite"],
                },
                "rw-rpc": {
                    "command": sys.executable,
                    "args": ["-m", "altype.llm_cli", "--config", str(cfg_yaml)],
                    "protocol": "jsonrpc",
                    "settings": {"action": "rewrite"},
                },
            },
        })
        assert altype.check() == []

        v1 = done(altype, altype.open({"before": "hello world"}, "rw-jsonl"))
        assert texts(v1) == ["HELLO WORLD"]
        assert row(v1, "HELLO WORLD")["lines"] == ["mock"]

        v2 = done(altype, altype.open({"before": "warm call"}, "rw-rpc"))
        assert "WARM CALL" in texts(v2)
        assert row(v2, "WARM CALL")["lines"] == ["mock"]
    finally:
        server.shutdown()
        server.server_close()


def test_gptel_style_presets_parents_combinators_and_file_imports(tmp_path: Path, monkeypatch):
    # Altype starts the command in the folder of the plugin's settings file,
    # and relative paths in request settings resolve from there.
    monkeypatch.chdir(tmp_path)
    skills = tmp_path / "skills"
    (skills / "voice").mkdir(parents=True)
    (skills / "voice" / "SKILL.md").write_text("---\nname: voice\n---\nKeep sentences short.\n")
    (tmp_path / "commit.md").write_text("---\ndescription: commit rules\n---\nUse imperative mood.\n")

    presets_yaml = tmp_path / "presets.yaml"
    presets_yaml.write_text(
        """\
presets:
  paper:
    parents: [rewrite]
    title: Paper rewrite
    model: claude-sonnet-4-5
    temperature: 0.2
    tone: formal
    headers:
      merge:
        X-Source: altype
    system:
      append:
        - ./skills/voice
        - Prefer active voice.
"""
    )

    captured: list[tuple[dict, list[dict]]] = []

    def fake_transport(settings, messages, max_tokens):
        captured.append((settings, messages))
        return json.dumps({
            "review": {"ok": True, "comment": "clear"},
            "options": [{"text": "We measured the latency.", "note": "active", "register": "formal"}],
        })

    base_ai = {
        "api": "openai",
        "model": "default-model",
        "api_key_command": "echo k",
        "headers": {"X-Base": "1"},
    }
    rows = llm_cli.run_request(
        {
            "text": "latency was measured by us",
            "settings": {
                "preset": "paper",
                "system": {"append": "./commit.md"},
                "headers": {"merge": {"X-Rule": "2"}},
            },
        },
        "",
        "",
        "",
        base_ai,
        transport=fake_transport,
        base_dir=tmp_path,
    )

    assert rows[0] == {"verdict": {"ok": True, "comment": "clear"}}
    assert rows[1] == {"text": "We measured the latency.", "note": "active", "tag": "", "tone": "formal"}

    eff_settings, messages = captured[-1]
    assert eff_settings["model"] == "claude-sonnet-4-5"
    assert eff_settings["temperature"] == 0.2
    assert eff_settings["headers"] == {"X-Base": "1", "X-Source": "altype", "X-Rule": "2"}
    sys_prompt = messages[0]["content"]
    assert "em dash" in sys_prompt.lower()
    assert "Keep sentences short." in sys_prompt
    assert "name: voice" not in sys_prompt
    assert "Prefer active voice." in sys_prompt
    assert "Use imperative mood." in sys_prompt
    assert 'Required tone for every option: "formal".' in messages[1]["content"]


def test_orthogonal_switches_and_cycle_detection(tmp_path: Path, monkeypatch):
    # Custom preset with review=true, tones=false, explain=false and custom plain-text preset.
    base_ai = {
        "api": "openai",
        "model": "m",
        "api_key_command": "echo k",
        "presets": {
            "strict-check": {
                "parents": ["json"],
                "title": "Strict check",
                "verb": "Check",
                "review": True,
                "tones": False,
                "explain": False,
                "system": "Check grammar strictly.",
            },
            "tldr": {
                "title": "TLDR",
                "format": "text",
                "wrap_text": False,
                "system": "Summarize in 5 words.",
            },
            "cycle-a": {"parents": ["cycle-b"]},
            "cycle-b": {"parents": ["cycle-a"]},
        },
    }

    with pytest.raises(presets.PresetError, match="cycle"):
        presets.resolve_effective(base_ai, {"preset": "cycle-a"}, base_dir=tmp_path)

    # Plain-text custom preset works without being named "ask".
    tldr_rows = llm_cli.run_request(
        {"text": "long text here", "settings": {"preset": "tldr"}},
        "", "", "", base_ai, transport=lambda s, m, t: "Short summary.", base_dir=tmp_path,
    )
    assert tldr_rows == [{"text": "Short summary.", "tag": "tldr"}]

    # JSON-RPC initialize advertises judges=True for custom review=True preset,
    # and altype/details skips LLM call when explain=False.
    calls = 0

    def fake_transport(settings, messages, max_tokens):
        nonlocal calls
        calls += 1
        return json.dumps({
            "review": {"ok": False, "comment": "wrong tense"},
            "options": [{"text": "Fixed.", "note": "tense"}],
        })

    cfg_path = tmp_path / "config.yaml"
    import yaml

    cfg_path.write_text(yaml.safe_dump(base_ai))
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"settings": {"preset": "strict-check"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "altype/open", "params": {"session": "1", "text": "bad"}},
        {"jsonrpc": "2.0", "id": 3, "method": "altype/details", "params": {"session": "1", "row": {"text": "Fixed."}}},
        {"jsonrpc": "2.0", "method": "shutdown"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    rc = llm_cli.main(["--config", str(cfg_path)], transport=fake_transport)
    assert rc == 0
    msgs = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    assert msgs[0] == {"jsonrpc": "2.0", "id": 1, "result": {"title": "Strict check", "verb": "Check", "judges": True}}
    # Verdict emitted, candidate has no tone field because tones=False.
    assert msgs[1]["params"]["row"] == {"verdict": {"ok": False, "comment": "wrong tense"}}
    assert msgs[2]["params"]["row"] == {"text": "Fixed.", "note": "tense", "tag": "strict-check"}
    # altype/details returned empty without calling the LLM a second time.
    assert msgs[4] == {"jsonrpc": "2.0", "id": 3, "result": {"lines": []}}
    assert calls == 1


def test_config_dir_resolution_primary_and_legacy_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ALTYPE_LLM_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    primary = tmp_path / "altype" / "plugins" / "altype-llm" / "config.yaml"
    legacy = tmp_path / "altype" / "llm.yaml"

    # Nothing exists -> defaults to primary path.
    assert presets.resolve_config_path() == primary

    # Only legacy exists -> falls back to legacy.
    legacy.parent.mkdir(parents=True)
    legacy.write_text("model: legacy-model\n")
    assert presets.resolve_config_path() == legacy
    assert llm_cli.load_ai_config()["model"] == "legacy-model"

    # Primary exists -> wins over legacy.
    primary.parent.mkdir(parents=True)
    primary.write_text("model: primary-model\n")
    assert presets.resolve_config_path() == primary
    assert llm_cli.load_ai_config()["model"] == "primary-model"


def test_serve_text_mode_in_process(monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("i has a apple\n"))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    rc = legacy_llm_cli.main(
        ["--text", "fix"],
        transport=lambda s, m, t: json.dumps({"rows": [{"text": "I have an apple.", "note": "grammar"}]}),
    )
    assert rc == 0
    assert buf.getvalue() == "I have an apple.\n"
    assert set(altype_llm.builtin_presets()) == {"rewrite", "fix", "shorten", "polite", "translate", "ask"}


def test_removed_instruction_settings_and_flags_warn(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("api: anthropic\nmodel: m\napi_key_command: echo k\ninstructions: [no-em-dash]\n")
    base_ai = llm_cli.load_ai_config(cfg)
    fake = lambda s, m, t: json.dumps({"rows": [{"text": "I have an apple."}]})  # noqa: E731

    rows = llm_cli.run_request(
        {"text": "i has apple", "settings": {"preset": "fix", "add_instructions": ["commit-style"]}},
        "", "", "", base_ai, transport=fake,
    )
    infos = [r["info"] for r in rows if "info" in r]
    assert infos == [
        "altype-llm: `instructions:` in config.yaml was removed in 0.2.0",
        "altype-llm: `add_instructions:` in plugin settings was removed in 0.2.0",
    ]
    assert [r["text"] for r in rows if "text" in r] == ["I have an apple."]

    # The old flags still parse (their value is not taken as the preset),
    # so the plugin keeps working and warns on stderr in --text mode.
    monkeypatch.setattr(sys, "stdin", io.StringIO("i has a apple\n"))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setenv("ALTYPE_LLM_CONFIG", str(tmp_path / "missing.yaml"))
    rc = llm_cli.main(["--text", "fix", "--instruction", "my-voice", "--instruction-path", "~/x"], transport=fake)
    assert rc == 0
    assert out.getvalue() == "I have an apple.\n"
    assert "`--instruction` was removed" in err.getvalue()
    assert "`--instruction-path` was removed" in err.getvalue()


def test_no_warning_without_removed_settings():
    rows = llm_cli.run_request(
        {"text": "hi", "settings": {"preset": "fix"}}, "", "", "", {"api": "anthropic"},
        transport=lambda s, m, t: json.dumps({"rows": [{"text": "Hi."}]}),
    )
    assert not any("info" in r for r in rows)


def test_unknown_preset_without_own_prompt_is_an_error():
    with pytest.raises(presets.PresetError, match="unknown preset 'shortn'"):
        presets.resolve_effective({}, {"preset": "shortn"})
    # With its own prompt, an unknown name just names that prompt.
    name, state = presets.resolve_effective({}, {"preset": "summarize", "system": "Summarize it."})
    assert (name, state["title"], state["system"]) == ("summarize", "Summarize", "Summarize it.")


def test_missing_prompt_file_is_an_error(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(presets.PresetError, match="prompt file not found"):
        presets.resolve_effective({}, {"preset": "fix", "system": "./prompts/fix.md"})
    # Text with spaces stays text, even when it ends like a file name.
    _name, state = presets.resolve_effective({}, {"preset": "fix", "system": "Follow notes.md"})
    assert state["system"] == "Follow notes.md"


def test_null_request_setting_keeps_the_inherited_value():
    _name, state = presets.resolve_effective({"model": "m1"}, {"preset": "fix", "model": None})
    assert state["model"] == "m1"


def test_json_presets_explain_their_rows():
    for name in ("rewrite", "fix", "shorten", "polite", "translate"):
        assert presets.resolve_effective({}, {"preset": name})[1]["explain"] is True, name
    assert presets.resolve_effective({}, {"preset": "ask"})[1]["explain"] is False


def test_one_shot_jsonl_ask_has_no_follow_up_row(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ALTYPE_LLM_CONFIG", str(tmp_path / "missing.yaml"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"text": "what is rust?"}) + "\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    reply = json.dumps({"reply": "A language.", "follow_up": "Is it fast?"})
    assert llm_cli.main(["--jsonl", "ask"], transport=lambda s, m, t: reply) == 0
    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r.get("text") for r in rows] == ["A language."]
    assert not any(r.get("action") == "follow" for r in rows)


def test_preset_can_extend_the_built_in_it_shadows(tmp_path: Path):
    (tmp_path / "presets.yaml").write_text(
        "presets:\n"
        "  rewrite:\n"
        "    parents: [rewrite]\n"
        "    system:\n"
        "      append: Prefer British spelling.\n"
        "  paper:\n"
        "    parents: [rewrite]\n"
        "  solo:\n"
        "    parents: [solo]\n"
    )
    name, state = presets.resolve_effective({}, {"preset": "rewrite"}, base_dir=tmp_path)
    assert name == "rewrite"
    assert state["title"] == "Rewrite"  # inherited from the built-in rewrite
    assert state["explain"] is True
    assert state["system"].startswith("You help")  # the built-in prompt comes first
    assert state["system"].endswith("Prefer British spelling.")
    # Presets that build on rewrite get the extended one.
    paper = presets.resolve_effective({}, {"preset": "paper"}, base_dir=tmp_path)[1]["system"]
    assert paper.startswith("You help") and paper.count("British") == 1
    with pytest.raises(presets.PresetError, match="no other 'solo' to extend"):
        presets.resolve_effective({}, {"preset": "solo"}, base_dir=tmp_path)


def test_unknown_parent_or_extra_preset_name_is_an_error(tmp_path: Path):
    (tmp_path / "presets.yaml").write_text("presets:\n  mine:\n    parents: [rewirte]\n")
    with pytest.raises(presets.PresetError, match="'mine': unknown parent 'rewirte'"):
        presets.resolve_effective({}, {"preset": "mine"}, base_dir=tmp_path)
    with pytest.raises(presets.PresetError, match="unknown preset 'shortn'"):
        presets.resolve_effective({}, {"preset": ["fix", "shortn"]})


def test_json_fallback_text_is_cleaned():
    rows = llm_cli.run_request(
        {"text": "hi"}, "fix", "", "", {}, transport=lambda s, m, t: "Hi \u2014 there",
    )
    assert rows[0]["text"] == "Hi, there"


def test_prompted_turn_with_text_keeps_apply_after(monkeypatch):
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"settings": {"model": "m", "preset": "ask", "input": "prompt"}}},
        # input: prompt asks even with text at the cursor.
        {"jsonrpc": "2.0", "id": 2, "method": "altype/open", "params": {"session": "3", "text": "Dear Bob,"}},
        {"jsonrpc": "2.0", "id": 3, "method": "altype/submit", "params": {"session": "3", "text": "a greeting?"}},
        {"jsonrpc": "2.0", "method": "shutdown"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    assert llm_cli.main([], transport=lambda s, m, t: json.dumps({"reply": "Hope you are well."})) == 0
    msgs = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    rows = [m["params"]["row"] for m in msgs if m.get("method") == "altype/row"]
    assert rows[0]["apply"] == "after"


def test_one_word_directive_is_not_a_missing_file():
    _name, state = presets.resolve_effective({}, {"preset": "fix", "system": {"append": "/no_think"}})
    assert state["system"].endswith("/no_think")


def test_file_ref_preset_can_extend_the_registry_preset_of_its_name(tmp_path: Path):
    (tmp_path / "mine.yaml").write_text("presets:\n  rewrite:\n    parents: [rewrite]\n    system: {append: Mine.}\n")
    _name, state = presets.resolve_effective({}, {"preset": str(tmp_path / "mine.yaml")})
    assert state["system"].startswith("You help") and state["system"].endswith("Mine.")


def test_request_paths_fall_back_to_the_config_folder(tmp_path: Path, monkeypatch):
    (tmp_path / "fix.md").write_text("Only fix spelling.\n")
    monkeypatch.chdir(tmp_path.parent)  # a shell somewhere else
    _name, state = presets.resolve_effective({}, {"preset": "fix", "system": "./fix.md"}, base_dir=tmp_path)
    assert state["system"] == "Only fix spelling."


def test_config_system_does_not_name_an_unknown_preset():
    # A top-level `system:` is added to every preset's prompt, so it cannot
    # stand in for a missing preset: the typo would run the rewrite prompt.
    with pytest.raises(presets.PresetError, match="unknown preset 'summarize'"):
        presets.resolve_effective({"system": "You summarize text."}, {"preset": "summarize"})


def test_follow_up_reply_wraps_even_with_explain_on():
    long = "word " * 60
    lines = llm_cli.run_details("q", {"text": long}, None, {"follow_up": True, "explain": True})
    assert lines and " ".join(lines) == long.strip()


def test_unknown_name_in_a_list_is_fine_with_your_own_prompt():
    name, state = presets.resolve_effective({}, {"preset": ["fix", "mynotes"], "system": "You tidy notes."})
    assert state["system"] == "You tidy notes."


def test_prompted_turn_without_apply_after_never_replaces_your_text(monkeypatch):
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"settings": {"model": "m", "preset": "ask", "input": "prompt", "apply": "replace"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "altype/open", "params": {"session": "4", "text": "Dear Bob,"}},
        {"jsonrpc": "2.0", "id": 3, "method": "altype/submit", "params": {"session": "4", "text": "a greeting?"}},
        {"jsonrpc": "2.0", "method": "shutdown"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    assert llm_cli.main([], transport=lambda s, m, t: json.dumps({"reply": "Hope you are well."})) == 0
    rows = [json.loads(x)["params"]["row"] for x in buf.getvalue().splitlines() if '"altype/row"' in x]
    assert rows[0]["apply"] == "insert"


def test_file_ref_also_in_preset_paths_applies_once(tmp_path: Path):
    mine = tmp_path / "mine.yaml"
    mine.write_text("presets:\n  rewrite:\n    parents: [rewrite]\n    system: {append: Mine.}\n")
    _name, state = presets.resolve_effective({"preset_paths": [str(mine)]}, {"preset": str(mine)}, base_dir=tmp_path)
    assert state["system"].count("Mine.") == 1
    assert state["system"].startswith("You help")


# A real broken reply: "right" holds two strings joined by "or".
BROKEN_REWRITE = """{
  "review": {
    "ok": false,
    "comment": "Missing words and unclear structure. Needs a verb and clearer phrasing.",
    "mistake": {
      "wrong": "how much 300 can be used for how long",
      "right": "How long will 300 last?" or "How long can I use 300 for?",
      "rule": "Add a main verb and clarify the subject and object"
    }
  },
  "options": [
    {"text": "How long will 300 last?", "note": "Direct, assumes 300 is money or resources", "register": "chat"},
    {"text": "How long can I use 300 for?", "note": "Clearer about duration of usage", "register": "chat"},
    {"text": "What is the duration of 300?", "note": "More formal phrasing for documents", "register": "formal"}
  ]
}"""


def test_broken_json_keeps_the_options_that_still_read():
    rows = llm_cli.run_request(
        {"text": "how much 300 can be used for how long"}, "rewrite", "", "", {},
        transport=lambda s, m, t: BROKEN_REWRITE,
    )
    texts = [r.get("text") for r in rows if "text" in r]
    assert texts == ["How long will 300 last?", "How long can I use 300 for?", "What is the duration of 300?"]
    assert not any("{" in t for t in texts)
    verdicts = [r["verdict"] for r in rows if "verdict" in r]
    assert all(v["ok"] is False and "Missing words" in v["comment"] for v in verdicts)


def test_broken_json_with_nothing_to_keep_is_never_a_row_to_pick():
    rows = llm_cli.run_request(
        {"text": "hi"}, "rewrite", "", "", {},
        transport=lambda s, m, t: '{"options": [{"text": "Hi" "there"}',
    )
    assert rows == [{"info": "altype-llm: the AI's reply was broken JSON. Try again."}]


GOOD_REWRITE = json.dumps({
    "review": {"ok": False, "comment": "Needs a verb.",
               "mistake": {"wrong": "can be used for", "right": "will last", "rule": "Add a main verb"}},
    "options": [{"text": "How long will 300 last?", "note": "direct", "register": "chat"}],
})


def test_broken_reply_is_asked_again_with_the_problem():
    sent: list[list[dict]] = []
    replies = iter([BROKEN_REWRITE, GOOD_REWRITE])

    def fake(settings, messages, max_tokens):
        sent.append(messages)
        return next(replies)

    rows = llm_cli.run_request({"text": "how much 300 can be used"}, "rewrite", "", "", {}, transport=fake)
    assert len(sent) == 2
    retry = sent[1]
    assert retry[-2] == {"role": "assistant", "content": BROKEN_REWRITE}
    assert "not valid JSON" in retry[-1]["content"]
    assert [r["text"] for r in rows if "text" in r] == ["How long will 300 last?"]


@pytest.mark.parametrize("bad, problem", [
    ({"options": "How long will 300 last?"}, '"options" must be a list'),
    ({"options": [{"text": ["a", "b"]}]}, 'option 1 must be an object with a non-empty "text" string'),
    ({"review": {"ok": "no"}, "options": [{"text": "a"}]}, '"ok" must be true, false, or null'),
    ({"review": {"ok": False, "mistake": {"right": ["a", "b"]}}, "options": [{"text": "a"}]},
     '"right" in "mistake" must be one string'),
])
def test_valid_json_in_the_wrong_shape_is_asked_again(bad, problem):
    sent: list[list[dict]] = []
    replies = iter([json.dumps(bad), GOOD_REWRITE])

    def fake(settings, messages, max_tokens):
        sent.append(messages)
        return next(replies)

    llm_cli.run_request({"text": "x"}, "rewrite", "", "", {}, transport=fake)
    assert len(sent) == 2
    assert problem in sent[1][-1]["content"]


def test_good_reply_is_not_checked_twice():
    sent = []
    llm_cli.run_request({"text": "x"}, "rewrite", "", "", {},
                        transport=lambda s, m, t: sent.append(m) or GOOD_REWRITE)
    assert len(sent) == 1


def test_the_instruction_asks_for_one_fix():
    seen = []
    llm_cli.run_request({"text": "x"}, "rewrite", "", "", {},
                        transport=lambda s, m, t: seen.append(m) or GOOD_REWRITE)
    assert 'never two joined by "or"' in seen[0][0]["content"]
