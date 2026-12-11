#!/usr/bin/env python3
"""Install Altype's experimental ibus-rime Lua plugin and patch Rime config.

Handles two cases without importing librime (Rime configs are plain YAML + Lua):
1. ibus-rime is not installed: prints the distro package command and exits.
2. ibus-rime is installed: copies Lua/helper files, compiles altype_glib.so if
   headers are available, inspects rime.lua and <schema>.custom.yaml, shows the
   exact patch, and asks before writing.

Usage:
  uv run python tools/install_ibus_rime.py [--dry-run] [--yes] [--rime-only] [--schema NAME]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parent.parent
SRC_DIR = REPO / "ibus-rime-altype"
DEFAULT_RIME_DIR = Path.home() / ".config" / "ibus" / "rime"

RIME_LUA_SNIPPET = (
    "\n-- Altype inline helper\n"
    'altype_processor = require("altype_processor")\n'
    'altype_filter = require("altype_filter")\n'
)

PROCESSOR_ENTRY = "lua_processor@altype_processor"
FILTER_ENTRY = "lua_filter@altype_filter"


def has_ibus_rime() -> bool:
    candidates = [
        Path("/usr/libexec/ibus-engine-rime"),
        Path("/usr/lib/ibus-rime/ibus-engine-rime"),
        Path("/usr/lib/ibus/ibus-engine-rime"),
    ]
    return any(p.is_file() for p in candidates) or shutil.which("ibus-engine-rime") is not None


def distro_install_hint() -> str:
    if shutil.which("dnf"):
        return "sudo dnf install ibus-rime gcc pkgconf-pkg-config glib2-devel lua-devel"
    if shutil.which("apt"):
        return "sudo apt install ibus-rime gcc pkg-config libglib2.0-dev liblua5.4-dev"
    if shutil.which("pacman"):
        return "sudo pacman -S ibus-rime gcc pkgconf glib2 lua"
    if shutil.which("zypper"):
        return "sudo zypper install ibus-rime gcc pkg-config glib2-devel lua-devel"
    return "Install ibus-rime (and optionally gcc, pkg-config, glib2, lua dev headers) with your package manager."


def detect_schema(rime_dir: Path) -> str:
    """Find the active Rime schema from user.yaml or default.custom.yaml (plain YAML)."""
    user_yaml = rime_dir / "user.yaml"
    if user_yaml.is_file():
        try:
            data = yaml.safe_load(user_yaml.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                var = data.get("var")
                if isinstance(var, dict) and var.get("previously_selected_schema"):
                    return str(var["previously_selected_schema"])
        except Exception:
            pass

    default_custom = rime_dir / "default.custom.yaml"
    if default_custom.is_file():
        try:
            data = yaml.safe_load(default_custom.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                patch = data.get("patch")
                if isinstance(patch, dict):
                    schemas = patch.get("schema_list")
                    if isinstance(schemas, list) and schemas:
                        first = schemas[0]
                        if isinstance(first, dict) and first.get("schema"):
                            return str(first["schema"])
        except Exception:
            pass

    return "default"


def plan_rime_lua(rime_lua_path: Path) -> str | None:
    """Return new rime.lua content if Altype lines need to be appended, else None."""
    old = rime_lua_path.read_text(encoding="utf-8") if rime_lua_path.is_file() else ""
    if "altype_processor" in old and "altype_filter" in old:
        return None
    sep = "" if (not old or old.endswith("\n")) else "\n"
    return old + sep + RIME_LUA_SNIPPET.lstrip("\n")


def _contains_entry(obj: Any, needle: str) -> bool:
    if isinstance(obj, str):
        return needle in obj
    if isinstance(obj, list):
        return any(_contains_entry(x, needle) for x in obj)
    if isinstance(obj, dict):
        return any(_contains_entry(v, needle) for v in obj.values())
    return False


def plan_schema_custom(custom_path: Path) -> str | None:
    """Return updated <schema>.custom.yaml text with Altype processor/filter patched in, else None."""
    if custom_path.is_file():
        raw = custom_path.read_text(encoding="utf-8")
        try:
            data = yaml.safe_load(raw)
        except Exception as e:
            raise SystemExit(f"Cannot parse {custom_path}: {e}")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise SystemExit(f"{custom_path}: expected a YAML mapping at top level")
    else:
        data = {}

    if _contains_entry(data, PROCESSOR_ENTRY) and _contains_entry(data, FILTER_ENTRY):
        return None

    patch = data.get("patch")
    if not isinstance(patch, dict):
        patch = {}
        data["patch"] = patch

    if not _contains_entry(patch, PROCESSOR_ENTRY):
        patch["engine/processors/@before 0"] = PROCESSOR_ENTRY
    if not _contains_entry(patch, FILTER_ENTRY):
        patch["engine/filters/@before 0"] = FILTER_ENTRY

    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def build_glib_module(out_so: Path) -> bool:
    """Compile altype_glib.c into out_so if gcc + pkg-config (gio-2.0, lua) exist."""
    c_src = SRC_DIR / "native" / "altype_glib.c"
    if not c_src.is_file() or not shutil.which("gcc") or not shutil.which("pkg-config"):
        return False
    lua_pkg = None
    for candidate in ("lua", "lua5.4", "lua-5.4", "lua5.3", "lua-5.3"):
        if subprocess.run(["pkg-config", "--exists", "gio-2.0", candidate], capture_output=True).returncode == 0:
            lua_pkg = candidate
            break
    if lua_pkg is None:
        return False
    flags = subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", "gio-2.0", lua_pkg], text=True
    ).split()
    out_so.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(["gcc", "-shared", "-fPIC", "-O2", str(c_src), "-o", str(out_so), *flags])
    return res.returncode == 0


def install_daemon() -> None:
    print("==> Installing altype daemon")
    subprocess.run(["uv", "tool", "install", "--force", "--editable", str(REPO)], check=True)
    svc_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    svc_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO / "systemd" / "altype.service", svc_dir / "altype.service")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", "altype"], check=False)
    subprocess.run(["systemctl", "--user", "restart", "altype"], check=False)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Install Altype ibus-rime Lua plugin and patch Rime config.")
    p.add_argument("--rime-dir", type=Path, default=DEFAULT_RIME_DIR, help="Rime config dir (default: ~/.config/ibus/rime)")
    p.add_argument("--schema", default="", help="Rime schema name to patch (default: auto-detect)")
    p.add_argument("--rime-only", action="store_true", help="skip daemon/systemd install and only install Rime files")
    p.add_argument("--dry-run", action="store_true", help="show planned edits without writing files")
    p.add_argument("--yes", "-y", action="store_true", help="apply config patches without prompting")
    args = p.parse_args(argv)

    if not args.rime_only and not has_ibus_rime():
        print("ibus-rime is not installed on this system.", file=sys.stderr)
        print("Install it first, then re-run this script:", file=sys.stderr)
        print(f"  {distro_install_hint()}", file=sys.stderr)
        return 1

    rime_dir: Path = args.rime_dir.expanduser()
    schema = args.schema or detect_schema(rime_dir)
    rime_lua_path = rime_dir / "rime.lua"
    custom_path = rime_dir / f"{schema}.custom.yaml"

    new_rime_lua = plan_rime_lua(rime_lua_path)
    new_custom = plan_schema_custom(custom_path)

    print(f"Rime folder:   {rime_dir}")
    print(f"Target schema: {schema} ({custom_path.name})")
    if new_rime_lua is not None:
        print(f"\nWill update {rime_lua_path} (append altype_processor and altype_filter):")
        print(RIME_LUA_SNIPPET.strip())
    else:
        print(f"\n{rime_lua_path}: already loads altype_processor and altype_filter.")

    if new_custom is not None:
        print(f"\nWill write {custom_path}:")
        print(new_custom.rstrip())
    else:
        print(f"\n{custom_path}: already patches altype_processor and altype_filter.")

    if args.dry_run:
        return 0

    if (new_rime_lua is not None or new_custom is not None) and not args.yes:
        reply = input("\nApply these Rime config changes and copy plugin files? [y/N] ").strip().lower()
        if reply not in ("y", "yes"):
            print("Aborted. No files were changed.")
            return 0

    if not args.rime_only:
        install_daemon()

    lua_dst = rime_dir / "lua"
    lua_dst.mkdir(parents=True, exist_ok=True)
    for src in sorted((SRC_DIR / "lua").iterdir()):
        if src.is_file():
            shutil.copy2(src, lua_dst / src.name)
    print(f"==> Copied Lua plugin files to {lua_dst}")

    if build_glib_module(lua_dst / "altype_glib.so"):
        print(f"==> Built {lua_dst / 'altype_glib.so'}")
    else:
        print("Note: skipped altype_glib.so (install gcc, glib2-devel, and lua-devel for live streaming and vertical flip).")

    if new_rime_lua is not None:
        rime_lua_path.write_text(new_rime_lua, encoding="utf-8")
        print(f"==> Updated {rime_lua_path}")
    if new_custom is not None:
        custom_path.write_text(new_custom, encoding="utf-8")
        print(f"==> Updated {custom_path}")

    if shutil.which("rime_deployer"):
        print("==> Deploying Rime config")
        subprocess.run(["rime_deployer", "--build", str(rime_dir)], check=False)

    print("\nDone. Next steps:")
    print("  1. Restart IBus: ibus restart")
    print("  2. Create ~/.config/altype/plugins/altype-llm/config.yaml (see example/llm.yaml) and run: altype check")
    print("  3. Press Alt+/ while using ibus-rime to open the plugin menu.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
