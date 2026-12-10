"""Masking secrets: in the log, in history, and in text sent out.

Two layers, both replacing a secret with ***:

1. Known secrets, exactly: every API key and header value altype reads is
   remembered (remember()), so any copy of it is masked wherever it shows up.
   Always on.
2. Patterns for secrets altype never read, such as a GitHub token in text you
   selected: the gitleaks rules (data/gitleaks.toml, MIT licensed, updated
   with tools/update_gitleaks.py). On by default; text.mask_secrets: false
   turns this layer off for what is sent and recorded, per place if needed.

    secrets.remember(key)
    clean = secrets.mask(text)                  # both layers
    clean = secrets.mask(text, patterns=False)  # known secrets only
"""

from __future__ import annotations

import math
import threading
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import regex

MASK = "***"
RULES_FILE = Path(__file__).with_name("data") / "gitleaks.toml"
MIN_KNOWN = 8  # shorter values would mask ordinary words

_lock = threading.Lock()
_known: set[str] = set()


def remember(value: Any) -> None:
    """Mask `value` from now on, wherever it appears."""
    text = str(value or "").strip()
    if len(text) >= MIN_KNOWN:
        with _lock:
            _known.add(text)


def forget_all() -> None:
    """For tests."""
    with _lock:
        _known.clear()


@dataclass
class Rule:
    id: str
    pattern: Any
    keywords: list[str]
    group: int | None
    entropy: float
    allow: list[tuple[Any, str]] = field(default_factory=list)  # (pattern, what it checks)
    stopwords: list[str] = field(default_factory=list)


_rules: list[Rule] | None = None
_global_allow: list[Any] = []
_global_stop: list[str] = []


def _compile(pattern: str) -> Any:
    try:
        return regex.compile(pattern)
    except regex.error:
        return None


def rules() -> list[Rule]:
    """The pattern rules, read once."""
    global _rules, _global_allow, _global_stop
    if _rules is not None:
        return _rules
    with _lock:
        if _rules is not None:
            return _rules
        try:
            data = tomllib.loads(RULES_FILE.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        top = data.get("allowlist") or {}
        _global_allow = [p for p in map(_compile, top.get("regexes", [])) if p]
        _global_stop = [w.lower() for w in top.get("stopwords", [])]
        out: list[Rule] = []
        for raw in data.get("rules", []):
            pattern = _compile(raw["regex"]) if raw.get("regex") else None
            if pattern is None:
                continue
            rule = Rule(
                id=raw.get("id", ""),
                pattern=pattern,
                keywords=[k.lower() for k in raw.get("keywords", [])],
                group=raw.get("secretGroup"),
                entropy=float(raw.get("entropy", 0) or 0),
            )
            for allow in raw.get("allowlists", []):
                target = allow.get("regexTarget", "secret")
                rule.allow += [(p, target) for p in map(_compile, allow.get("regexes", [])) if p]
                rule.stopwords += [w.lower() for w in allow.get("stopwords", [])]
            out.append(rule)
        _rules = out
        return out


def shannon(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _secret_span(rule: Rule, m: Any) -> tuple[int, int]:
    if rule.group is not None and rule.group <= (m.re.groups or 0) and m.group(rule.group):
        return m.span(rule.group)
    for g in range(1, (m.re.groups or 0) + 1):
        if m.group(g):
            return m.span(g)
    return m.span(0)


def _allowed(rule: Rule, secret: str, match: str, line: str) -> bool:
    low = secret.lower()
    if any(w in low for w in rule.stopwords + _global_stop):
        return True
    if any(p.search(secret) for p in _global_allow):
        return True
    for p, target in rule.allow:
        value = {"match": match, "line": line}.get(target, secret)
        if p.search(value):
            return True
    return False


def _pattern_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    low = text.lower()
    for rule in rules():
        if rule.keywords and not any(k in low for k in rule.keywords):
            continue
        for m in rule.pattern.finditer(text):
            start, end = _secret_span(rule, m)
            secret = text[start:end]
            if not secret or (rule.entropy and shannon(secret) < rule.entropy):
                continue
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", end)
            line = text[line_start: line_end if line_end >= 0 else len(text)]
            if _allowed(rule, secret, m.group(0), line):
                continue
            spans.append((start, end))
    return spans


def mask(text: Any, patterns: bool = True) -> Any:
    """`text` with secrets replaced by ***. Anything that is not a string
    comes back as it is."""
    if not isinstance(text, str) or not text:
        return text
    with _lock:
        known = sorted(_known, key=len, reverse=True)
    for value in known:
        if value in text:
            text = text.replace(value, MASK)
    if not patterns:
        return text
    spans = sorted(_pattern_spans(text))
    if not spans:
        return text
    out, last = [], 0
    for start, end in spans:
        if start < last:  # overlaps a span already masked
            start = last
            if start >= end:
                continue
        out.append(text[last:start])
        out.append(MASK)
        last = end
    out.append(text[last:])
    return "".join(out)


def mask_all(value: Any, patterns: bool = True) -> Any:
    """mask() on every string inside lists and dicts."""
    if isinstance(value, str):
        return mask(value, patterns)
    if isinstance(value, list):
        return [mask_all(v, patterns) for v in value]
    if isinstance(value, dict):
        return {k: mask_all(v, patterns) for k, v in value.items()}
    return value
