"""History: your lists with their content, kept on your machine.

Off unless config.yaml has a history: section:

    history:
      keep: 14d               # older days are deleted
      rules:                  # per place, like text: rules
        work-chat:
          when: {app: Slack}
          record: false

One JSON line per closed list, in <dir>/<date>.jsonl (default
~/.local/state/altype/history), readable only by you. A list where never_send
matches is never recorded. Secrets are masked, like everything that leaves
altype's memory.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from . import secrets

log = logging.getLogger("altype")
_lock = threading.Lock()
_pruned: dict[Path, datetime.date] = {}


def write(folder: Path, entry: dict[str, Any], keep_days: int | None, patterns: bool = True) -> Path | None:
    """Append one entry (masked) to today's file; delete files older than
    `keep_days` once a day (unless `keep_days` is None). Returns the file, or
    None if it failed."""
    now = datetime.datetime.now().astimezone()
    entry = {"time": now.isoformat(timespec="seconds"), **secrets.mask_all(entry, patterns)}
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    try:
        with _lock:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(folder, 0o700)
            path = folder / f"{now.date().isoformat()}.jsonl"
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
            if keep_days is not None and _pruned.get(folder) != now.date():
                _pruned[folder] = now.date()
                prune(folder, keep_days, now.date())
        return path
    except OSError as e:
        log.warning("history: cannot write to %s: %s", folder, e.strerror)
        return None


def prune(folder: Path, keep_days: int | None, today: datetime.date) -> None:
    if keep_days is None or keep_days <= 0:
        return
    oldest = today - datetime.timedelta(days=keep_days - 1)
    for path in folder.glob("*.jsonl"):
        try:
            day = datetime.date.fromisoformat(path.stem)
        except ValueError:
            continue  # not ours
        if day < oldest:
            path.unlink(missing_ok=True)
