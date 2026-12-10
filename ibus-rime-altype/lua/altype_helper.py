#!/usr/bin/python3
"""The Rime plugin's link to `altype serve`. No dependencies beyond Python.

    altype_helper.py open PLUGIN TEXT    rows for TEXT, as composing text
    altype_helper.py view SESSION        the rows now, without waiting
    altype_helper.py follow SESSION REV  print "update" each time rows change,
                                         until nothing is pending (for altype_glib)
    altype_helper.py pick SESSION ROW    record a pick (history, learning)
    altype_helper.py close SESSION

`open` waits for slow rows up to ALTYPE_RIME_WAIT seconds (default 8), since
Rime can't take rows later. It prints one line per row, tab-separated:

    session  <id>
    revision <n>
    pending  1 or 0
    row      <id> <text> <note>
    info    <text>
    error   <message>
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path


def sock_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.environ.get("ALTYPE_SOCK") or str(Path(runtime) / "altype.sock")


def call(method: str, **params) -> dict:
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(40)
        s.connect(sock_path())
        s.sendall(json.dumps({"v": 1, "method": method, "params": params}).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data)
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error", "altype failed"))
    return reply["result"]


def clean(s: str) -> str:
    return " ".join(str(s).split())


def show(view: dict) -> None:
    if view.get("closed"):
        print("error\tthe list was closed")
        return
    print(f"session\t{view['session']}")
    print(f"revision\t{view['revision']}")
    print(f"pending\t{1 if view.get('pending') else 0}")
    for row in view["rows"]:
        note = (row.get("lines") or [row.get("comment", "")])[0]
        if row.get("pickable"):
            print(f"row\t{row['id']}\t{clean(row['text'])}\t{clean(note)}")
        elif row.get("kind") == "info":
            print(f"info\t{clean(row['text'])}")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if cmd == "open":
            plugin, text = sys.argv[2], sys.argv[3]
            deadline = time.monotonic() + float(os.environ.get("ALTYPE_RIME_WAIT", "8"))
            view = call("open", request={"before": "", "selection": "", "composing": text, "app": "rime"},
                        plugin=plugin)
            while view.get("pending") and time.monotonic() < deadline:
                view = call("wait", session=view["session"], revision=view["revision"],
                            timeout=max(0.1, deadline - time.monotonic()))
            show(view)
        elif cmd == "view":
            show(call("wait", session=sys.argv[2], revision=0, timeout=0.01))
        elif cmd == "follow":
            session, revision = sys.argv[2], int(sys.argv[3])
            while True:
                view = call("wait", session=session, revision=revision, timeout=30)
                if view.get("closed"):
                    break
                if view["revision"] > revision:
                    revision = view["revision"]
                    print(f"update\t{revision}", flush=True)
                if not view.get("pending"):
                    break
        elif cmd == "pick":
            call("pick", session=sys.argv[2], row=sys.argv[3])
        elif cmd == "close":
            call("close", session=sys.argv[2], how="esc")
        else:
            sys.exit(__doc__)
    except Exception as e:  # daemon down, bad plugin: the plugin shows it
        print(f"error\t{clean(e)}")


if __name__ == "__main__":
    main()
