# Altype

Inline text helper that bridges where you type with any tool. A Python core
(`altype serve`), a standalone LLM plugin (`altype-llm`), and an fcitx5 module
in C++ (IBus support is experimental; fcitx5 is the supported frontend today).

## Commands

- Run every check CI runs: `python3 tools/check.py`
- Regenerate Org schema tables: `uv run python tools/gen_docs.py`
- Tests only: `uv run pytest -q` (the fcitx5 tests skip unless fcitx5 is
  installed and the module is built)
- Build the fcitx5 module: `cmake -S fcitx5-altype -B fcitx5-altype/build &&
  cmake --build fcitx5-altype/build` (needs libwininfo through pkg-config)
- Try a list without fcitx5: `altype try "some text" -p rewrite`

## Layout

| Path | What it is |
|---|---|
| `src/altype/` | The core: sessions, subject, rows, keys, edits, command runner, rules |
| `src/altype/plugins/` | Built-in Python plugins (`menu`, `dictionary`) |
| `plugins/altype-llm/` | Standalone `altype-llm` command plugin (zero imports from `altype`, YAML-first gptel-style presets) |
| `fcitx5-altype/` | The fcitx5 module: keys, text, window, drawing the list |
| `systemd/` | The user service that runs `altype serve` |
| `tests/` | pytest tests, including end-to-end fcitx5 tests over D-Bus |
| `tools/check.py` | The checks CI runs (`gen_docs.py --check`, doc punctuation, pytest) |
| `packaging/aur/` | The `altype-git` AUR package (needs the `wininfo` and `python-icu4py` AUR packages) |

