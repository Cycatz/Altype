#!/usr/bin/env bash
# Install Altype: daemon, systemd user service, and fcitx5 module.
# Run from the repository root: ./tools/install.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PKG_CONFIG_PATH="${HOME}/.local/lib64/pkgconfig:${HOME}/.local/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"

WININFO_TAG="v0.4.1"
WININFO_REPO="https://github.com/Cycatz/wininfo.git"

# uv and rustup install into these, and a new login is not needed to use them.
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

# Find missing build dependencies, and offer to install them.
"$REPO/tools/deps.sh"

need_wininfo=0
pkg-config --exists wininfo || need_wininfo=1

if [ "$need_wininfo" = 1 ]; then
  echo "==> Building libwininfo $WININFO_TAG into ~/.local"
  src="${XDG_CACHE_HOME:-$HOME/.cache}/altype/wininfo-$WININFO_TAG"
  if [ ! -d "$src" ]; then
    git clone --quiet --depth 1 --branch "$WININFO_TAG" "$WININFO_REPO" "$src"
  fi
  python3 "$src/tools/install_capi.py" --prefix "$HOME/.local"
  pkg-config --exists wininfo || { echo "libwininfo built, but pkg-config cannot find it" >&2; exit 1; }
  # List the files, so make uninstall removes this copy and never one
  # installed some other way.
  libdir="$(pkg-config --variable=libdir wininfo)"
  manifest="${XDG_DATA_HOME:-$HOME/.local/share}/altype/wininfo-files"
  mkdir -p "$(dirname "$manifest")"
  {
    echo "$HOME/.local/include/wininfo.h"
    ls -d "$libdir"/libwininfo.*
    echo "$libdir/pkgconfig/wininfo.pc"
  } > "$manifest"
fi

echo "==> Installing altype daemon"
# Keep plugin packages installed into altype's tool environment (such as
# `uv tool install --editable . --with-editable ~/my-plugin`): a plain
# reinstall would drop them.
keep=()
receipt="$(uv tool dir 2>/dev/null)/altype/uv-receipt.toml"
if [ -f "$receipt" ]; then
  while IFS= read -r arg; do
    [ -n "$arg" ] && keep+=("$arg")
  done < <(python3 - "$receipt" <<'PY'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    reqs = tomllib.load(f).get("tool", {}).get("requirements", [])
for r in reqs:
    name = r.get("name", "")
    if name == "altype":
        continue
    if r.get("editable"):
        print("--with-editable"); print(r["editable"])
    elif r.get("directory") or r.get("path"):
        print("--with"); print(r.get("directory") or r.get("path"))
    elif r.get("git"):
        print("--with"); print(f"{name} @ git+{r['git']}")
    elif r.get("url"):
        print("--with"); print(f"{name} @ {r['url']}")
    elif name:
        print("--with"); print(name + r.get("specifier", ""))
PY
  )
fi
[ "${#keep[@]}" -gt 0 ] && echo "    keeping: ${keep[*]}"
uv tool install --editable "$REPO" "${keep[@]}"

echo "==> Installing systemd user service"
if systemctl --user show-environment >/dev/null 2>&1; then
  mkdir -p "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  cp "$REPO/systemd/altype.service" "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/"
  systemctl --user daemon-reload
  systemctl --user enable --now altype
  systemctl --user restart altype
else
  echo "No systemd user session: start the daemon yourself with 'altype serve &'."
fi

echo "==> Building fcitx5-altype module"
cmake -S "$REPO/fcitx5-altype" -B "$REPO/fcitx5-altype/build"
cmake --build "$REPO/fcitx5-altype/build"

addon_dir="${XDG_DATA_HOME:-$HOME/.local/share}/fcitx5/addon"
mkdir -p "$addon_dir"
cp "$REPO/fcitx5-altype/build/altype.conf" "$addon_dir/"

# The Altype themes: selected only if you never picked an fcitx5 theme.
"$REPO/tools/theme.sh"

if pgrep -x fcitx5 >/dev/null 2>&1; then
  # fcitx5-remote aborts with a core dump when there is no session bus
  # (over SSH, in a container), so reload only when there is one.
  if command -v fcitx5-remote >/dev/null 2>&1 &&
     { [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] || [ -S "${XDG_RUNTIME_DIR:-/nonexistent}/bus" ]; }; then
    echo "==> Reloading fcitx5"
    fcitx5-remote -r || true
  else
    echo "Note: restart fcitx5 from your desktop session to load the module (fcitx5 -r)."
  fi
  # A reload rereads the config, but fcitx5 loads a module only once. When
  # the build replaced the module file, the running fcitx5 still maps the
  # old one, which Linux shows as "(deleted)".
  for pid in $(pgrep -x fcitx5); do
    if grep -q 'altype\.so (deleted)' "/proc/$pid/maps" 2>/dev/null; then
      echo
      echo "Note: fcitx5 still runs the old Altype module. Restart fcitx5 to load the new one"
      echo "      (Restart in the fcitx5 tray menu, or log out and in again)."
      break
    fi
  done
else
  echo
  echo "Note: fcitx5 is not running yet."
  echo "Enable fcitx5 in your desktop settings (see docs/input-method-setup.org)."
fi

# On a reinstall or `make update`, the LLM config is already there: skip
# the step that asks you to create it.
cfg_dir="${XDG_CONFIG_HOME:-$HOME/.config}/altype"
echo
echo "Done. Next steps:"
n=1
if [ ! -f "$cfg_dir/plugins/altype-llm/config.yaml" ] && [ ! -f "$cfg_dir/llm.yaml" ] && [ -z "${ALTYPE_LLM_CONFIG:-}" ]; then
  echo "  $n. Create ~/.config/altype/plugins/altype-llm/config.yaml with your API provider and model (see example/llm.yaml)."
  n=$((n + 1))
fi
echo "  $n. Run: altype check"; n=$((n + 1))
echo "  $n. Test in the terminal: altype try \"i cant sleep tonight\" -p rewrite"; n=$((n + 1))
echo "  $n. Press Alt+/ in any app to open the plugin menu."
