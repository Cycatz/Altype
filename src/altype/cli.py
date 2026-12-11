"""altype serve | check | try."""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .config import config_path


def show(view: dict) -> None:
    if view.get("header"):
        print(view["header"])
    if view.get("input"):
        print(view["input"].get("prompt", ""))
    page = 0
    for row in view.get("rows", []):
        if row.get("page", 0) != page:
            page = row["page"]
            print(f"-- page {page + 1} --")
        label = f"{row['label']}." if row["label"] else "  "
        comment = f"   {row['comment']}" if row["comment"] else ""
        print(f"{label:3} {row['text']}{comment}")
        for line in row["lines"]:
            print(f"      {line}")
    if view.get("keys"):
        print(view["keys"])


def find_row(view: dict, want: str) -> str | None:
    """The id of the row `want` names: the number it shows (on the first
    page, as in a front end that just opened the list), 0 or keep for
    Keep yours, or its id. Says which rows there are if none matches."""
    rows = view.get("rows", [])
    if want in ("0", "keep"):
        if any(r["id"] == "keep" for r in rows):
            return "keep"
    for r in rows:
        if want and (r["label"] == want or r["id"] == want):
            return r["id"]
    shown = ", ".join(f"{r['label'] or '-'} ({r['id']})" for r in rows) or "none"
    print(f"altype: no row {want!r} in this list. Rows (number and id): {shown}", file=sys.stderr)
    return None


def after_edit(request: dict, edit: dict) -> str:
    """The text before the cursor after a front end applies `edit`."""
    before = request.get("before", "")
    if edit["mode"] == "selection":
        return before + edit["text"]
    # before: delete before the cursor; composing: clear it, then delete.
    return before[: len(before) - edit["delete"]] + edit["text"]


def show_sent(sent: list[dict]) -> None:
    """What would leave the machine, one block per request."""
    if not sent:
        print("nothing would be sent")
        return
    for n, entry in enumerate(sent, 1):
        if entry.get("to") == "ai":
            print(f"== {n}. to the AI: {entry.get('purpose')} (model {entry.get('model') or '?'}"
                  f"{', profile ' + entry['profile'] if entry.get('profile') else ''})")
            for message in entry.get("messages", []):
                print(f"-- {message['role']}")
                print(message["content"])
        elif entry.get("to") == "command":
            print(f"== {n}. to the command of plugin {entry.get('plugin')}: {entry.get('command')}"
                  f" (protocol {entry.get('protocol')})")
            print("-- not run; altype cannot see where the command sends this")
            print(entry.get("text", ""))
        else:
            print(f"== {n}. to {entry.get('to')}: {entry.get('url', '')}")
            print(entry.get("text", ""))
        print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="altype", description="Inline help for text you type or select, in any app.")
    parser.add_argument("--version", action="version", version=f"altype {__version__}")
    parser.add_argument("--config", type=Path, help=f"default: {config_path()}")
    sub = parser.add_subparsers(dest="command", required=True)
    p_serve = sub.add_parser("serve", help="run the daemon front ends talk to")
    p_serve.add_argument("--socket", type=Path)
    p_serve.add_argument("-v", "--verbose", action="count", default=0,
                         help="-v: a line per request (no text); -vv: debug detail")
    sub.add_parser("check", help="check config.yaml and the plugin files it imports")
    p_reload = sub.add_parser("reload", help="reload config and key bindings in the running daemon and fcitx5")
    p_reload.add_argument("--socket", type=Path)
    p_try = sub.add_parser("try", help="open a list for some text and print it")
    p_try.add_argument("text", help="the text before the cursor (use \\n in a shell $'...' string for lines)")
    p_try.add_argument("--selection", default="", help="also selected text, as if you selected it")
    p_try.add_argument("--composing", default="", help="also text still being composed, as in Rime")
    p_try.add_argument("-p", "--plugin", dest="plugin", default="", help="which plugin to run (default: the first under triggers:)")
    p_try.add_argument("--app", default="")
    p_try.add_argument("--title", default="")
    p_try.add_argument("--command", dest="window_command", default="", help="the window's command line, as for rules")
    p_try.add_argument("--more", metavar="ROW", help="also press → on this row (its number, 0 or keep for Keep yours, or a row id)")
    p_try.add_argument("--pick", metavar="ROW", help="pick this row (as for --more) and print the edit and the text after it")
    p_try.add_argument("--dry-run", action="store_true",
                       help="send nothing: print what would leave the machine, secrets masked")
    args = parser.parse_args(argv)

    from .core import Altype, wait_until_done

    if args.command == "serve":
        from . import logs

        logs.setup(args.verbose)
        from .config import write_starter
        from .daemon import serve

        path = args.config or config_path()
        if write_starter(path):
            logging.getLogger("altype").warning("wrote a starter config: %s", path)

        serve(args.socket, Altype(args.config))
        return 0

    if args.command == "reload":
        from .daemon import call

        try:
            problems = call("check", path=args.socket).get("problems", [])
        except OSError as e:
            print(f"altype: daemon is not running ({e})", file=sys.stderr)
            return 1
        except RuntimeError as e:
            print(f"altype: {e}", file=sys.stderr)
            return 1
        for problem in problems:
            print(problem)
        if fcitx := shutil.which("fcitx5-remote"):
            res = subprocess.run([fcitx, "-r"], capture_output=True, text=True)
            if res.returncode != 0:
                msg = (res.stderr or res.stdout).strip()
                print(f"altype: fcitx5-remote -r failed{': ' + msg if msg else ''}", file=sys.stderr)
                return 1
        if not problems:
            print("reloaded")
        return 1 if problems else 0

    altype = Altype(args.config, dry_run=getattr(args, "dry_run", False))
    try:
        if args.command == "check":
            problems = altype.check()
            for problem in problems:
                print(problem)
            if not problems:
                print(f"{altype.config.path}: OK")
            return 1 if problems else 0

        program = args.window_command.split(" ", 1)[0].rsplit("/", 1)[-1] if args.window_command else ""
        window = {"title": args.title, "command": args.window_command, "program": program}
        from .core import UnknownPlugin

        try:
            request = {"before": args.text, "selection": args.selection, "composing": args.composing,
                       "app": args.app, "window": window}
            view = altype.open(request, args.plugin)
        except UnknownPlugin as e:
            print(f"altype: {e}", file=sys.stderr)
            return 2
        view = wait_until_done(altype, view)
        if args.dry_run:
            show_sent(altype.sent(view["session"]))
            return 0
        if args.more:
            row = find_row(view, args.more)
            if row is None:
                return 2
            view = wait_until_done(altype, altype.more(view["session"], row))
        show(view)
        if args.pick:
            row = find_row(view, args.pick)
            if row is None:
                return 2
            res = altype.pick(view["session"], row)
            if "edit" not in res:
                print(f"altype: row {args.pick} cannot be picked", file=sys.stderr)
                return 2
            edit = res["edit"]
            print(f"\npick {args.pick}: {edit['mode']}, delete {edit['delete']}, type {edit['text']!r}")
            print(f"text after: {after_edit(request, edit)!r}")
        return 0
    finally:
        altype.shutdown()


if __name__ == "__main__":
    sys.exit(main())
