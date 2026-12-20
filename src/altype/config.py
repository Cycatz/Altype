"""config.yaml and the plugin settings files it imports."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from . import rules
from .model import TextSettings
from .rules import did_you_mean

# No key is built in: these are only the defaults, which config.yaml
# overrides. Key names use the X keysym style fcitx and IBus both parse.
# One key by default: every key altype takes is taken from the app first. The
# menu reaches every plugin, and you can add direct keys for favorites. Nothing
# here needs your own files, and nothing is sent anywhere until you trigger it.
DEFAULT_OPEN: dict[str, list[str]] = {"menu": ["Alt+slash"]}
DEFAULT_PLUGINS: dict[str, Any] = {
    "rewrite": {"command": "altype-llm", "protocol": "jsonrpc", "settings": {"preset": "rewrite"}},
    "translate": {"use": "rewrite", "settings": {"preset": "translate"}},
    "ask": {"use": "rewrite", "settings": {"preset": "ask"}},
    "menu": {},
}
DEFAULT_KEYS: dict[str, list[str]] = {
    "down": ["Down"],
    "up": ["Up"],
    "pick": ["Return", "KP_Enter"],
    "pick-label": ["1", "2", "3", "4", "5", "6", "7", "8", "9"],
    "keep": ["0"],
    "more": ["Right"],
    "less": ["Left"],
    "page-down": ["Page_Down"],
    "page-up": ["Page_Up"],
    "close": ["Escape"],
}
SECTIONS = ("triggers", "keys", "ui", "privacy", "text", "history", "plugins", "rules")
UI_SETTINGS = ("max_chars", "hints", "labels")
HINT_POSITIONS = ("bottom", "top", "off")
LABEL_MODES = ("auto", "override")
DEFAULT_MAX_CHARS = 76
DEFAULT_HINTS = "bottom"
DEFAULT_LABELS = "auto"
PRIVACY_SETTINGS = ("never_send", "mask_secrets")
RULE_OUTCOMES = ("never_send", "mask_secrets", "clipboard", "split_lowercase", "abbreviations", "record", "plugins")
TEXT_SETTINGS = ("split_lowercase", "abbreviations", "clipboard")
HISTORY_SETTINGS = ("record", "keep", "dir", "rules")
DEFAULT_KEEP_DAYS = 14


STARTER = """\
# Altype: inline help for text you type or select, in any app. Altype wrote
# this file because there was none: these are the defaults, to change as you
# like. `altype check` checks it, and Altype rereads it when it changes. The
# README has every setting.

triggers:                     # which key triggers which plugin
  menu: [Alt+slash]           # open all plugins for the text at your cursor
  # rewrite: [Alt+period]     # optional direct shortcut

# history:                    # careful: keeps your text, window titles, and picks on disk
#   keep: 14d

plugins:                      # on, in this order
  rewrite:
    command: altype-llm
    protocol: jsonrpc
    settings:
      preset: rewrite
  translate:
    use: rewrite
    settings:
      preset: translate
  ask:
    use: rewrite
    settings:
      preset: ask
  menu: {}

rules:                        # per-window overrides
  passwords:
    when: {app: "keepassxc|bitwarden|1password"}
    never_send: true
"""


def write_starter(path: Path) -> bool:
    """Writes STARTER to `path` if there is no file there. True if it did."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STARTER, encoding="utf-8")
    return True


def deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """`over` on top of `base`; nested mappings merge, key by key, at any depth."""
    out = dict(base)
    for k, v in over.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def merge_plugin(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """A plugin entry's keys on top of another's (use:, rules:): each key
    replaces the old one, but settings: deep-merges."""
    out = {**base, **over}
    if isinstance(base.get("settings"), dict) and isinstance(over.get("settings"), dict):
        out["settings"] = deep_merge(base["settings"], over["settings"])
    return out


def config_path() -> Path:
    """ALTYPE_CONFIG, else $XDG_CONFIG_HOME/altype/config.yaml."""
    env = os.environ.get("ALTYPE_CONFIG")
    if env:
        return Path(env).expanduser()
    home = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    return home / "altype" / "config.yaml"


@dataclass
class PluginEntry:
    name: str
    settings: dict[str, Any]
    path: Path | None  # the imported settings file, if any
    base: str | None = None  # plugin class name when `use:` names another plugin
    py_path: Path | None = None  # local .py plugin file when `use:` points at one


@dataclass
class Config:
    path: Path
    open: dict[str, list[str]]  # plugin name -> keys that open its list
    keys: dict[str, list[str]]
    plugins: list[PluginEntry]
    problems: list[str] = field(default_factory=list)  # each starts with its file
    text: dict[str, Any] = field(default_factory=dict)
    history: dict[str, Any] | None = None  # None: no history: section, nothing is recorded
    ui: dict[str, Any] = field(default_factory=dict)
    privacy: dict[str, Any] = field(default_factory=dict)
    rules: dict[str, Any] = field(default_factory=dict)

    def max_chars(self) -> int:
        """Maximum visual characters (CJK counts as 2) per popup line; 0 means no cap."""
        val = self.ui.get("max_chars", DEFAULT_MAX_CHARS)
        return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else DEFAULT_MAX_CHARS

    def hints(self) -> str:
        """Where to draw key hints: bottom, top, or off."""
        val = self.ui.get("hints", DEFAULT_HINTS)
        if val is False:
            return "off"
        return val if val in HINT_POSITIONS else DEFAULT_HINTS

    def inherit_labels(self) -> bool:
        """True to inherit the active input method's candidate labels in fcitx5."""
        return self.ui.get("labels", DEFAULT_LABELS) != "override"

    def matching_rules(self, place: Any) -> list[tuple[str, dict[str, Any]]]:
        """All top-level rules matching `place`, in config order."""
        if not isinstance(self.rules, dict):
            return []
        matched: list[tuple[str, dict[str, Any]]] = []
        for name, rule in self.rules.items():
            if isinstance(rule, dict) and rules.when_matches(rule.get("when"), place):
                matched.append((str(name), rule))
        return matched

    def plugin_overrides(self, plugin_name: str, place: Any) -> dict[str, Any]:
        """Merged per-window overrides for `plugin_name` from matching top-level rules."""
        out: dict[str, Any] = {}
        for _, rule in self.matching_rules(place):
            plugs = rule.get("plugins")
            if isinstance(plugs, dict) and isinstance(plugs.get(plugin_name), dict):
                out = merge_plugin(out, plugs[plugin_name])
        return out

    def never_send(self, place: Any) -> str | None:
        """The never_send rule that matches here, or None."""
        blocked: str | None = None
        for name, rule in self.matching_rules(place):
            if "never_send" in rule:
                blocked = name if rule["never_send"] is True else None
        if blocked is not None:
            return blocked
        found = rules.match(self.privacy.get("never_send"), place)
        return found[0] if found else None

    def records(self, place: Any) -> bool:
        """True if history records a list here. Never where never_send
        matches: what may not leave the machine is not kept either."""
        if self.history is None or self.never_send(place):
            return False
        record = self.history.get("record", True)
        found = rules.match(self.history.get("rules"), place)
        if found and isinstance(found[1].get("record"), bool):
            record = found[1]["record"]
        for _, rule in self.matching_rules(place):
            if isinstance(rule.get("record"), bool):
                record = rule["record"]
        return record is True

    def keep_days(self) -> int | None:
        """Days to keep history, or None to keep it forever."""
        raw = (self.history or {}).get("keep")
        if raw is None:
            return DEFAULT_KEEP_DAYS
        days = parse_days(raw)
        if days == 0:
            return None
        return days if days is not None else DEFAULT_KEEP_DAYS

    def history_dir(self) -> Path:
        raw = (self.history or {}).get("dir")
        if raw:
            folder = Path(str(raw)).expanduser()
            return folder if folder.is_absolute() else self.path.parent / folder
        state = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser()
        return state / "altype" / "history"

    def text_settings(self, place: Any) -> TextSettings:
        """The text: settings, with the first matching rule's on top."""
        merged = {k: v for k, v in self.text.items() if k in TEXT_SETTINGS}
        found = rules.match(self.text.get("rules"), place)
        if found:
            merged.update({k: v for k, v in found[1].items() if k in TEXT_SETTINGS})
        out = TextSettings()
        if isinstance(merged.get("split_lowercase"), bool):
            out = replace(out, split_lowercase=merged["split_lowercase"])
        if isinstance(merged.get("abbreviations"), list):
            out = replace(out, abbreviations=tuple(str(a) for a in merged["abbreviations"]))
        if isinstance(merged.get("clipboard"), bool):
            out = replace(out, clipboard=merged["clipboard"])
        if isinstance(self.privacy.get("mask_secrets"), bool):
            out = replace(out, mask_secrets=self.privacy["mask_secrets"])
        for _, rule in self.matching_rules(place):
            if isinstance(rule.get("split_lowercase"), bool):
                out = replace(out, split_lowercase=rule["split_lowercase"])
            if isinstance(rule.get("abbreviations"), list) and all(isinstance(a, str) for a in rule["abbreviations"]):
                out = replace(out, abbreviations=tuple(a.lower() for a in rule["abbreviations"]))
            if isinstance(rule.get("clipboard"), bool):
                out = replace(out, clipboard=rule["clipboard"])
            if isinstance(rule.get("mask_secrets"), bool):
                out = replace(out, mask_secrets=rule["mask_secrets"])
        return out


def parse_days(value: Any) -> int | None:
    """14, "14d", "2w", or "forever" (0) as days; None if it is none of these."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value or "").strip().lower()
    if text == "forever":
        return 0
    m = re.fullmatch(r"(\d+)\s*([dw]?)", text)
    if not m or int(m.group(1)) <= 0:
        return None
    return int(m.group(1)) * (7 if m.group(2) == "w" else 1)


def _read_yaml(path: Path) -> tuple[Any, str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "file not found"
    except OSError as e:
        return None, f"cannot read it: {e.strerror}"
    try:
        return yaml.safe_load(text), None
    except yaml.YAMLError as e:
        return None, _yaml_problem(e, text)


def _yaml_problem(e: yaml.YAMLError, text: str) -> str:
    mark = getattr(e, "problem_mark", None)
    where = f"line {mark.line + 1}: " if mark else ""
    hint = ""
    lines = text.splitlines()
    line = lines[mark.line] if mark and mark.line < len(lines) else ""
    if "{" in line or "[" in line:
        hint = " (inside { } or [ ], put patterns in quotes, or write them as indented lines)"
    elif re.search(r":\s*[*&!%@`|>]", line):
        hint = " (put a value that starts with * & ! % @ ` | > in quotes)"
    return f"{where}{getattr(e, 'problem', None) or 'not valid YAML'}{hint}"


KEY_MODIFIERS = ("Control", "Alt", "Shift", "Super", "Hyper")
MODIFIER_CANON = {m.lower(): m for m in KEY_MODIFIERS}
MODIFIER_ALIASES = {
    "ctrl": "Control",
    "ctl": "Control",
    "win": "Super",
    "windows": "Super",
    "cmd": "Super",
    "command": "Super",
    "option": "Alt",
    "opt": "Alt",
}


def _key_list(value: Any) -> list[str] | None:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, (str, int)) for v in value):
        return [str(v) for v in value]
    return None


def _check_keys(keys: list[str], where: str, section: str, name: str) -> tuple[list[str], list[str]]:
    valid: list[str] = []
    problems: list[str] = []
    for key in keys:
        if not key.strip():
            problems.append(f"{where}: {section}.{name}: key cannot be empty")
            continue
        if "+" not in key:
            valid.append(key)
            continue
        if key == "+" or key.endswith("++"):
            problems.append(f"{where}: {section}.{name}: {key!r} is missing a key name after '+' (use 'plus' for the + key)")
            continue
        *mods, sym = key.split("+")
        key_problems: list[str] = []
        for mod in mods:
            if not mod:
                key_problems.append(f"{where}: {section}.{name}: {key!r} has an empty modifier before '+'")
                continue
            if mod not in KEY_MODIFIERS:
                fix = MODIFIER_CANON.get(mod.lower()) or MODIFIER_ALIASES.get(mod.lower())
                hint = f" (use {fix})" if fix else did_you_mean(mod, KEY_MODIFIERS)
                key_problems.append(f"{where}: {section}.{name}: {key!r} has unknown modifier {mod!r}{hint}")
        if not sym.strip():
            key_problems.append(f"{where}: {section}.{name}: {key!r} is missing a key name after '+'")
        if key_problems:
            problems += key_problems
        else:
            valid.append(key)
    return valid, problems


def load(path: Path | None = None) -> Config:
    """Reads config.yaml and its plugin files. Never raises: problems are
    collected, and broken parts fall back to defaults."""
    path = path or config_path()
    where = path.name
    problems: list[str] = []
    data, error = _read_yaml(path)
    if error == "file not found":
        data, error = {}, None
    if error:
        problems.append(f"{where}: {error}")
        data = {}
    if not isinstance(data, dict):
        problems.append(f"{where}: must hold settings like triggers: and plugins:")
        data = {}
    for name in data:
        if name not in SECTIONS:
            problems.append(f"{where}: unknown section {name!r}{did_you_mean(name, SECTIONS)}")

    # triggers: which keys trigger which plugin
    opens: dict[str, list[str]] = {}
    has_triggers = "triggers" in data
    raw = data.get("triggers", DEFAULT_OPEN) if has_triggers else DEFAULT_OPEN
    if not isinstance(raw, dict):
        problems.append(f"{where}: triggers: must give each plugin its keys, like menu: [Alt+slash]")
        raw = DEFAULT_OPEN
    for name, value in raw.items():
        keys_list = _key_list(value)
        if keys_list is None:
            problems.append(f"{where}: triggers.{name}: must be a key or a list of keys")
        else:
            valid_keys, key_problems = _check_keys(keys_list, where, "triggers", str(name))
            opens[str(name)] = valid_keys
            problems += key_problems

    # keys
    keys = {k: list(v) for k, v in DEFAULT_KEYS.items()}
    raw = data.get("keys") or {}
    if not isinstance(raw, dict):
        problems.append(f"{where}: keys: must name actions, like close: [Escape]")
        raw = {}
    for action, value in raw.items():
        keys_list = _key_list(value)
        if keys_list is None:
            problems.append(f"{where}: keys.{action}: must be a key or a list of keys")
        else:
            valid_keys, key_problems = _check_keys(keys_list, where, "keys", str(action))
            problems += key_problems
            if valid_keys or str(action) not in DEFAULT_KEYS:
                keys[str(action)] = valid_keys  # plugins may add actions, so any name is allowed

    # privacy: never_send rules and secret masking (applies to every plugin)
    privacy = data.get("privacy") or {}
    if not isinstance(privacy, dict):
        problems.append(f"{where}: privacy: must hold settings like never_send: and mask_secrets:")
        privacy = {}
    for key in privacy:
        if key not in PRIVACY_SETTINGS:
            problems.append(f"{where}: privacy: unknown setting {key!r}{did_you_mean(key, PRIVACY_SETTINGS)}")
    if "mask_secrets" in privacy and not isinstance(privacy["mask_secrets"], bool):
        problems.append(f"{where}: privacy.mask_secrets: must be true or false")
    problems += [f"{where}: privacy.{p}" for p in rules.check(privacy.get("never_send"), outcomes=())]

    # text
    text = data.get("text") or {}
    if not isinstance(text, dict):
        problems.append(f"{where}: text: must hold settings, like split_lowercase: false")
        text = {}

    def check_text(prefix: str, values: dict[str, Any]) -> None:
        for flag in ("split_lowercase", "clipboard"):
            if flag in values and not isinstance(values[flag], bool):
                problems.append(f"{where}: {prefix}{flag}: must be true or false")
        abbr = values.get("abbreviations")
        if abbr is not None and not (isinstance(abbr, list) and all(isinstance(a, str) for a in abbr)):
            problems.append(f"{where}: {prefix}abbreviations: must be a list of words, like [e.g, vs]")

    for key in text:
        if key not in (*TEXT_SETTINGS, "rules"):
            problems.append(f"{where}: text: unknown setting {key!r}{did_you_mean(key, (*TEXT_SETTINGS, 'rules'))}")
    check_text("text.", text)
    problems += [f"{where}: text.{p}" for p in rules.check(text.get("rules"), outcomes=TEXT_SETTINGS)]
    for name, rule in (text.get("rules") or {}).items() if isinstance(text.get("rules"), dict) else []:
        if isinstance(rule, dict):
            check_text(f"text.rules.{name}.", rule)

    # history: your lists with their content, on your machine; off without it
    history = data.get("history")
    if "history" in data and history is None:
        history = {}
    if history is not None and not isinstance(history, dict):
        problems.append(f"{where}: history: must hold settings, like keep: 14d")
        history = None
    if isinstance(history, dict):
        for key in history:
            if key not in HISTORY_SETTINGS:
                problems.append(f"{where}: history: unknown setting {key!r}{did_you_mean(key, HISTORY_SETTINGS)}")
        if "record" in history and not isinstance(history["record"], bool):
            problems.append(f"{where}: history.record: must be true or false")
        if "keep" in history and parse_days(history["keep"]) is None:
            problems.append(f"{where}: history.keep: must be days, like 14d, 2w, or forever")
        problems += [f"{where}: history.{p}" for p in rules.check(history.get("rules"), outcomes=("record",))]
        for name, rule in (history.get("rules") or {}).items() if isinstance(history.get("rules"), dict) else []:
            if isinstance(rule, dict) and "record" in rule and not isinstance(rule["record"], bool):
                problems.append(f"{where}: history.rules.{name}.record: must be true or false")

    # rules: unified per-window overrides
    top_rules = data.get("rules") or {}
    if not isinstance(top_rules, dict):
        problems.append(f"{where}: rules: must name rules with when: and overrides")
        top_rules = {}
    problems += [f"{where}: {p}" for p in rules.check(top_rules, outcomes=RULE_OUTCOMES)]
    for rname, rule in top_rules.items():
        if not isinstance(rule, dict):
            continue
        for flag in ("never_send", "mask_secrets", "clipboard", "split_lowercase", "record"):
            if flag in rule and not isinstance(rule[flag], bool):
                problems.append(f"{where}: rules.{rname}.{flag}: must be true or false")
        abbr = rule.get("abbreviations")
        if abbr is not None and not (isinstance(abbr, list) and all(isinstance(a, str) for a in abbr)):
            problems.append(f"{where}: rules.{rname}.abbreviations: must be a list of words, like [e.g, vs]")
        rplugs = rule.get("plugins")
        if rplugs is not None:
            if not isinstance(rplugs, dict):
                problems.append(f"{where}: rules.{rname}.plugins: must map plugin names to setting overrides")
            else:
                for pname, pvals in rplugs.items():
                    if not isinstance(pvals, dict):
                        problems.append(f"{where}: rules.{rname}.plugins.{pname}: must be a mapping of settings")

    # ui
    ui = data.get("ui") or {}
    if not isinstance(ui, dict):
        problems.append(f"{where}: ui: must hold settings, like max_chars: 76")
        ui = {}
    for key in ui:
        if key not in UI_SETTINGS:
            problems.append(f"{where}: ui: unknown setting {key!r}{did_you_mean(key, UI_SETTINGS)}")
    mc = ui.get("max_chars")
    if mc is not None and (isinstance(mc, bool) or not isinstance(mc, int) or mc < 0 or (0 < mc < 20)):
        problems.append(f"{where}: ui.max_chars: must be 0 (no cap) or at least 20")
    hints = ui.get("hints")
    if hints is not None and hints is not False and hints not in HINT_POSITIONS:
        problems.append(f"{where}: ui.hints: must be {', '.join(HINT_POSITIONS)}")
    labels_mode = ui.get("labels")
    if labels_mode is not None and labels_mode not in LABEL_MODES:
        problems.append(f"{where}: ui.labels: must be {', '.join(LABEL_MODES)}")

    def _load_yaml_dict(ref: str, base_dir: Path) -> tuple[dict[str, Any], Path]:
        file = Path(ref).expanduser()
        if not file.is_absolute():
            file = base_dir / file
        loaded, error = _read_yaml(file)
        if error:
            problems.append(f"{file.name}: {error}")
            return {}, file
        if loaded is None:
            return {}, file
        if not isinstance(loaded, dict):
            problems.append(f"{file.name}: must hold the plugin's settings")
            return {}, file
        return loaded, file

    def _resolve_ref_path(ref: str, base_dir: Path) -> Path:
        file = Path(ref).expanduser()
        return file if file.is_absolute() else base_dir / file

    def _is_py_ref(ref: str) -> bool:
        return ref.endswith(".py")

    def _is_file_ref(ref: str, base_dir: Path) -> bool:
        return ref.endswith((".yaml", ".yml")) or "/" in ref or ref.startswith("~") or (base_dir / ref).is_file()

    # plugins, each with its settings inline, in an imported file, or via `use:`
    entries: list[PluginEntry] = []
    raw = data.get("plugins", DEFAULT_PLUGINS) or {}
    if not isinstance(raw, dict):
        problems.append(f"{where}: plugins: must name plugins, like dictionary: dictionary.yaml")
        raw = {}
    for name, value in raw.items():
        name = str(name)
        if value is None:
            entries.append(PluginEntry(name, {}, None))
            continue
        if isinstance(value, dict):
            if "use" not in value:
                entries.append(PluginEntry(name, value, None))
                continue
            ref = value["use"]
            overrides = {k: v for k, v in value.items() if k != "use"}
            if not isinstance(ref, str) or not ref.strip():
                problems.append(f"{where}: plugins.{name}.use: must be a plugin name, YAML file, or .py file")
                entries.append(PluginEntry(name, overrides, None))
                continue
            if _is_py_ref(ref):
                entries.append(PluginEntry(name, overrides, None, py_path=_resolve_ref_path(ref, path.parent)))
            elif _is_file_ref(ref, path.parent):
                base_settings, file = _load_yaml_dict(ref, path.parent)
                raw_use = base_settings.get("use") if isinstance(base_settings.get("use"), str) else None
                base_py = _resolve_ref_path(raw_use, file.parent) if raw_use and _is_py_ref(raw_use) else None
                base_name = None if base_py is not None else raw_use
                merged = merge_plugin({k: v for k, v in base_settings.items() if k != "use"}, overrides)
                entries.append(PluginEntry(name, merged, file, base=base_name, py_path=base_py))
            else:
                entries.append(PluginEntry(name, overrides, None, base=ref))
            continue
        if not isinstance(value, str):
            problems.append(f"{where}: plugins.{name}: give a settings file, or {{}} for the defaults")
            continue
        settings, file = _load_yaml_dict(value, path.parent)
        raw_use = settings.get("use") if isinstance(settings.get("use"), str) else None
        base_py = _resolve_ref_path(raw_use, file.parent) if raw_use and _is_py_ref(raw_use) else None
        base_name = None if base_py is not None else raw_use
        if raw_use:
            settings = {k: v for k, v in settings.items() if k != "use"}
        entries.append(PluginEntry(name, settings, file, base=base_name, py_path=base_py))

    # Resolve plugin-to-plugin `use:` inheritance (settings + base class)
    by_name = {e.name: e for e in entries}
    for entry in entries:
        if not entry.base or entry.base not in by_name:
            continue
        chain: list[PluginEntry] = []
        seen = {entry.name}
        cur_name: str | None = entry.base
        while cur_name and cur_name in by_name:
            if cur_name in seen:
                problems.append(f"{where}: plugins.{entry.name}.use: cycle involving {cur_name!r}")
                break
            seen.add(cur_name)
            parent = by_name[cur_name]
            chain.append(parent)
            cur_name = parent.base
        if chain:
            merged: dict[str, Any] = {}
            for parent in reversed(chain):
                merged = merge_plugin(merged, parent.settings)
            entry.settings = merge_plugin(merged, entry.settings)
            entry.base = chain[-1].base or chain[-1].name
            if entry.py_path is None:
                entry.py_path = next((p.py_path for p in chain if p.py_path is not None), None)
            if entry.path is None:
                entry.path = next((p.path for p in chain if p.path is not None), None)

    names = [e.name for e in entries]
    if not has_triggers:  # the default keys, for the default plugins that are on
        opens = {k: v for k, v in opens.items() if k.partition(":")[0] in names}
    for name in opens:
        plugin = name.partition(":")[0]
        if plugin not in names:
            problems.append(f"{where}: triggers.{name}: no plugin {plugin!r} under plugins:{did_you_mean(plugin, names)}")
    return Config(path, opens, keys, entries, problems, text, history, ui, privacy, top_rules)
