"""Tests for the standalone altype-llm command plugin."""

from __future__ import annotations

import http.server
import io
import json
import sys
import threading
from pathlib import Path

from conftest import done, row, texts

from altype import llm_cli


def test_run_request_presets_and_llm_yaml(tmp_path: Path):
    llm_yaml = tmp_path / "llm.yaml"
    llm_yaml.write_text("api: anthropic\nmodel: claude-haiku-4-5\napi_key_command: echo k\n")
    base_ai = llm_cli.load_ai_config(llm_yaml)
    seen: list[tuple[dict, list[dict]]] = []

    def fake(settings, messages, max_tokens):
        seen.append((settings, messages))
        return json.dumps({"rows": [{"text": "I had an apple.", "note": "past tense"}]})

    rows = llm_cli.run_request({"text": "i has apple"}, "rewrite", "", "", base_ai, transport=fake)
    assert rows == [{"text": "I had an apple.", "note": "past tense", "tag": "", "tone": "daily"}]
    assert seen[0][0]["api"] == "anthropic"
    assert seen[0][0]["model"] == "claude-haiku-4-5"

    rows_ask = llm_cli.run_request(
        {"text": "2+2?"}, "ask", "", "", base_ai, transport=lambda s, m, t: "4"
    )
    assert rows_ask == [{"text": "4", "tag": "ask"}]


def test_serve_jsonrpc_in_process(monkeypatch):
    reqs = [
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
    assert msgs[0] == {"jsonrpc": "2.0", "id": 1, "result": {"title": "Fix grammar"}}
    assert msgs[1] == {
        "jsonrpc": "2.0",
        "method": "altype/row",
        "params": {"session": "7", "row": {"text": "Hi.", "note": "cap", "tag": "fix"}},
    }
    assert msgs[2] == {"jsonrpc": "2.0", "id": 2, "result": {}}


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
        llm_yaml = tmp_path / "llm.yaml"
        llm_yaml.write_text(
            f"api: anthropic\nbase_url: http://127.0.0.1:{port}\nmodel: claude-haiku\napi_key_command: echo test-key\n"
        )
        altype = make_altype({
            "plugins": {
                "rw-jsonl": {
                    "command": sys.executable,
                    "args": ["-m", "altype.llm_cli", "--jsonl", "--config", str(llm_yaml), "rewrite"],
                },
                "rw-rpc": {
                    "command": sys.executable,
                    "args": ["-m", "altype.llm_cli", "--config", str(llm_yaml)],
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



def test_altype_llm_instructions_files_frontmatter_and_add_instructions(tmp_path: Path):
    skills = tmp_path / "skills"
    (skills / "voice").mkdir(parents=True)
    (skills / "voice" / "SKILL.md").write_text("---\nname: voice\n---\nKeep sentences short.\n")
    (skills / "commit.md").write_text("Use imperative mood.\n")

    captured: list[str] = []

    def fake_transport(settings, messages, max_tokens):
        captured.append(messages[0]["content"])
        return json.dumps({"rows": [{"text": "ok"}]})

    base_ai = {
        "api": "openai",
        "model": "m",
        "api_key_command": "echo k",
        "instruction_paths": [str(skills)],
        "instructions": ["no-em-dash", "voice"],
    }

    # Base instructions include built-in no-em-dash + SKILL.md (frontmatter stripped),
    # and per-request add_instructions appends commit.md.
    llm_cli.run_request(
        {"text": "hi", "settings": {"add_instructions": ["commit"]}},
        "rewrite", "", "", base_ai, transport=fake_transport,
    )
    sys_prompt = captured[-1]
    assert "em dash" in sys_prompt.lower()
    assert "Keep sentences short." in sys_prompt
    assert "name: voice" not in sys_prompt
    assert "Use imperative mood." in sys_prompt

    # Setting instructions: [] turns off built-in no-em-dash too.
    llm_cli.run_request(
        {"text": "hi", "settings": {"instructions": []}},
        "rewrite", "", "", {"api": "openai", "model": "m", "api_key_command": "echo k"},
        transport=fake_transport,
    )
    assert "em dash" not in captured[-1].lower()


def test_serve_text_mode_in_process(monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("i has a apple\n"))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    rc = llm_cli.main(
        ["--text", "fix"],
        transport=lambda s, m, t: json.dumps({"rows": [{"text": "I have an apple.", "note": "grammar"}]}),
    )
    assert rc == 0
    assert buf.getvalue() == "I have an apple.\n"
