#!/usr/bin/env python3
"""Run every check CI runs. Add the project's build and test commands to COMMANDS."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The project's own checks, run in order from the repo root. For example:
# COMMANDS = [["uv", "run", "pytest"], ["cargo", "test"]]
COMMANDS: list[list[str]] = [
    ["uv", "run", "--frozen", "python", "tools/gen_docs.py", "--check"],
    ["uv", "run", "--frozen", "pytest", "-q"],
]

DOC_SUFFIXES = {".org", ".md", ".txt"}
BANNED = {"\u2014": "em dash", "\u00b7": "middle dot"}


def tracked_files() -> list[Path]:
    result = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True)
    if result.returncode != 0:
        return [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]
    return [ROOT / name for name in result.stdout.split("\0") if name]


def check_docs() -> int:
    """Docs use commas, colons, or parentheses, not em dashes or middle dots."""
    problems = 0
    for path in tracked_files():
        if path.suffix not in DOC_SUFFIXES or not path.is_file():
            continue
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            for char, name in BANNED.items():
                if char in line:
                    print(f"{path.relative_to(ROOT)}:{number}: {name}")
                    problems += 1
    return 1 if problems else 0


def run(command: list[str]) -> int:
    print("$", " ".join(command), flush=True)
    return subprocess.run(command, cwd=ROOT).returncode


def main() -> int:
    status = check_docs()
    # With no project commands yet, run plain unittest tests if there are any.
    if not COMMANDS and any(ROOT.glob("tests/**/test_*.py")):
        status = run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."]) or status
    for command in COMMANDS:
        status = run(command) or status
    print("all checks passed" if status == 0 else "checks FAILED")
    return status


if __name__ == "__main__":
    sys.exit(main())
