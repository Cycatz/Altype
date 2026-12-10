#!/usr/bin/env python3
"""Update altype's copy of the gitleaks rules, which mask secrets in logs,
history, and text sent out (src/altype/data/gitleaks.toml).

    python3 tools/update_gitleaks.py [--ref v8.28.0]

gitleaks is MIT licensed: https://github.com/gitleaks/gitleaks
"""

from __future__ import annotations

import argparse
import sys
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "src" / "altype" / "data" / "gitleaks.toml"
URL = "https://raw.githubusercontent.com/gitleaks/gitleaks/{ref}/config/gitleaks.toml"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ref", default="master", help="a gitleaks tag or branch (default: master)")
    args = parser.parse_args()
    with urllib.request.urlopen(URL.format(ref=args.ref), timeout=30) as resp:
        body = resp.read().decode()
    rules = tomllib.loads(body).get("rules", [])
    if len(rules) < 50:
        print(f"only {len(rules)} rules: not replacing the copy", file=sys.stderr)
        return 1
    header = (f"# From gitleaks ({args.ref}), MIT licensed: https://github.com/gitleaks/gitleaks\n"
              "# Updated by tools/update_gitleaks.py. Do not edit by hand.\n\n")
    DEST.parent.mkdir(parents=True, exist_ok=True)
    DEST.write_text(header + body)
    print(f"{DEST.relative_to(ROOT)}: {len(rules)} rules")
    return 0


if __name__ == "__main__":
    sys.exit(main())
