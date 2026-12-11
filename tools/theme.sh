#!/usr/bin/env bash
# Install the Altype fcitx5 themes (altype-light, altype-dark).
#
#   ./tools/theme.sh          copy the themes; select them only if you never
#                             picked an fcitx5 theme (no Theme= line yet)
#   ./tools/theme.sh --use    copy the themes and select them (make theme)
#   ./tools/theme.sh --remove remove the theme files (make uninstall)
#
# Selecting writes Theme=, DarkTheme=, and UseDarkTheme=True (follow the
# desktop's dark mode) in fcitx5's classicui.conf, after a backup to
# classicui.conf.altype-backup. Your other fcitx5 settings stay.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
themes_dir="${XDG_DATA_HOME:-$HOME/.local/share}/fcitx5/themes"
classicui="${XDG_CONFIG_HOME:-$HOME/.config}/fcitx5/conf/classicui.conf"
mode="${1:-auto}"

if [ "$mode" = "--remove" ]; then
  for t in "$REPO"/themes/*/; do
    rm -rf "${themes_dir:?}/$(basename "$t")"
  done
  echo "removed the Altype fcitx5 themes"
  exit 0
fi

mkdir -p "$themes_dir"
for t in "$REPO"/themes/*/; do
  name="$(basename "$t")"
  rm -rf "${themes_dir:?}/$name"
  cp -r "$t" "$themes_dir/$name"
done
echo "==> Installed the Altype fcitx5 themes into $themes_dir"

has_theme=0
grep -q '^Theme=' "$classicui" 2>/dev/null && has_theme=1

if [ "$mode" = "--use" ] || { [ "$mode" = "auto" ] && [ "$has_theme" = 0 ]; }; then
  mkdir -p "$(dirname "$classicui")"
  [ -f "$classicui" ] && cp "$classicui" "$classicui.altype-backup"
  python3 - "$classicui" <<'PY'
import sys
path = sys.argv[1]
want = {"Theme": "altype-light", "DarkTheme": "altype-dark", "UseDarkTheme": "True"}
try:
    lines = open(path, encoding="utf-8").read().splitlines()
except FileNotFoundError:
    lines = []
out = []
for line in lines:
    key = line.split("=", 1)[0]
    if "=" in line and not line.startswith(("#", "[")) and key in want:
        out.append(f"{key}={want.pop(key)}")
    else:
        out.append(line)
# New keys go before the first [section], where the top-level options live.
first_section = next((i for i, l in enumerate(out) if l.startswith("[")), len(out))
while first_section > 0 and not out[first_section - 1].strip():
    first_section -= 1  # above the blank lines before the section
out[first_section:first_section] = [f"{k}={v}" for k, v in want.items()]
open(path, "w", encoding="utf-8").write("\n".join(out) + "\n")
PY
  echo "    Selected them: altype-light, and altype-dark when your desktop is in dark mode."
  [ -f "$classicui.altype-backup" ] && echo "    Your old settings: $classicui.altype-backup"
  # fcitx5-remote aborts with a core dump when there is no session bus.
  if pgrep -x fcitx5 >/dev/null 2>&1 && command -v fcitx5-remote >/dev/null 2>&1 &&
     { [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] || [ -S "${XDG_RUNTIME_DIR:-/nonexistent}/bus" ]; }; then
    fcitx5-remote -r || true
  fi
else
  echo "    You already picked an fcitx5 theme, so it stays. To use Altype's: make theme"
fi
