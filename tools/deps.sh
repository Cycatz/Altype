#!/usr/bin/env bash
# Find the build dependencies Altype is missing, and offer to install them.
# make install runs this first. It runs nothing without asking: it shows the
# commands, then asks. With YES=1 it runs them without asking. Without a
# terminal (a coding agent, CI), it prints the commands and stops.
#
# Exit 0: everything is there. Exit 1: something is still missing.
set -euo pipefail

RUST_MIN="1.85"   # libwininfo needs this Rust or newer
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

have() { command -v "$1" >/dev/null 2>&1; }

# Is version $1 at least $2? (both like 1.85.0)
version_ok() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n 1)" = "$2" ]; }

missing=()
for cmd in cmake pkg-config git python3 c++ fcitx5; do
  have "$cmd" || missing+=("$cmd")
done
if have pkg-config; then
  for mod in Fcitx5Core Fcitx5Module json-c wayland-client; do
    pkg-config --exists "$mod" || missing+=("$mod (dev files)")
  done
fi
sys_missing=${#missing[@]}

need_uv=0
have uv || { need_uv=1; missing+=("uv"); }

# Rust builds libwininfo, so it is needed only while libwininfo is missing.
need_rust=0
if ! { have pkg-config && pkg-config --exists wininfo; }; then
  if ! have cargo; then
    need_rust=1; missing+=("Rust $RUST_MIN or newer (cargo)")
  else
    rust_v="$(rustc --version 2>/dev/null | awk '{print $2}')"
    if ! version_ok "${rust_v:-0}" "$RUST_MIN"; then
      need_rust=1; missing+=("Rust $RUST_MIN or newer (you have ${rust_v:-unknown})")
    fi
  fi
fi

[ "${#missing[@]}" -eq 0 ] && exit 0

echo "Missing build dependencies:"
for item in "${missing[@]}"; do echo "  - $item"; done

if [ "${ALTYPE_DEPS_RECHECK:-}" = 1 ]; then
  echo "They are still missing after the install. See the output above."
  exit 1
fi

# Which distro? Use ID, then ID_LIKE (such as Linux Mint -> ubuntu debian).
distro=""
if [ -r /etc/os-release ]; then
  ids="$(. /etc/os-release; echo "${ID:-} ${ID_LIKE:-}")"
  for id in $ids; do
    case "$id" in
      debian|ubuntu) distro=debian; break ;;
      fedora) distro=fedora; break ;;
      arch) distro=arch; break ;;
    esac
  done
fi

sudo=""
[ "$(id -u)" -ne 0 ] && sudo="sudo "

# The commands to run. Packages are listed in full: the package manager skips
# the ones you already have.
cmds=()
# The web installers go into your home folder and need no sudo.
uv_web='curl -LsSf https://astral.sh/uv/install.sh | sh'
rust_web="curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal"
case "$distro" in
  debian)
    # Debian and Ubuntu do not package uv, and Ubuntu's Rust is too old.
    if [ "$sys_missing" -gt 0 ] || { [ $((need_uv + need_rust)) -gt 0 ] && ! have curl; }; then
      cmds+=("${sudo}apt-get update")
      cmds+=("${sudo}apt-get install -y fcitx5 libfcitx5core-dev fcitx5-modules-dev libjson-c-dev libwayland-dev cmake pkg-config git python3 build-essential curl ca-certificates")
    fi
    [ "$need_uv" = 1 ] && cmds+=("$uv_web")
    [ "$need_rust" = 1 ] && cmds+=("$rust_web")
    ;;
  fedora)
    pkgs="fcitx5 fcitx5-devel json-c-devel wayland-devel cmake pkgconf git python3 gcc-c++"
    [ "$need_uv" = 1 ] && pkgs+=" uv"
    if [ "$need_rust" = 1 ] && ! have cargo; then pkgs+=" cargo"; fi
    if [ "$sys_missing" -gt 0 ] || [ "$need_uv" = 1 ] || { [ "$need_rust" = 1 ] && ! have cargo; }; then
      cmds+=("${sudo}dnf install -y $pkgs")
    fi
    # A cargo that is there but too old: get a new one with rustup.
    if [ "$need_rust" = 1 ] && have cargo; then cmds+=("$rust_web"); fi
    ;;
  arch)
    pkgs="fcitx5 json-c wayland cmake pkgconf git python base-devel"
    [ "$need_uv" = 1 ] && pkgs+=" uv"
    if [ "$need_rust" = 1 ] && ! have cargo; then pkgs+=" rust"; fi
    if [ "$sys_missing" -gt 0 ] || [ "$need_uv" = 1 ] || { [ "$need_rust" = 1 ] && ! have cargo; }; then
      cmds+=("${sudo}pacman -S --needed --noconfirm $pkgs")
    fi
    if [ "$need_rust" = 1 ] && have cargo; then cmds+=("$rust_web"); fi
    ;;
  *)
    echo
    echo "I do not know the package names for this distro."
    echo "Install the items above, then run make install again."
    echo "See docs/manual-install.org for the list."
    exit 1
    ;;
esac

echo
echo "To install them, I would run:"
for c in "${cmds[@]}"; do echo "  $c"; done

if [ "${YES:-}" != 1 ]; then
  if [ ! -t 0 ]; then
    echo
    echo "Run these, then make install again. Or run: make install YES=1"
    exit 1
  fi
  printf '\nRun them now? [y/N] '
  read -r answer
  case "$answer" in
    y|Y|yes|Yes) ;;
    *) echo "Nothing installed. Run them yourself, then make install again."; exit 1 ;;
  esac
fi

for c in "${cmds[@]}"; do
  echo "==> $c"
  bash -c "set -o pipefail; $c"
done

# Check again, with the new tools on PATH.
echo
ALTYPE_DEPS_RECHECK=1 exec "$0"
