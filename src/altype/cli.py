"""altype serve | check | try."""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from .config import config_path


def show(view: dict) -> None:
    if view.get("header"):
        print(view["header"])
    if view.get("input"):
        print(view["input"].get("prompt", ""))
    for row in view.get("rows", []):
        label = f"{row['label']}." if row["label"] else "  "
        comment = f"   {row['comment']}" if row["comment"] else ""
        print(f"{label:3} {row['text']}{comment}")
        for line in row["lines"]:
            print(f"      {line}")
    if view.get("keys"):
        print(view["keys"])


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
        else:
            print(f"== {n}. to {entry.get('to')}: {entry.get('url', '')}")
            print(entry.get("text", ""))
        print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="altype", description="Inline help for text you type or select, in any app.")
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
    p_try.add_argument("text")
    p_try.add_argument("-p", "--plugin", dest="plugin", default="", help="which plugin to run (default: the first under triggers:)")
    p_try.add_argument("--app", default="")
    p_try.add_argument("--title", default="")
    p_try.add_argument("--command", dest="window_command", default="", help="the window's command line, as for rules")
    p_try.add_argument("--more", metavar="ROW", help="also press → on this row (an id, or keep)")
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
            view = altype.open({"before": args.text, "app": args.app, "window": window}, args.plugin)
        except UnknownPlugin as e:
            print(f"altype: {e}", file=sys.stderr)
            return 2
        view = wait_until_done(altype, view)
        if args.dry_run:
            show_sent(altype.sent(view["session"]))
            return 0
        if args.more:
            view = wait_until_done(altype, altype.more(view["session"], args.more))
        show(view)
        return 0
    finally:
        altype.shutdown()


if __name__ == "__main__":
    sys.exit(main())
