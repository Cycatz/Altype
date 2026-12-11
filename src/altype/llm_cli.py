"""Backward-compatibility shim: `altype-llm` lives in `plugins/altype-llm/`."""

from altype_llm.cli import *  # noqa: F401, F403
from altype_llm.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
