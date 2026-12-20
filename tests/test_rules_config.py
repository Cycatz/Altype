from altype import rules
from altype.config import load
from altype.model import Request

GIT = Request(app="kitty", window={"program": "nvim", "command": "nvim .git/COMMIT_EDITMSG", "title": "nvim"})


def test_match_needs_every_filter():
    place = rules.place_of(GIT)
    found = rules.match({
        "gmail": {"when": {"title": "Gmail"}},
        "git": {"when": {"program": "^n?vim$", "args": "COMMIT_EDITMSG"}, "tone": "formal"},
    }, place)
    assert found == ("git", {"when": {"program": "^n?vim$", "args": "COMMIT_EDITMSG"}, "tone": "formal"})
    assert rules.match({"x": {"when": {"program": "^vim$", "args": "COMMIT"}}}, place) is None


def test_list_matches_any_and_app_matches_app_id():
    place = rules.place_of(Request(app="firefox", window={"app_id": "org.mozilla.firefox"}))
    assert rules.when_matches({"app": ["chrome", "mozilla"]}, place)


def test_check_names_filters_outside_when_and_typos():
    problems = rules.check({
        "a": {"title": "x", "tone": "chat"},
        "b": {"when": {"titel": "x"}, "tnoe": "chat"},
        "c": {"when": {"title": "("}},
    }, outcomes=("tone",))
    assert "rule a: 'title' is a filter: put it under when:" in problems
    assert "rule a: no when: (it would never match)" in problems
    assert "rule b: unknown filter 'titel' (did you mean title?)" in problems
    assert "rule b: unknown key 'tnoe' (did you mean tone?)" in problems
    assert any(p.startswith("rule c: title: '(' is not a valid pattern") for p in problems)


def test_config_imports_plugin_files(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "dict.yaml").write_text("books: [a]\n")
    (tmp_path / "config.yaml").write_text(
        "triggers:\n  dictionary: [Alt+slash, Control+Alt+r]\n"
        "keys:\n  pick: Return\n"
        "plugins:\n  dictionary: sub/dict.yaml\n  ai: {}\n  other:\n"
    )
    cfg = load(tmp_path / "config.yaml")
    assert cfg.problems == []
    assert cfg.open == {"dictionary": ["Alt+slash", "Control+Alt+r"]}
    assert cfg.keys["pick"] == ["Return"] and cfg.keys["close"] == ["Escape"]
    assert [(e.name, e.settings) for e in cfg.plugins] == [("dictionary", {"books": ["a"]}), ("ai", {}), ("other", {})]
    assert cfg.plugins[0].path == tmp_path / "sub" / "dict.yaml"


def test_config_checks_key_modifiers(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "triggers:\n  menu: [Ctrl+Alt+slash, ALT+period, Alt+, 'Alt+ ', +, Alt++, '', Control+Alt+slash]\n"
        "keys:\n  close: [Escape, Meta+g, Control+g]\n"
        "  pick: [Meta+Return]\n"
        "plugins:\n  menu: {}\n"
    )
    cfg = load(tmp_path / "config.yaml")
    assert cfg.problems == [
        "config.yaml: triggers.menu: 'Ctrl+Alt+slash' has unknown modifier 'Ctrl' (use Control)",
        "config.yaml: triggers.menu: 'ALT+period' has unknown modifier 'ALT' (use Alt)",
        "config.yaml: triggers.menu: 'Alt+' is missing a key name after '+'",
        "config.yaml: triggers.menu: 'Alt+ ' is missing a key name after '+'",
        "config.yaml: triggers.menu: '+' is missing a key name after '+' (use 'plus' for the + key)",
        "config.yaml: triggers.menu: 'Alt++' is missing a key name after '+' (use 'plus' for the + key)",
        "config.yaml: triggers.menu: key cannot be empty",
        "config.yaml: keys.close: 'Meta+g' has unknown modifier 'Meta'",
        "config.yaml: keys.pick: 'Meta+Return' has unknown modifier 'Meta'",
    ]
    assert cfg.open == {"menu": ["Control+Alt+slash"]}
    assert cfg.keys["close"] == ["Escape", "Control+g"]
    assert cfg.keys["pick"] == ["Return", "KP_Enter"]


def test_config_problems_name_their_file(tmp_path):
    (tmp_path / "bad.yaml").write_text("when: {program: ^n?vim$}\n")
    (tmp_path / "config.yaml").write_text(
        "triger: {}\ntriggers:\n  nope: [a]\nplugins:\n  ai: bad.yaml\n  gone: missing.yaml\n"
    )
    problems = load(tmp_path / "config.yaml").problems
    assert "config.yaml: unknown section 'triger' (did you mean triggers?)" in problems
    assert "config.yaml: triggers.nope: no plugin 'nope' under plugins:" in problems
    assert any(p.startswith("bad.yaml: line 1:") and "put patterns in quotes" in p for p in problems)
    assert "missing.yaml: file not found" in problems


def test_no_config_file_gives_defaults(tmp_path):
    cfg = load(tmp_path / "none.yaml")
    assert cfg.problems == [] and cfg.open == {"menu": ["Alt+slash"]}
    assert [e.name for e in cfg.plugins] == ["rewrite", "translate", "ask", "menu"]


def test_default_keys_only_for_plugins_that_are_on(tmp_path):
    (tmp_path / "config.yaml").write_text("plugins:\n  rewrite: {}\n")
    cfg = load(tmp_path / "config.yaml")
    assert cfg.problems == [] and cfg.open == {}


def test_text_settings_with_place_rules(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "text:\n  abbreviations: [btw]\n  rules:\n    code:\n      when: {app: kitty}\n      split_lowercase: false\n"
    )
    cfg = load(tmp_path / "config.yaml")
    assert cfg.problems == []
    assert cfg.text_settings(rules.place_of(Request(app="slack"))).split_lowercase is True
    code = cfg.text_settings(rules.place_of(Request(app="kitty")))
    assert code.split_lowercase is False and code.abbreviations == ("btw",)


def test_text_settings_are_checked(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "text:\n  split_lowercse: true\n  abbreviations: e.g\n  rules:\n    x:\n      when: {app: a}\n      split_lowercase: maybe\n"
    )
    problems = load(tmp_path / "config.yaml").problems
    assert problems == [
        "config.yaml: text: unknown setting 'split_lowercse' (did you mean split_lowercase?)",
        "config.yaml: text.abbreviations: must be a list of words, like [e.g, vs]",
        "config.yaml: text.rules.x.split_lowercase: must be true or false",
    ]


def test_clipboard_only_where_a_rule_turns_it_on(tmp_path):
    from altype.model import Subject

    (tmp_path / "config.yaml").write_text(
        "text:\n  rules:\n    claude-code:\n      when: {program: ^claude$}\n      clipboard: true\n"
    )
    cfg = load(tmp_path / "config.yaml")
    assert cfg.problems == []
    claude = Request(before="", clipboard="wait me at door", window={"program": "claude"})
    shell = Request(before="", clipboard="hunter2", window={"program": "zsh"})
    assert Subject(claude, text=cfg.text_settings(rules.place_of(claude))).text == "wait me at door"
    assert Subject(shell, text=cfg.text_settings(rules.place_of(shell))).text == ""


def test_starter_config_is_the_defaults(tmp_path):
    from altype.config import write_starter

    path = tmp_path / "altype" / "config.yaml"
    assert write_starter(path) and not write_starter(path)
    cfg, default = load(path), load(tmp_path / "none.yaml")
    assert cfg.problems == []
    assert cfg.open == default.open
    assert [e.name for e in cfg.plugins] == [e.name for e in default.plugins]
    assert cfg.never_send({"app": ["KeePassXC"]}) == "passwords"


def test_example_config_is_valid():
    from pathlib import Path

    example = Path(__file__).resolve().parent.parent / "example" / "config.yaml"
    cfg = load(example)
    assert cfg.problems == []
    names = [e.name for e in cfg.plugins]
    assert "rewrite" in names and "fix" in names and "menu" in names
    fix = next(e for e in cfg.plugins if e.name == "fix")
    assert fix.settings["command"] == "altype-llm"
    assert fix.settings["protocol"] == "jsonrpc"
    assert fix.settings["settings"] == {"preset": "fix"}


def test_readme_example_config_is_valid(tmp_path):
    import re
    from pathlib import Path

    readme = (Path(__file__).resolve().parent.parent / "README.org").read_text(encoding="utf-8")
    blocks = re.findall(r"#\+begin_src yaml\n(.*?)#\+end_src", readme, re.S)
    config_block = next(b for b in blocks if "triggers:" in b and "plugins:" in b)
    (tmp_path / "dictionary.yaml").write_text("books: []\n")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(config_block, encoding="utf-8")
    cfg = load(cfg_path)
    assert cfg.problems == []
    fix = next(e for e in cfg.plugins if e.name == "fix")
    assert fix.settings["settings"]["preset"] == "fix"
    # use: rewrite brings along what fix does not set itself.
    assert fix.settings["command"] == "altype-llm"
    assert fix.settings["protocol"] == "jsonrpc"


def test_altype_version_flag(capsys):
    import pytest

    from altype import __version__
    from altype.cli import main

    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.strip() == f"altype {__version__}"
