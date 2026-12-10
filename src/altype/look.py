"""How a View looks: styled pieces for front ends that can draw them.

A line is a list of segments, [text, style]. A style is "" or words:
"bold", "italic", "underline", "strike" ("bold italic" for both). fcitx
cannot set a font per word, so code-looking key names use Unicode's
monospace letters instead (mono()); a fallback font such as Sarasa Mono
draws them.
"""

from __future__ import annotations

import unicodedata
from typing import Any

Segment = list[str]  # [text, style]
Line = list[Segment]

# Regular ASCII labels keep numbers in the main font's metrics instead of
# wide CJK full-width digits.
BLANK_LABEL = "   "

KEY_NAMES = {
    "Return": "Enter", "KP_Enter": "Enter", "Escape": "Esc", "Right": "→", "Left": "←",
    "Up": "↑", "Down": "↓", "Tab": "Tab", "slash": "/", "period": ".", "comma": ",",
    "space": "Space", "BackSpace": "Backspace",
}
ARROWS = set("←↑→↓")


def seg(text: str, style: str = "") -> Segment:
    return [text, style]


def mono(text: str) -> str:
    """Letters and digits in Unicode's monospace alphabet; others stay."""
    out = []
    for ch in text:
        if "A" <= ch <= "Z":
            out.append(chr(0x1D670 + ord(ch) - ord("A")))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D68A + ord(ch) - ord("a")))
        elif "0" <= ch <= "9":
            out.append(chr(0x1D7F6 + ord(ch) - ord("0")))
        else:
            out.append(ch)
    return "".join(out)


def key_name(key: str) -> str:
    *mods, name = key.split("+")
    return "+".join([*mods, KEY_NAMES.get(name, name)])


def key_segments(key: str) -> list[Segment]:
    """A key as it reads in the keys line: bold in the main font."""
    return [seg(key_name(key), "bold")]


def label(key: str) -> str:
    """How a pick key is drawn before its row: "1" -> "1  "."""
    return f"{key}  "


def plain(lines: list[Line]) -> str:
    return "\n".join("".join(s[0] for s in line) for line in lines)


def as_line(value: Any, style: str = "") -> Line:
    """A plugin's line: a string, or segments already."""
    if isinstance(value, str):
        return [seg(value, style)]
    return [seg(str(s[0]), str(s[1]) if len(s) > 1 else "") for s in value]


def char_width(ch: str) -> int:
    """Visual column width: 2 for wide CJK/emoji characters, 1 for others."""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def line_width(line: Line) -> int:
    return sum(char_width(ch) for text, _ in line for ch in text)


def truncate(text: str, width: int) -> str:
    """Truncates `text` to at most `width` visual columns with an ellipsis."""
    if width <= 0:
        return text
    if sum(char_width(ch) for ch in text) <= width:
        return text
    out: list[str] = []
    col = 0
    for ch in text:
        w = char_width(ch)
        if col + w > width - 1:
            break
        out.append(ch)
        col += w
    return "".join(out).rstrip() + "\u2026"


def wrap_line(line: Line, width: int) -> list[Line]:
    """Wraps a styled Line to at most `width` visual columns, preserving styles.
    Breaks at spaces for Latin text and between wide characters for CJK."""
    if width <= 0 or not line:
        return [line]
    # Fast path: already fits.
    total = sum(char_width(ch) for text, _ in line for ch in text)
    if total <= width:
        return [line]

    # Flatten into (char, style) pairs so wrapping works across style boundaries.
    chars: list[tuple[str, str]] = [(ch, style) for text, style in line for ch in text]
    out: list[Line] = []
    pos = 0
    n = len(chars)
    while pos < n:
        # Skip leading spaces on wrapped continuation lines.
        if out:
            while pos < n and chars[pos][0] == " ":
                pos += 1
            if pos >= n:
                break
        col = 0
        end = pos
        last_break = -1
        while end < n:
            ch = chars[end][0]
            w = char_width(ch)
            if col + w > width and end > pos:
                break
            col += w
            end += 1
            if ch == " " or w == 2:
                last_break = end
        if end < n and last_break > pos:
            end = last_break
        chunk = chars[pos:end]
        # Trim trailing spaces on wrapped lines.
        while chunk and chunk[-1][0] == " ":
            chunk.pop()
        merged: Line = []
        for ch, style in chunk:
            if merged and merged[-1][1] == style:
                merged[-1][0] += ch
            else:
                merged.append([ch, style])
        if merged:
            out.append(merged)
        pos = end
    return out or [line]
