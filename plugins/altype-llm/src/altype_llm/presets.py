"""YAML-first, gptel-style composable preset loader and resolver for altype-llm.

A preset is a partial overlay over runtime options defined in YAML:
- inline under `presets:` in `~/.config/altype/plugins/altype-llm/config.yaml`,
- in `~/.config/altype/plugins/altype-llm/presets.yaml`,
- in additional files or folders listed in `preset_paths:`, or
- in the built-in `presets.yaml`.

Presets support:
- `parents`: single preset name/path or list, applied left-to-right
  (diamond-safe, cycle-checked).
- Combinators on any option:
    {append: ...}   concatenate strings (with blank line) or lists
    {prepend: ...}  prepend strings (with blank line) or lists
    {merge: ...}    deep-merge mappings (for example `headers:`)
  Plain values replace the inherited value.
- File imports on prompt fields (`system`, `explain_prompt`): a string pointing
  to a `.md` / `.txt` file (or a folder containing `SKILL.md`) is read and its
  YAML frontmatter stripped, cached by mtime.
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from . import transports

BUILTIN_PRESETS_FILE = Path(__file__).resolve().parent / "presets.yaml"
BUILTIN_ORDER = ("rewrite", "fix", "shorten", "polite", "translate", "ask")

COMBINATOR_KEYS = frozenset({"append", "prepend", "merge"})
PROMPT_FIELDS = frozenset({"system", "explain_prompt"})
FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)", re.S)

DEFAULT_PRESET_STATE: dict[str, Any] = {
    "title": "",
    "verb": "",
    "description": "",
    "abstract": False,
    "format": "json",
    "wrap_text": None,
    "apply": "replace",
    "input": "text",
    "input_prompt": "",
    "follow_up": False,
    "review": False,
    "tones": False,
    "explain": False,
    "explain_prompt": "",
    "context": 0,
    "options": 3,
    "avoid_em_dash": True,
    "about_you": "",
    "tone": "auto",
    "tag": None,
    "user_prompt": "",
    "system": "",
    "headers": {},
}

_CONFIG_META_KEYS = frozenset({
    "profiles",
    "default",
    "presets",
    "preset_paths",
    "preset_dirs",
})

_YAML_CACHE: dict[Path, tuple[int, Any]] = {}
_TEXT_CACHE: dict[Path, tuple[int, str]] = {}


class PresetError(ValueError):
    """Invalid preset definition, missing file, or inheritance cycle."""


@dataclass(frozen=True)
class PresetInfo:
    name: str
    title: str
    description: str
    source: str
    abstract: bool = False


@dataclass(frozen=True)
class _PresetDef:
    name: str
    raw: dict[str, Any]
    source: str
    source_dir: Path | None


def default_config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    return base / "altype" / "plugins" / "altype-llm"


def legacy_config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    return base / "altype" / "llm.yaml"


def resolve_config_path(config_file: Path | None = None) -> Path:
    """Resolve the active altype-llm config path.

    Priority:
    1. Explicit `--config` path
    2. `$ALTYPE_LLM_CONFIG`
    3. `~/.config/altype/plugins/altype-llm/config.yaml`
    4. Legacy `~/.config/altype/llm.yaml` (if primary does not exist)
    """
    if config_file is not None:
        return config_file.expanduser()
    if env := os.environ.get("ALTYPE_LLM_CONFIG"):
        return Path(env).expanduser()
    primary = default_config_dir() / "config.yaml"
    if primary.is_file():
        return primary
    legacy = legacy_config_path()
    if legacy.is_file():
        return legacy
    return primary


def str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v is not None and str(v) != ""]
    return []


def _is_combinator(value: Any) -> bool:
    return isinstance(value, dict) and bool(value) and set(value).issubset(COMBINATOR_KEYS)


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_yaml_cached(path: Path) -> Any:
    resolved = path.resolve()
    mtime = resolved.stat().st_mtime_ns
    cached = _YAML_CACHE.get(resolved)
    if cached is None or cached[0] != mtime:
        data = yaml.safe_load(resolved.read_text(encoding="utf-8"))
        cached = (mtime, data)
        _YAML_CACHE[resolved] = cached
    return copy.deepcopy(cached[1])


def _read_prompt_file(path: Path) -> str:
    resolved = path.resolve()
    mtime = resolved.stat().st_mtime_ns
    cached = _TEXT_CACHE.get(resolved)
    if cached is None or cached[0] != mtime:
        text = FRONTMATTER_RE.sub("", resolved.read_text(encoding="utf-8")).strip()
        cached = (mtime, text)
        _TEXT_CACHE[resolved] = cached
    return cached[1]


def _looks_like_text_file(value: str) -> bool:
    if "\n" in value or not value.strip():
        return False
    s = value.strip()
    return (
        s.startswith(("./", "../", "/", "~/"))
        or s.endswith((".md", ".txt"))
    )


def _clearly_a_path(text: str) -> bool:
    """A one-word value that can only mean a file: it ends in .md or .txt, or
    has a "/" after its first character (`./x`, `~/x`, `/a/b`). A single
    leading "/" is not enough: `/no_think` is a model directive."""
    s = text.strip()
    return not any(c.isspace() for c in s) and (s.endswith((".md", ".txt")) or "/" in s[1:])


def _resolve_prompt_atom(value: Any, base_dir: Path | list[Path] | None) -> str:
    """`base_dir` may be a list of folders: a relative path uses the first
    folder where it exists."""
    if value is None:
        return ""
    if isinstance(value, list):
        parts = [_resolve_prompt_atom(item, base_dir) for item in value]
        return "\n\n".join(p for p in parts if p)
    text = str(value)
    if _looks_like_text_file(text):
        raw = Path(text.strip()).expanduser()
        dirs = base_dir if isinstance(base_dir, list) else [base_dir] if base_dir is not None else []
        tries = [raw] if raw.is_absolute() or not dirs else [d / raw for d in dirs]
        for p in tries:
            if p.is_file():
                return _read_prompt_file(p)
            if p.is_dir() and (p / "SKILL.md").is_file():
                return _read_prompt_file(p / "SKILL.md")
        if _clearly_a_path(text):
            # Sending the path itself as the prompt would quietly give the
            # model a useless instruction.
            raise PresetError(f"prompt file not found: {tries[0]}")
    return text.strip()


def _resolve_prompt_value(value: Any, base_dir: Path | list[Path] | None) -> Any:
    if _is_combinator(value):
        out: dict[str, Any] = {}
        for ck, cv in value.items():
            if ck in ("append", "prepend"):
                out[ck] = _resolve_prompt_atom(cv, base_dir)
            else:
                out[ck] = copy.deepcopy(cv)
        return out
    return _resolve_prompt_atom(value, base_dir)


def _apply_combinator(existing: Any, comb: dict[str, Any]) -> Any:
    result = copy.deepcopy(existing)
    if "prepend" in comb:
        val = comb["prepend"]
        if isinstance(val, list) or isinstance(result, list):
            left = list(val) if isinstance(val, list) else ([val] if val is not None else [])
            right = list(result) if isinstance(result, list) else ([result] if result else [])
            result = left + right
        else:
            left_s = str(val or "").strip()
            right_s = str(result or "").strip()
            result = "\n\n".join(p for p in (left_s, right_s) if p)
    if "append" in comb:
        val = comb["append"]
        if isinstance(val, list) or isinstance(result, list):
            left = list(result) if isinstance(result, list) else ([result] if result else [])
            right = list(val) if isinstance(val, list) else ([val] if val is not None else [])
            result = left + right
        else:
            left_s = str(result or "").strip()
            right_s = str(val or "").strip()
            result = "\n\n".join(p for p in (left_s, right_s) if p)
    if "merge" in comb:
        val = comb["merge"]
        if isinstance(val, dict):
            base_d = result if isinstance(result, dict) else {}
            result = _deep_merge(base_d, val)
    return result


def apply_overlay(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    source_dir: Path | list[Path] | None = None,
) -> dict[str, Any]:
    """Overlay `overlay` onto `base` with gptel-style replace/append/prepend/merge."""
    out = copy.deepcopy(base)
    for k, v in overlay.items():
        if k in ("parents", "preset", "action", "preset_paths", "preset_dirs"):
            continue
        val = _resolve_prompt_value(v, source_dir) if k in PROMPT_FIELDS else v
        if _is_combinator(val):
            out[k] = _apply_combinator(out.get(k), val)
        else:
            out[k] = copy.deepcopy(val)
    return out


def _parse_markdown_preset(path: Path) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    body = raw_text
    m = FRONTMATTER_RE.match(raw_text)
    if m:
        parsed = yaml.safe_load(m.group(1))
        if parsed is not None:
            if not isinstance(parsed, dict):
                raise PresetError(f"{path.name}: frontmatter must be a YAML mapping")
            meta = dict(parsed)
        body = raw_text[m.end() :]
    body = body.strip()
    if body:
        sys_val = meta.get("system")
        if sys_val is None or sys_val == "":
            meta["system"] = body
        elif isinstance(sys_val, str) and sys_val.strip().lower() in ("append", "prepend"):
            meta["system"] = {sys_val.strip().lower(): body}
        elif isinstance(sys_val, str):
            meta["system"] = f"{sys_val.strip()}\n\n{body}"
    return meta


def _load_presets_from_file(path: Path) -> list[_PresetDef]:
    """Load one or many presets from a `.yaml`/`.yml` or `.md` file."""
    suffix = path.suffix.lower()
    src = str(path)
    sdir = path.parent
    if suffix == ".md":
        raw = _parse_markdown_preset(path)
        name = str(raw.get("name") or path.stem)
        return [_PresetDef(name=name, raw=raw, source=src, source_dir=sdir)]

    data = _read_yaml_cached(path)
    if data is None:
        return []
    if not isinstance(data, dict):
        raise PresetError(f"{path.name}: preset YAML must be a mapping")
    if isinstance(data.get("presets"), dict):
        out: list[_PresetDef] = []
        for k, v in data["presets"].items():
            if isinstance(v, dict):
                out.append(_PresetDef(name=str(k), raw=dict(v), source=src, source_dir=sdir))
        return out
    name = str(data.get("name") or path.stem)
    return [_PresetDef(name=name, raw=dict(data), source=src, source_dir=sdir)]


def _source_key(pdef: _PresetDef) -> str:
    """The file a definition came from, resolved, so two loads of one file match."""
    try:
        return str(Path(pdef.source).expanduser().resolve()) if pdef.source != "config.yaml" else pdef.source
    except OSError:
        return pdef.source


def _same_source(a: _PresetDef, b: _PresetDef) -> bool:
    return a.name == b.name and _source_key(a) == _source_key(b)


def _is_file_ref(ref: str) -> bool:
    return "/" in ref or ref.startswith("~") or ref.endswith((".yaml", ".yml", ".md"))


def _expand_paths(raw_paths: list[str], base_dir: Path | None) -> list[Path]:
    out: list[Path] = []
    for raw in raw_paths:
        p = Path(raw).expanduser()
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        if p not in out:
            out.append(p)
    return out


class PresetRegistry:
    """Resolves preset names and files across inline config, user YAML, and built-ins."""

    def __init__(
        self,
        inline: dict[str, Any] | None = None,
        preset_paths: list[Path] | None = None,
        base_dir: Path | None = None,
        *,
        include_builtins: bool = True,
    ) -> None:
        self.base_dir = base_dir
        self._defs: dict[str, _PresetDef] = {}
        # Every definition of each name, highest priority first. A preset can
        # extend the one it shadows by naming itself as a parent.
        self._all: dict[str, list[_PresetDef]] = {}

        # Load in priority order (first definition wins).
        if isinstance(inline, dict):
            for k, v in inline.items():
                if isinstance(v, dict):
                    self._register(_PresetDef(name=str(k), raw=dict(v), source="config.yaml", source_dir=base_dir))

        sources: list[Path] = []
        for p in preset_paths or []:
            if p not in sources:
                sources.append(p)
        if base_dir is not None:
            sibling = base_dir / "presets.yaml"
            if sibling not in sources:
                sources.append(sibling)
        default_user = default_config_dir() / "presets.yaml"
        if default_user not in sources:
            sources.append(default_user)
        if include_builtins and BUILTIN_PRESETS_FILE not in sources:
            sources.append(BUILTIN_PRESETS_FILE)

        for src in sources:
            self._load_source(src)

    def _register(self, pdef: _PresetDef) -> None:
        if pdef.name not in self._defs:
            self._defs[pdef.name] = pdef
        self._all.setdefault(pdef.name, []).append(pdef)

    def _index(self, pdef: _PresetDef) -> int | None:
        """Where `pdef` is among the definitions of its name, matched by
        name and file (a file reference loads its own copy), or None."""
        defs = self._all.get(pdef.name, [])
        return next((i for i, d in enumerate(defs) if _same_source(d, pdef)), None)

    def _shadowed(self, pdef: _PresetDef) -> _PresetDef | None:
        """The next lower-priority definition with the same name, if any."""
        defs = self._all.get(pdef.name, [])
        idx = self._index(pdef)
        return defs[idx + 1] if idx is not None and idx + 1 < len(defs) else None

    def _load_source(self, src: Path) -> None:
        if src.is_file():
            for pdef in _load_presets_from_file(src):
                self._register(pdef)
        elif src.is_dir():
            files = sorted(
                (p for p in src.iterdir() if p.is_file() and p.suffix.lower() in (".yaml", ".yml", ".md")),
                key=lambda p: (p.stem, (".yaml", ".yml", ".md").index(p.suffix.lower())),
            )
            for p in files:
                for pdef in _load_presets_from_file(p):
                    self._register(pdef)

    def find(self, ref: str) -> _PresetDef | None:
        if _is_file_ref(ref):
            p = Path(ref).expanduser()
            if not p.is_absolute() and self.base_dir is not None:
                p = self.base_dir / p
            if p.is_file():
                defs = _load_presets_from_file(p)
                return defs[0] if defs else None
            return None
        return self._defs.get(ref)

    def collect_chain(self, refs: list[str]) -> list[_PresetDef]:
        """Expand `refs` and their `parents` in diamond-safe topological order."""
        ordered: list[_PresetDef] = []
        visited: set[str] = set()
        visiting: set[str] = set()

        def visit(ref: str, child: _PresetDef | None = None) -> None:
            if child is not None and ref == child.name:
                # `rewrite: {parents: [rewrite]}` extends the rewrite it shadows.
                pdef = self._shadowed(child)
                if pdef is None and self._index(child) is None:
                    # The child came from a file reference, outside the
                    # registry: its parent is the registry's preset.
                    pdef = self.find(ref)
                if pdef is None:
                    raise PresetError(f"preset {ref!r} names itself as a parent, but there is no other {ref!r} to extend")
            else:
                pdef = self.find(ref)
            if pdef is None:
                if _is_file_ref(ref):
                    raise PresetError(f"preset file not found: {ref}")
                if child is not None:
                    raise PresetError(f"preset {child.name!r}: unknown parent {ref!r}")
                return
            key = f"{pdef.name}@{_source_key(pdef)}"
            if key in visited:
                return
            if key in visiting:
                raise PresetError(f"preset inheritance cycle involving {pdef.name!r}")
            visiting.add(key)
            for parent in str_list(pdef.raw.get("parents")):
                visit(parent, pdef)
            visiting.remove(key)
            visited.add(key)
            ordered.append(pdef)

        for ref in refs:
            if ref:
                visit(ref)
        return ordered

    def list_presets(self, *, include_abstract: bool = False) -> list[PresetInfo]:
        order_idx = {name: i for i, name in enumerate(BUILTIN_ORDER)}
        items: list[PresetInfo] = []
        for name, pdef in self._defs.items():
            abstract = bool(pdef.raw.get("abstract", False))
            if not include_abstract and abstract:
                continue
            items.append(
                PresetInfo(
                    name=name,
                    title=str(pdef.raw.get("title") or name.title()),
                    description=str(pdef.raw.get("description") or ""),
                    source=pdef.source,
                    abstract=abstract,
                )
            )
        items.sort(key=lambda info: (order_idx.get(info.name, len(BUILTIN_ORDER)), info.name))
        return items


def builtin_presets() -> dict[str, PresetInfo]:
    """Built-in non-abstract presets in canonical display order."""
    reg = PresetRegistry(preset_paths=[BUILTIN_PRESETS_FILE], base_dir=None, include_builtins=False)
    return {info.name: info for info in reg.list_presets(include_abstract=False)}


def make_registry(
    base_ai: dict[str, Any],
    req_settings: dict[str, Any] | None = None,
    cli_preset_paths: list[str] | None = None,
    base_dir: Path | None = None,
) -> PresetRegistry:
    req_settings = req_settings or {}
    raw_paths = (
        list(cli_preset_paths or [])
        + str_list(req_settings.get("preset_paths"))
        + str_list(req_settings.get("preset_dirs"))
        + str_list(base_ai.get("preset_paths"))
        + str_list(base_ai.get("preset_dirs"))
    )
    extra_paths = _expand_paths(raw_paths, base_dir)
    inline = base_ai.get("presets") if isinstance(base_ai.get("presets"), dict) else None
    return PresetRegistry(inline=inline, preset_paths=extra_paths, base_dir=base_dir)


def resolve_preset_names(req_settings: dict[str, Any], cli_preset: str = "") -> list[str]:
    """Extract ordered preset names from settings (`preset:` or `action:`) or CLI arg."""
    raw = req_settings.get("preset")
    if raw is None or raw == "":
        raw = req_settings.get("action")
    if raw is None or raw == "":
        raw = cli_preset or "rewrite"
    names = str_list(raw)
    return names or ["rewrite"]


def resolve_effective(
    base_ai: dict[str, Any],
    req_settings: dict[str, Any] | None = None,
    cli_preset: str = "",
    *,
    cli_profile: str = "",
    cli_prompt: str = "",
    cli_prompt_file: str = "",
    cli_preset_paths: list[str] | None = None,
    base_dir: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve the full layered configuration for a request.

    Layer order (each overlays the previous with gptel combinators):
    1. Built-in defaults (`DEFAULT_PRESET_STATE`)
    2. `config.yaml` profile + top-level defaults (`base_ai`)
    3. Preset(s) + recursive `parents` (left-to-right)
    4. Request `settings` (from Altype `config.yaml` / per-window `rules:`)
    5. CLI overrides (`--prompt`, `--prompt-file`)
    """
    req_settings = req_settings or {}
    registry = make_registry(base_ai, req_settings, cli_preset_paths=cli_preset_paths, base_dir=base_dir)
    names = resolve_preset_names(req_settings, cli_preset)
    primary_name = names[-1]

    # Your own prompt (`settings.system`, `--prompt`, `--prompt-file`) lets
    # an unknown name stand as the title. A `system:` at the top of
    # config.yaml does not count: every preset adds its prompt in front of it.
    own_prompt = bool(req_settings.get("system") or cli_prompt or cli_prompt_file)
    unknown = [n for n in names if registry.find(n) is None and not _is_file_ref(n)]
    if unknown and len(unknown) < len(names) and not own_prompt:
        # `preset: [fix, typo]`: the known names would hide the typo.
        raise PresetError(f"unknown preset {unknown[0]!r}")
    chain = registry.collect_chain(names)
    known = bool(chain)
    if not known:
        # Without your own prompt, an unknown name is a typo, and running the
        # rewrite prompt under it would hide that.
        if not own_prompt:
            known_names = ", ".join(i.name for i in registry.list_presets())
            raise PresetError(f"unknown preset {primary_name!r} (known: {known_names})")
        chain = registry.collect_chain(["rewrite"])

    # Determine active profile before expanding profile settings.
    preset_profile = ""
    for pdef in chain:
        if pdef.raw.get("profile"):
            preset_profile = str(pdef.raw["profile"])
    profile = str(req_settings.get("profile") or preset_profile or cli_profile or "")

    state = copy.deepcopy(DEFAULT_PRESET_STATE)

    # Layer 2: resolved profile settings + non-AI top-level defaults from config.
    prof_cfg = transports.profile_settings(base_ai, profile)
    state = apply_overlay(state, prof_cfg, source_dir=base_dir)
    ai_overlay = {
        k: v
        for k, v in base_ai.items()
        if k not in _CONFIG_META_KEYS and k not in transports.AI_KEYS
    }
    state = apply_overlay(state, ai_overlay, source_dir=base_dir)

    # Layer 3: presets and their parents.
    for pdef in chain:
        overlay = pdef.raw
        if pdef is not chain[-1] and pdef.raw.get("abstract"):
            overlay = {k: v for k, v in pdef.raw.items() if k not in ("abstract", "title", "description")}
        state = apply_overlay(state, overlay, source_dir=pdef.source_dir)
    if not known:
        state["title"] = primary_name.title()
        state["verb"] = ""
        state["review"] = False
        state["tones"] = False
        state["tag"] = primary_name
    else:
        primary_name = chain[-1].name

    # Layer 4: request settings from Altype config.yaml / rules. A null value
    # means "not set" (keep the inherited one). Altype starts this command in
    # the folder of the plugin's settings file, so relative paths resolve
    # there first, then (for runs from a shell) from the config folder.
    given = {k: v for k, v in req_settings.items() if v is not None}
    req_dirs = [Path.cwd()] + ([base_dir] if base_dir is not None and base_dir != Path.cwd() else [])
    state = apply_overlay(state, given, source_dir=req_dirs)

    # Layer 5: CLI overrides.
    if cli_prompt:
        state["system"] = _resolve_prompt_atom(cli_prompt, base_dir)
    elif cli_prompt_file:
        p = Path(cli_prompt_file).expanduser()
        if not p.is_absolute() and base_dir is not None:
            p = base_dir / p
        state["system"] = _read_prompt_file(p)

    # Re-derive default base_url if a preset/setting switched `api` without setting `base_url`.
    if not state.get("base_url"):
        kind = transports.api_kind(state)
        state["base_url"] = transports.DEFAULT_URLS.get(kind) or state.get("base_url", "")

    # Normalize derived defaults.
    if not state.get("title"):
        state["title"] = primary_name.title()
    if state.get("tag") is None:
        state["tag"] = primary_name
    if state.get("wrap_text") is None:
        state["wrap_text"] = str(state.get("format") or "json").lower() != "text"

    return primary_name, state
