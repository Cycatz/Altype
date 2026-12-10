"""The active window, for front ends that cannot tell (such as IBus).

The fcitx5 module asks libwininfo itself, through fcitx's own Wayland
connections. A front end that sends no window gets one from here, through
pywininfo, so place rules (when:) still match. On KDE Wayland this uses
wininfo's KWin scripting fallback, which is slower than fcitx5's path.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("altype")


def known(window: Any) -> bool:
    """True if `window` says which window it is."""
    return isinstance(window, dict) and bool(window.get("app_id") or window.get("title"))


def active() -> dict[str, Any]:
    """The active window and the program in front, in the request's shape.
    Empty if wininfo is missing or sees no window."""
    try:
        import wininfo
    except ImportError:
        return {}
    try:
        win = wininfo.active()
        if win is None:
            return {}
        facts: dict[str, Any] = {
            "backend": win.backend or "",
            "title": win.title or "",
            "app_id": win.app_id or "",
            "pid": win.pid or 0,
        }
        fg = win.foreground() if win.pid else None
        if fg is not None:
            facts.update(program=fg.name or "", command=fg.command or "", cwd=fg.cwd or "")
        return facts
    except Exception:
        log.debug("wininfo failed", exc_info=True)
        return {}
