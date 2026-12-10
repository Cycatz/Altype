"""Place rules: a library for plugins that behave differently per place.

A rule is a name, `when:` with filters, and outcome keys the plugin reads:

    rules:
      git-commit:
        when:
          program: ^(n?vim|nano|hx)$
          args: COMMIT_EDITMSG
        tone: formal

    rule = rules.match(settings.get("rules"), s.place)   # (name, rule) or None
    problems = rules.check(settings.get("rules"), outcomes=("tone",))

Every filter must match. Each is a regular expression found anywhere in the
value, in any case: "Gmail" matches "Inbox - Gmail - Firefox", and
^claude$ means exactly "claude". A list matches if any item does.
"""

from __future__ import annotations

import difflib
import re
from typing import Any

from .model import Request

# The facts about where you type.
FILTERS = ("app", "title", "program", "args", "command", "cwd")

Place = dict[str, list[str]]


def place_of(request: Request) -> Place:
    window = request.window or {}
    command = str(window.get("command", ""))
    return {
        # The front end's app name and the window's app id can differ
        # ("firefox" and "org.mozilla.firefox"): "app" matches either.
        "app": [v for v in (request.app, str(window.get("app_id", ""))) if v],
        "title": [str(window.get("title", ""))],
        "program": [str(window.get("program", ""))],
        "args": [command.split(" ", 1)[1] if " " in command else ""],
        "command": [command],
        "cwd": [str(window.get("cwd", ""))],
    }


def filter_matches(want: Any, values: list[str]) -> bool:
    if isinstance(want, list):
        return any(filter_matches(w, values) for w in want)
    try:
        pattern = re.compile(str(want), re.IGNORECASE)
    except re.error:
        return False
    return any(pattern.search(v) for v in values if v)


def when_matches(when: Any, place: Place) -> bool:
    """True if every filter in `when` matches. An empty or broken `when`
    never matches."""
    if not isinstance(when, dict):
        return False
    filters = {k: v for k, v in when.items() if k in FILTERS}
    return bool(filters) and all(filter_matches(v, place.get(k, [])) for k, v in filters.items())


def match(rules: Any, place: Place) -> tuple[str, dict[str, Any]] | None:
    """The first rule whose `when` matches, as (name, rule), or None."""
    if not isinstance(rules, dict):
        return None
    for name, rule in rules.items():
        if isinstance(rule, dict) and when_matches(rule.get("when"), place):
            return str(name), rule
    return None


def did_you_mean(word: Any, choices: Any) -> str:
    close = difflib.get_close_matches(str(word), [str(c) for c in choices], n=1, cutoff=0.6)
    return f" (did you mean {close[0]}?)" if close else ""


def check_when(when: Any) -> list[str]:
    if when is None:
        return ["no when: (it would never match)"]
    if not isinstance(when, dict) or not when:
        return ["when: must hold filters, like title: Gmail"]
    problems = []
    for key, want in when.items():
        if key not in FILTERS:
            problems.append(f"unknown filter {key!r}{did_you_mean(key, FILTERS)}")
            continue
        for item in want if isinstance(want, list) else [want]:
            if item is None or str(item) == "":
                problems.append(f"{key}: is empty")
                continue
            try:
                re.compile(str(item))
            except re.error as e:
                problems.append(f"{key}: {str(item)!r} is not a valid pattern ({e.msg})")
    return problems


def check(rules: Any, outcomes: tuple[str, ...] = ()) -> list[str]:
    """Problems in a rules mapping, in words, each starting with the rule's
    name. `outcomes` are the keys the plugin reads next to `when`."""
    if rules is None:
        return []
    if not isinstance(rules, dict):
        return ["rules: must be named rules, each with when:"]
    problems = []
    for name, rule in rules.items():
        if not isinstance(rule, dict):
            problems.append(f"rule {name}: needs when: under it")
            continue
        for key in rule:
            if key in FILTERS:
                problems.append(f"rule {name}: {key!r} is a filter: put it under when:")
            elif key != "when" and key not in outcomes:
                problems.append(f"rule {name}: unknown key {key!r}{did_you_mean(key, ('when', *outcomes))}")
        problems += [f"rule {name}: {p}" for p in check_when(rule.get("when"))]
    return problems
