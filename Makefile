.PHONY: build install install-ibus uninstall check

PKG_CONFIG_PATH := $(HOME)/.local/lib64/pkgconfig:$(HOME)/.local/lib/pkgconfig:$(PKG_CONFIG_PATH)

build:
	PKG_CONFIG_PATH="$(PKG_CONFIG_PATH)" cmake -S fcitx5-altype -B fcitx5-altype/build
	cmake --build fcitx5-altype/build

install:
	./tools/install.sh

install-ibus:
	uv run python tools/install_ibus_rime.py

uninstall:
	-systemctl --user disable --now altype
	rm -f "$${XDG_CONFIG_HOME:-$$HOME/.config}/systemd/user/altype.service"
	-systemctl --user daemon-reload
	rm -f "$${XDG_DATA_HOME:-$$HOME/.local/share}/fcitx5/addon/altype.conf"
	-uv tool uninstall altype
	@# libwininfo only if make install built it (it left a list of files).
	@m="$${XDG_DATA_HOME:-$$HOME/.local/share}/altype/wininfo-files"; \
	if [ -f "$$m" ]; then \
	  xargs -d '\n' rm -f -- < "$$m" && rm -f "$$m" && echo "removed libwininfo"; \
	  rmdir "$$(dirname "$$m")" 2>/dev/null || true; \
	fi
	rm -rf "$${XDG_CACHE_HOME:-$$HOME/.cache}/altype"
	-command -v fcitx5-remote >/dev/null 2>&1 && fcitx5-remote -r || true

check:
	python3 tools/check.py
