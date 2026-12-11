#!/usr/bin/env python3
"""Generate code-derived Org tables in docs/ from altype's schema constants.

Usage:
  uv run python tools/gen_docs.py          # update docs in place
  uv run python tools/gen_docs.py --check  # exit 1 if docs are out of sync
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Iterable, Sequence

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "plugins" / "altype-llm" / "src"))

from altype import command, config, rules  # noqa: E402
from altype_llm import presets as llm_presets  # noqa: E402


def org_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Format an aligned Org-mode table."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt_row(cells: Sequence[str]) -> str:
        return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths)) + " |"

    sep = "|" + "+".join("-" * (w + 2) for w in widths) + "|"
    lines = [fmt_row(headers), sep, *(fmt_row(r) for r in rows)]
    return "\n".join(lines)


def _check_keys(label: str, actual: Iterable[str], described: dict[str, object]) -> None:
    actual_set = set(actual)
    desc_set = set(described)
    missing = sorted(actual_set - desc_set)
    extra = sorted(desc_set - actual_set)
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing: {missing}")
        if extra:
            parts.append(f"extra: {extra}")
        raise SystemExit(f"gen_docs: {label} out of sync with code ({', '.join(parts)})")


def _fmt_choices(items: Sequence[str]) -> str:
    return ", ".join(f"={v}=" for v in items)


# --- docs/config-schema.org blocks ---

def gen_config_sections() -> str:
    key_names = _fmt_choices(list(config.DEFAULT_KEYS))
    ui_desc = (
        f"List appearance: =labels= ({_fmt_choices(config.LABEL_MODES)}, default ={config.DEFAULT_LABELS}=), "
        f"=hints= ({_fmt_choices(config.HINT_POSITIONS)}, default ={config.DEFAULT_HINTS}=), "
        f"=max_chars= (int, default ={config.DEFAULT_MAX_CHARS}=)."
    )
    meta: dict[str, str] = {
        "triggers": "Maps plugin names to hotkey lists (for example =menu: [Alt+slash]=).",
        "keys": f"Navigation keys inside the list ({key_names}).",
        "ui": ui_desc,
        "privacy": "Global privacy defaults: =mask_secrets= (bool, default =true=), =never_send= (rule map).",
        "text": f"Input text reading and sentence splitting ({_fmt_choices(config.TEXT_SETTINGS)}).",
        "history": f"Session history on disk (off if omitted): {_fmt_choices(config.HISTORY_SETTINGS)}; default keep ={config.DEFAULT_KEEP_DAYS}d=.",
        "rules": "Named per-window overrides. Every rule whose =when:= matches the active window applies in order.",
        "plugins": "Enabled plugins in menu order. Each entry is inline, a =.yaml= path, or uses =use:= to inherit from a =.yaml= file, a local =.py= file, or another plugin.",
    }
    _check_keys("config.SECTIONS", config.SECTIONS, meta)
    rows = [(f"={name}=", "no", meta[name]) for name in config.SECTIONS]
    return org_table(["Section", "Required", "Purpose"], rows)


def gen_rule_filters() -> str:
    meta: dict[str, str] = {
        "app": "App name or Wayland app_id (for example =firefox=, =keepassxc=).",
        "title": "Active window title.",
        "program": "Foreground process name inside a terminal (for example =claude=, =nvim=).",
        "args": "Arguments passed to the foreground program.",
        "command": "Full command line of the foreground program.",
        "cwd": "Current working directory of the foreground program.",
    }
    _check_keys("rules.FILTERS", rules.FILTERS, meta)
    rows = [(f"={name}=", "regex or list", meta[name]) for name in rules.FILTERS]
    return org_table(["Filter (=when:=)", "Type", "Matches against"], rows)


def gen_rule_outcomes() -> str:
    meta: dict[str, tuple[str, str]] = {
        "never_send": ("bool", "Block external plugins and history recording in this window."),
        "mask_secrets": ("bool", "Override global secret masking for this window."),
        "clipboard": ("bool", "Read copied text as the selection in this window."),
        "split_lowercase": ("bool", "Override sentence splitting after lowercase words."),
        "abbreviations": ("list of str", "Override abbreviations that do not end a sentence."),
        "record": ("bool", "Override history recording in this window."),
        "plugins": ("map", "Per-plugin overrides, deep-merged into each plugin's settings (for command plugins, only =settings:=)."),
    }
    _check_keys("config.RULE_OUTCOMES", config.RULE_OUTCOMES, meta)
    rows = [(f"={name}=", meta[name][0], meta[name][1]) for name in config.RULE_OUTCOMES]
    return org_table(["Outcome key", "Type", "Effect"], rows)


# --- docs/command-plugins.org blocks ---

def gen_command_keys() -> str:
    protocols = _fmt_choices(command.PROTOCOLS)
    scopes = _fmt_choices(command.SCOPES)
    applies = _fmt_choices(command.APPLIES)
    meta: dict[str, tuple[str, str]] = {
        "command": ("(either =command= or =pipe=)", "Program to run directly (no shell). Relative paths like =./scripts/fix.py= resolve from the config folder."),
        "args": ("=[]=", "List of string arguments passed to =command=."),
        "env": ("={}=", "Extra environment variables merged into the process environment."),
        "pipe": ("(either =command= or =pipe=)", "Shorthand: runs a shell command string via =/bin/sh -c= with default =protocol: text=."),
        "protocol": ("=jsonl= (=text= for =pipe=)", f"Wire format: {protocols}."),
        "scope": ("=auto=", f"Which text to send and replace by default: {scopes}."),
        "apply": ("=replace=", f"How picking a row edits your text: {applies}."),
        "title": ("plugin name", "Display name in the menu."),
        "description": ('=""=', "Short description shown under the title in the menu."),
        "verb": ('=""=', 'Header prefix before your text (for example, ="Check"=).'),
        "status": ('"<title>..."', 'Status line shown while the command runs (set =""= to hide).'),
        "timeout": ("=15=", "Seconds before Altype stops the command."),
        "needs_text": ("=true=", "Set =false= if the command can run with no text before the cursor or selected."),
        "judges": ("=false=", 'Set =true= if the command emits a =verdict= (shows the "Keep yours" row).'),
        "when": ("(any)", "Standard Altype place filter."),
        "settings": ("={}=", "Plugin-specific settings sent in JSONL/JSON-RPC =settings= (deep-merged with =use:=)."),
    }
    _check_keys("command.RESERVED", command.RESERVED, meta)
    order = [
        "command", "args", "env", "pipe", "protocol", "scope", "apply",
        "title", "description", "verb", "status", "timeout", "needs_text", "judges", "when", "settings",
    ]
    rows = [(f"={name}=", meta[name][0], meta[name][1]) for name in order]
    return org_table(["Key", "Default", "Meaning"], rows)


def gen_llm_presets() -> str:
    rows = [
        (f"={name}=", info.title, info.description)
        for name, info in llm_presets.builtin_presets().items()
    ]
    return org_table(["Preset", "Default title", "Description"], rows)


GENERATORS = {
    "config-sections": gen_config_sections,
    "rule-filters": gen_rule_filters,
    "rule-outcomes": gen_rule_outcomes,
    "command-keys": gen_command_keys,
    "llm-presets": gen_llm_presets,
}

DOC_FILES = [
    ROOT / "docs" / "config-schema.org",
    ROOT / "docs" / "command-plugins.org",
    ROOT / "plugins" / "altype-llm" / "README.org",
]

BLOCK_RE = re.compile(
    r"(# BEGIN: generated ([a-z0-9-]+)\n)(.*?)(# END: generated \2)",
    re.DOTALL,
)


def render_doc(text: str, path: Path) -> str:
    def replace(match: re.Match[str]) -> str:
        header, name, _old, footer = match.groups()
        if name not in GENERATORS:
            raise SystemExit(f"gen_docs: unknown block {name!r} in {path}")
        body = GENERATORS[name]()
        return f"{header}{body}\n{footer}"

    return BLOCK_RE.sub(replace, text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Org doc tables from code.")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any doc is out of date.")
    args = parser.parse_args(argv)

    stale: list[Path] = []
    for path in DOC_FILES:
        old = path.read_text(encoding="utf-8")
        new = render_doc(old, path)
        if new != old:
            if args.check:
                stale.append(path)
            else:
                path.write_text(new, encoding="utf-8")
                print(f"updated {path.relative_to(ROOT)}")

    if stale:
        for path in stale:
            print(f"{path.relative_to(ROOT)}: out of sync with code (run `uv run python tools/gen_docs.py`)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
