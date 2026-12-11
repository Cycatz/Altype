.PHONY: build install update install-ibus uninstall check theme

PKG_CONFIG_PATH := $(HOME)/.local/lib64/pkgconfig:$(HOME)/.local/lib/pkgconfig:$(PKG_CONFIG_PATH)

build:
	PKG_CONFIG_PATH="$(PKG_CONFIG_PATH)" cmake -S fcitx5-altype -B fcitx5-altype/build
	cmake --build fcitx5-altype/build

install:
	./tools/install.sh

# Pull the latest code, then reinstall: the fcitx5 module needs a rebuild and
# the service a restart. Stops if the pull cannot fast-forward.
update:
	@before="$$(altype --version 2>/dev/null || echo 'altype (not installed)')"; \
	git pull --ff-only && $(MAKE) install && \
	echo && echo "$$before -> $$(altype --version)"

install-ibus:
	uv run python tools/install_ibus_rime.py

uninstall:
	-systemctl --user disable --now altype
	rm -f "$${XDG_CONFIG_HOME:-$$HOME/.config}/systemd/user/altype.service"
	-systemctl --user daemon-reload
	rm -f "$${XDG_DATA_HOME:-$$HOME/.local/share}/fcitx5/addon/altype.conf"
	./tools/theme.sh --remove
	-uv tool uninstall altype
	@# libwininfo only if make install built it (it left a list of files).
	@m="$${XDG_DATA_HOME:-$$HOME/.local/share}/altype/wininfo-files"; \
	if [ -f "$$m" ]; then \
	  xargs -d '\n' rm -f -- < "$$m" && rm -f "$$m" && echo "removed libwininfo"; \
	  rmdir "$$(dirname "$$m")" 2>/dev/null || true; \
	fi
	rm -rf "$${XDG_CACHE_HOME:-$$HOME/.cache}/altype"
	@# fcitx5-remote aborts with a core dump when there is no session bus.
	-@if pgrep -x fcitx5 >/dev/null 2>&1 && command -v fcitx5-remote >/dev/null 2>&1 && \
	  { [ -n "$${DBUS_SESSION_BUS_ADDRESS:-}" ] || [ -S "$${XDG_RUNTIME_DIR:-/nonexistent}/bus" ]; }; then \
	  fcitx5-remote -r || true; \
	fi

check:
	python3 tools/check.py

# Use the Altype fcitx5 themes, even if you picked another theme before.
theme:
	./tools/theme.sh --use

