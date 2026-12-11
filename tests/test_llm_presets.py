"""altype-llm presets: the README recipes as written, and features combined.

The recipe tests read each `#+name: recipe-...` block from
plugins/altype-llm/README.org, so the docs cannot drift from the code.
"""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

from altype.config import load as load_altype_config
from altype_llm import cli as llm_cli
from altype_llm import presets

README = Path(__file__).resolve().parent.parent / "plugins" / "altype-llm" / "README.org"


def recipe(name: str) -> str:
    """The YAML of the README block named `name`."""
    m = re.search(rf"#\+name: {re.escape(name)}\n#\+begin_src yaml\n(.*?)#\+end_src", README.read_text(), re.S)
    assert m, f"no block {name!r} in {README.name}"
    return m.group(1)


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """An empty config home, so your own presets do not leak into a test."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    folder = tmp_path / "altype-llm"
    folder.mkdir()
    return folder


def resolve(folder: Path, settings: dict, base_ai: dict | None = None) -> tuple[str, dict]:
    return presets.resolve_effective(base_ai or {}, settings, base_dir=folder)


BUILTIN_REWRITE_START = "You help"


# -- the recipes, as the README writes them ------------------------------------


def test_recipe_extend_builtin(home: Path):
    (home / "presets.yaml").write_text(recipe("recipe-extend-builtin"))
    name, state = resolve(home, {"preset": "rewrite"})
    assert (name, state["title"]) == ("rewrite", "Rewrite")
    assert state["system"].startswith(BUILTIN_REWRITE_START)
    assert state["system"].count("Prefer British spelling.") == 1
    assert state["explain"] and state["review"]  # the built-in's switches stay


def test_recipe_variant_and_its_altype_config(home: Path, tmp_path: Path):
    (home / "presets.yaml").write_text(recipe("recipe-variant"))
    _name, state = resolve(home, {"preset": "formal-rewrite"})
    assert (state["title"], state["tone"]) == ("Rewrite (formal)", "formal")
    assert state["system"].startswith(BUILTIN_REWRITE_START)

    (tmp_path / "config.yaml").write_text(recipe("recipe-variant-config"))
    cfg = load_altype_config(tmp_path / "config.yaml")
    assert cfg.problems == []
    formal = next(e for e in cfg.plugins if e.name == "formal")
    assert formal.settings["command"] == "altype-llm"
    assert formal.settings["settings"]["preset"] == "formal-rewrite"


def test_recipe_prompt_file(home: Path):
    (home / "presets.yaml").write_text(recipe("recipe-prompt-file"))
    with pytest.raises(presets.PresetError, match="prompt file not found"):
        resolve(home, {"preset": "my-voice"})  # as the README says: an error
    (home / "voice.md").write_text("---\nname: voice\n---\nKeep sentences short.\n")
    _name, state = resolve(home, {"preset": "my-voice"})
    assert state["system"].startswith(BUILTIN_REWRITE_START)
    assert state["system"].endswith("Keep sentences short.")


def test_recipe_plain_text(home: Path):
    (home / "presets.yaml").write_text(recipe("recipe-plain-text"))
    _name, state = resolve(home, {"preset": "tldr"})
    assert (state["format"], state["apply"], state["wrap_text"]) == ("text", "after", False)
    rows = llm_cli.run_request(
        {"text": "a long text", "settings": {"preset": "tldr"}}, "", "", "", {}, base_dir=home,
        transport=lambda s, m, t: "It is long.",
    )
    assert rows == [{"text": "It is long.", "tag": "tldr", "apply": "after"}]


def test_recipe_per_app(home: Path, tmp_path: Path):
    (tmp_path / "config.yaml").write_text(recipe("recipe-variant-config") + recipe("recipe-per-app"))
    cfg = load_altype_config(tmp_path / "config.yaml")
    assert cfg.problems == []
    rewrite = next(e for e in cfg.plugins if e.name == "rewrite")
    in_mail = cfg.plugin_overrides("rewrite", {"app": ["thunderbird"]})
    assert cfg.plugin_overrides("rewrite", {"app": ["kitty"]}) == {}
    settings = {**rewrite.settings["settings"], **in_mail["settings"]}
    _name, state = resolve(home, settings)
    assert state["tone"] == "formal"


# -- features combined ----------------------------------------------------------


def test_file_preset_extends_builtin_with_relative_prompt_and_settings(home: Path, tmp_path: Path, monkeypatch):
    """A preset file used by path, in its own folder, that extends the built-in
    rewrite under its own name with a relative prompt file. Altype's settings
    add one more line, with a path relative to the plugin's settings folder."""
    elsewhere = tmp_path / "shared"
    elsewhere.mkdir()
    (elsewhere / "voice.md").write_text("Voice line.\n")
    (elsewhere / "mine.yaml").write_text(
        "presets:\n  rewrite:\n    parents: [rewrite]\n    system: {append: ./voice.md}\n"
    )
    plugin_folder = tmp_path / "altype"
    plugin_folder.mkdir()
    (plugin_folder / "extra.md").write_text("Settings line.\n")
    monkeypatch.chdir(plugin_folder)  # Altype starts the command here

    _name, state = resolve(home, {"preset": str(elsewhere / "mine.yaml"), "system": {"append": "./extra.md"}})
    system = state["system"]
    assert system.startswith(BUILTIN_REWRITE_START)
    assert system.index("Voice line.") < system.index("Settings line.")
    assert system.count("Voice line.") == 1


def test_two_parents_share_a_grandparent_once(home: Path):
    (home / "presets.yaml").write_text(
        "presets:\n"
        "  base:\n    abstract: true\n    options: 5\n    system: {append: Base.}\n"
        "  a:\n    parents: [base]\n    system: {append: A.}\n"
        "  b:\n    parents: [base]\n    system: {append: B.}\n"
        "  ab:\n    parents: [a, b]\n    title: Both\n"
    )
    _name, state = resolve(home, {"preset": "ab"})
    assert state["system"] == "Base.\n\nA.\n\nB."
    assert (state["options"], state["title"]) == (5, "Both")


def test_layers_apply_in_order(home: Path):
    """Built-in, your extension of it, a preset on top with a profile, then
    Altype's settings: each adds its line after the one before."""
    (home / "presets.yaml").write_text(
        recipe("recipe-extend-builtin")
        + "  paper:\n    parents: [rewrite]\n    profile: smart\n    system: {append: Paper.}\n"
    )
    base_ai = {"model": "small", "profiles": {"smart": {"model": "big"}}}
    _name, state = resolve(home, {"preset": "paper", "system": {"append": "Rule."}}, base_ai)
    system = state["system"]
    assert system.startswith(BUILTIN_REWRITE_START)
    assert system.index("British") < system.index("Paper.") < system.index("Rule.")
    assert state["model"] == "big"


def test_extension_reaches_ask_through_jsonrpc(home: Path, monkeypatch):
    """The whole path: a JSON-RPC open with a preset you extended."""
    (home / "presets.yaml").write_text("presets:\n  ask:\n    parents: [ask]\n    system: {append: Be brief.}\n")
    (home / "config.yaml").write_text("model: m\n")
    monkeypatch.setenv("ALTYPE_LLM_CONFIG", str(home / "config.yaml"))
    seen: list[str] = []

    def fake(settings, messages, max_tokens):
        seen.append(messages[0]["content"])
        return json.dumps({"reply": "Paris."})

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"settings": {"preset": "ask"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "altype/open", "params": {"session": "1", "text": "Capital of France?"}},
        {"jsonrpc": "2.0", "method": "shutdown"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert llm_cli.main([], transport=fake) == 0
    assert seen and seen[0].count("Be brief.") == 1


# -- removed features give a clear error ---------------------------------------


def test_preset_dirs_was_removed(home: Path):
    with pytest.raises(presets.PresetError, match="preset_dirs: was removed, use preset_paths:"):
        resolve(home, {"preset": "fix", "preset_dirs": [str(home)]})


def test_markdown_preset_file_is_an_error_but_prompt_files_in_a_folder_are_fine(home: Path, tmp_path: Path):
    folder = tmp_path / "mine"
    folder.mkdir()
    (folder / "presets.yaml").write_text("presets:\n  mine:\n    parents: [fix]\n    system: {append: ./voice.md}\n")
    (folder / "voice.md").write_text("---\nname: voice\n---\nVoice line.\n")  # a prompt, not a preset
    _name, state = resolve(home, {"preset": "mine", "preset_paths": [str(folder)]})
    assert state["system"].endswith("Voice line.")
    with pytest.raises(presets.PresetError, match="voice.md: preset files are YAML"):
        resolve(home, {"preset": str(folder / "voice.md")})
