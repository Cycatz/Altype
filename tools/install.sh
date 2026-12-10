#!/usr/bin/env bash
# Install Altype: daemon, systemd user service, and fcitx5 module.
# Run from the repository root: ./tools/install.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PKG_CONFIG_PATH="${HOME}/.local/lib64/pkgconfig:${HOME}/.local/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"

WININFO_TAG="v0.4.1"
WININFO_REPO="https://github.com/Cycatz/wininfo.git"

missing=()
for cmd in uv cmake pkg-config fcitx5 git python3; do
  command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd")
done
need_wininfo=0
if command -v pkg-config >/dev/null 2>&1 && ! pkg-config --exists wininfo; then
  need_wininfo=1
  # make install builds libwininfo itself, which needs Rust.
  command -v cargo >/dev/null 2>&1 || missing+=("cargo (Rust, to build libwininfo: https://rustup.rs)")
fi
if [ "${#missing[@]}" -gt 0 ]; then
  echo "Missing prerequisites (see README.org -> Quick start):" >&2
  for item in "${missing[@]}"; do
    echo "  - $item" >&2
  done
  exit 1
fi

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
uv tool install --editable "$REPO"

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

if pgrep -x fcitx5 >/dev/null 2>&1; then
  echo "==> Reloading fcitx5"
  if command -v fcitx5-remote >/dev/null 2>&1; then
    fcitx5-remote -r || true
  fi
else
  echo
  echo "Note: fcitx5 is not running yet."
  echo "Enable fcitx5 in your desktop settings (see README.org -> Input method setup)."
fi

cat <<'EOF'

Done. Next steps:
  1. Create ~/.config/altype/llm.yaml with your API provider and model (see example/llm.yaml).
  2. Run: altype check
  3. Test in the terminal: altype try "i cant sleep tonight" -p rewrite
  4. Press Alt+/ (rewrite) or Alt+, (menu) in any app.
EOF
