# Agent Setup Guide for Altype

This guide is for an AI coding agent helping a human install and configure
Altype on Linux. Follow the steps in order. Stop and ask the human whenever a
section is marked **Ask the human**. Never guess credentials, privacy rules,
or system-wide changes.

## 1. Inspect the environment

If you do not have the repository yet, clone it and work from its root:

```sh
git clone https://github.com/Cycatz/altype.git && cd altype
```

Then run these read-only checks:

```sh
echo "session=$XDG_SESSION_TYPE desktop=$XDG_CURRENT_DESKTOP"
pgrep -a fcitx5; pgrep -a ibus-daemon
./tools/deps.sh </dev/null
```

`tools/deps.sh` is the first step of `make install`. Without a terminal it
changes nothing: it lists the missing build dependencies and the exact
commands that would install them (for Debian, Ubuntu, Fedora, or Arch), then
exits with 1. It exits with 0 when nothing is missing. For any other distro,
see `docs/manual-install.org`.

If the desktop is **GNOME Wayland** or already uses **IBus**, stop and inform
the human:

- **Option A (recommended if they want full support today):** switch to fcitx5
  (on GNOME Wayland this needs extra setup such as the Kimpanel extension).
- **Option B (experimental, keeps IBus):** use Altype's `ibus-rime` Lua plugin:
  1. **If `ibus-rime` is not installed:** ask the human before installing
     `ibus-rime` (plus `gcc`, `glib2`, and `lua` dev headers for live streaming
     and vertical candidate layout). Never run `sudo` without asking.
  2. **If `ibus-rime` is already installed:** run
     `uv run python tools/install_ibus_rime.py --dry-run` first, show the human
     the exact lines that will be appended to `~/.config/ibus/rime/rime.lua`
     and `~/.config/ibus/rime/<schema>.custom.yaml`, and ask before running
     `make install-ibus`.

Confirm which option they want before continuing.

## 2. Ask the human: installation and privacy decisions

Before installing packages or writing `~/.config/altype/config.yaml`, ask the
human these questions (group them into one short message):

1. **System packages:** if `tools/deps.sh` listed commands, show them to the
   human. Commands that start with `sudo` need their password, so ask them to
   run those in their own terminal (or to run `make install` there, which asks
   before running them). The `uv` and `rustup` installers need no `sudo`; run
   them only after the human agrees. Never run `sudo` without asking.
2. **LLM provider and credentials (`~/.config/altype/plugins/altype-llm/config.yaml`):** which
   provider (`openai`, `anthropic`, `gemini`, or a custom `base_url`) and model
   they want, and where the API key should live (`api_key_file`,
   `api_key_command`, or env vars `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
   `GEMINI_API_KEY`, `ALTYPE_LLM_API_KEY`). Never write a raw API key into YAML,
   and never ask them to paste a raw key into chat if they can point to an
   existing key file or command.
3. **Shortcuts (`triggers:`):** the default is `Alt+/` for `menu` (which opens
   every plugin). Ask if `Alt+/` conflicts with apps they use (for example,
   `Alt+/` in Emacs) or if they want direct keys for favorite plugins (such as
   `rewrite: [Alt+period]`).
4. **Plugins:** defaults are `rewrite`, `translate`, `ask` (via `altype-llm`),
   and `menu`. Ask if they want to add `fix`, `shorten`, `polite`, `dictionary`
   (requires local StarDict `.ifo`/`.idx`/`.dict` files), custom `altype-llm`
   presets (`~/.config/altype/plugins/altype-llm/presets.yaml`), or custom
   `command:` / `pipe:` plugins (such as `claude -p` or `emacsclient`).
5. **Privacy and risky options (off by default):** explicitly confirm each
   before enabling:
   - `rules.<name>.never_send: true`: which apps or window titles must never
     send text out (default starter config blocks
     `keepassxc|bitwarden|1password`).
   - `rules.<name>.clipboard: true`: reads text copied since the last
     keystroke. Risk: the clipboard can hold passwords. Enable only per app
     (such as terminals or CLI coding agents that copy selections instead of
     setting the primary selection).
   - `privacy.mask_secrets`: on by default (masks secret-looking strings via
     gitleaks rules). Keep on unless the human explicitly asks to disable it.
   - `history:`: records text, window titles, rows, and picks to
     `~/.local/state/altype/history/`. Keep off unless the human asks for it.

## 3. Install Altype

Once `./tools/deps.sh </dev/null` exits with 0, run from the repository root:

```sh
make install
```

It builds `libwininfo` into `~/.local` if needed, installs the `altype`
command with `uv tool`, installs and starts the `altype` systemd user service,
builds the fcitx5 module, installs the Altype fcitx5 themes, and reloads
fcitx5. On its first start, the service writes a starter
`~/.config/altype/config.yaml` if none exists. Check it:

```sh
systemctl --user is-active altype
```

## 4. Configure fcitx5 (if not already active)

Only change fcitx5 session settings if `fcitx5` is not already working, and
confirm with the human first:

- **KDE Plasma (Wayland):** tell the human to open System Settings, Keyboard,
  Virtual Keyboard, select **Fcitx 5**, and log out and back in. Do **not**
  set `GTK_IM_MODULE` or `QT_IM_MODULE` globally.
- **Sway / Hyprland / other Wayland:** ensure `fcitx5 -d` starts with the
  session; set `XMODIFIERS=@im=fcitx` for XWayland apps if needed.
- **X11:** set `GTK_IM_MODULE=fcitx`, `QT_IM_MODULE=fcitx`, and
  `XMODIFIERS=@im=fcitx` in the session environment, and start `fcitx5 -d`.

`make install` reloads fcitx5. If it printed a note to restart it instead, run:

```sh
fcitx5 -r
```

If fcitx5 does not pick up keys in apps, run `fcitx5-diagnose` and fix the
reported items before debugging Altype.

**Theme.** `make install` copies the Altype fcitx5 themes (`altype-light`,
`altype-dark`). It selects them only when `~/.config/fcitx5/conf/classicui.conf`
has no `Theme=` line, which is the case on a fresh fcitx5 setup. If the human
already uses another theme, it stays. Ask the human whether they want Altype's
look; if yes, run:

```sh
make theme
```

It sets `Theme=altype-light`, `DarkTheme=altype-dark`, and
`UseDarkTheme=True` (follow the desktop's dark mode), backs up the old file to
`classicui.conf.altype-backup`, and reloads fcitx5. Do not edit other
`classicui.conf` keys.

## 5. Write the config and verify

Use `example/config.yaml`, `example/llm.yaml`, and `example/dictionary.yaml` as
templates, filling in only what the human chose in step 2.

Run these checks:

```sh
altype check
echo "i has a apple" | altype-llm --text fix
altype try "i cant sleep tonight, maybe i drink too much coffee" -p rewrite
```

Verify that:

1. `altype check` exits `0` with no problems.
2. `altype try` returns candidate rows cleanly.
3. Ask the human to run one live check: type a sentence in any app, press
   their `rewrite` shortcut, and confirm the list opens and replaces text on
   pick.
