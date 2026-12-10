"""Built-in plugins that ship with altype: menu and dictionary."""

from conftest import row, texts, write_stardict

from altype.core import installed_plugins
from altype.plugins.dictionary import Dictionary
from altype.plugins.menu import Menu

PLUGINS = {"dictionary": Dictionary, "menu": Menu}


def test_builtin_plugins_are_installed():
    found = installed_plugins()
    assert found["menu"] is Menu and found["dictionary"] is Dictionary
    for legacy in ("rewrite", "translate", "ask", "prompts", "instructions"):
        assert legacy not in found


def test_dictionary_translates_chinese_and_glosses_english(make_altype, tmp_path):
    write_stardict(tmp_path / "books" / "zh", {
        "失眠": "shī mián\nto suffer from insomnia",
        "了": "le\n(completed action marker)",
        "晚上": "wǎn shang\n1. evening\n2. night\n3. CL:個|个",
    })
    write_stardict(tmp_path / "books" / "en", {"tonight": "*[tə'nait]   -1\nn. 今晚\n(考 1/2)"})
    altype = make_altype({"triggers": {"dictionary": "F1"}, "plugins": {"dictionary": "dict.yaml"}}, plugins=PLUGINS, files={
        "dict.yaml": {"books": ["books/zh", "books/en"]},
    })
    assert altype.check() == []

    view = altype.open({"before": "我今天晚上又失眠了"})
    assert texts(view) == ["suffer from insomnia"]
    result = altype.pick(view["session"], row(view, "suffer from insomnia")["id"])
    assert result["edit"] == {"mode": "before", "delete": 3, "text": "suffer from insomnia了"}

    view = altype.open({"before": "I can't 失眠 tonight"})  # Chinese first
    assert texts(view) == ["suffer from insomnia"]

    view = altype.open({"before": "see you tonight"})
    gloss = row(view, "n. 今晚")
    assert not gloss["pickable"] and gloss["lines"] == ["tonight [tə'nait]"]

    view = altype.open({"before": "今天晚上"})
    assert texts(view) == ["evening", "night"]  # "CL:" lines are left out


def test_dictionary_reports_missing_books(make_altype):
    altype = make_altype({"triggers": {"dictionary": "F1"}, "plugins": {"dictionary": {"books": ["nope/none"]}}}, plugins=PLUGINS)
    assert altype.check() == [f"config.yaml: books: {altype.config.path.parent}/nope/none.ifo: file not found"]


def test_dictionary_looks_up_the_primary_selection(make_altype, tmp_path):
    write_stardict(tmp_path / "books" / "en", {"ubiquitous": "*[ju:]   -1\na. 普遍存在的"})
    altype = make_altype({"triggers": {"dictionary": "F1"}, "plugins": {"dictionary": {"books": ["books/en"]}}},
                       plugins=PLUGINS)
    view = altype.open({"before": "$ ", "primary": "ubiquitous"})
    assert texts(view) == ["a. 普遍存在的"]


def test_dictionary_prompt_modes(make_altype, tmp_path):
    write_stardict(tmp_path / "books" / "zh", {"失眠": "shī mián\nto suffer from insomnia"})
    write_stardict(tmp_path / "books" / "en", {"tonight": "*[tə'nait]\nn. 今晚"})

    # dictionary with prompt: auto opens preedit when empty and inserts only the replacement.
    altype = make_altype(
        {"triggers": {"dictionary": "F1"}, "plugins": {"dictionary": {"books": ["books/zh", "books/en"]}}},
        plugins=PLUGINS,
    )
    assert altype.check() == []
    view = altype.open({"before": ""})
    assert view["input"] == {"prompt": "Dict: "}
    view = altype.submit(view["session"], "失眠")
    assert view["header"] == "Dict: 失眠" and texts(view) == ["suffer from insomnia"]
    edit = altype.pick(view["session"], row(view, "suffer from insomnia")["id"])["edit"]
    assert edit == {"mode": "before", "delete": 0, "text": "suffer from insomnia"}

    # prompt: always opens preedit even when there is text before the cursor.
    altype_always = make_altype(
        {"triggers": {"dictionary": "F1"},
         "plugins": {"dictionary": {"books": ["books/en"], "prompt": "always"}}},
        plugins=PLUGINS,
    )
    assert altype_always.check() == []
    assert altype_always.open({"before": "see you tonight"}, "dictionary")["input"] == {"prompt": "Dict: "}

    # prompt: never says "No text here" when empty; invalid value is reported by check().
    altype_never = make_altype(
        {"triggers": {"dictionary": "F1"},
         "plugins": {"dictionary": {"books": ["books/en"], "prompt": "never"}}},
        plugins=PLUGINS,
    )
    assert texts(altype_never.open({"before": ""}, "dictionary")) == ["No text here: type a sentence, or select some first"]

    altype_bad = make_altype(
        {"triggers": {"dictionary": "F1"},
         "plugins": {"dictionary": {"books": ["books/en"], "prompt": "sometimes"}}},
        plugins=PLUGINS,
    )
    assert any("prompt: must be auto, always, never" in p for p in altype_bad.check())
