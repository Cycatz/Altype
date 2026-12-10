"""The normal log: what altype did, never what you wrote.

Lines go to stderr (the journal, for the systemd service). Every line passes
through secrets.mask(), so a key that slips into a message or a traceback is
masked anyway. The HTTP and AI client libraries log only warnings: their
request lines would show the AI server's address.

    altype serve        warnings and errors
    altype serve -v     one line per request: plugin, lengths, flags
    altype serve -vv    debug detail
"""

from __future__ import annotations

import logging
import sys
from typing import TextIO

from . import secrets

QUIET = ("httpx", "httpcore", "openai", "urllib3")
FORMAT = "%(asctime)s %(levelname)s %(message)s"


class MaskingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return secrets.mask(super().format(record))


def setup(verbose: int = 0, stream: TextIO | None = None) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(MaskingFormatter(FORMAT))
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if verbose >= 2 else logging.INFO if verbose == 1 else logging.WARNING)
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
    return handler
