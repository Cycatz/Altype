"""Tests for tools/install_ibus_rime.py (plain YAML/Lua Rime config patching)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "install_ibus_rime.py"
spec = importlib.util.spec_from_file_location("install_ibus_rime", SCRIPT)
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_detect_schema_from_user_yaml_and_default_custom(tmp_path: Path):
    assert mod.detect_schema(tmp_path) == "default"

    (tmp_path / "default.custom.yaml").write_text(
        "patch:\n  schema_list:\n    - schema: bopomofo_tw\n"
    )
    assert mod.detect_schema(tmp_path) == "bopomofo_tw"

    (tmp_path / "user.yaml").write_text(
        "var:\n  previously_selected_schema: luna_pinyin\n"
    )
    assert mod.detect_schema(tmp_path) == "luna_pinyin"


def test_plan_rime_lua_appends_once(tmp_path: Path):
    lua = tmp_path / "rime.lua"
    lua.write_text("-- existing user hook\nmy_func = require('my_func')")
    updated = mod.plan_rime_lua(lua)
    assert updated is not None
    assert "my_func = require('my_func')\n" in updated
    assert 'altype_processor = require("altype_processor")' in updated
    assert 'altype_filter = require("altype_filter")' in updated

    lua.write_text(updated)
    assert mod.plan_rime_lua(lua) is None


def test_plan_schema_custom_preserves_existing_keys_and_is_idempotent(tmp_path: Path):
    custom = tmp_path / "bopomofo_tw.custom.yaml"
    custom.write_text("patch:\n  menu/page_size: 9\n")

    updated = mod.plan_schema_custom(custom)
    assert updated is not None
    parsed = yaml.safe_load(updated)
    assert parsed["patch"]["menu/page_size"] == 9
    assert parsed["patch"]["engine/processors/@before 0"] == "lua_processor@altype_processor"
    assert parsed["patch"]["engine/filters/@before 0"] == "lua_filter@altype_filter"

    custom.write_text(updated)
    assert mod.plan_schema_custom(custom) is None


def test_dry_run_and_rime_only_install(tmp_path: Path, monkeypatch):
    (tmp_path / "user.yaml").write_text("var:\n  previously_selected_schema: bopomofo_tw\n")
    monkeypatch.setattr(mod.shutil, "which", lambda cmd: None if cmd in ("rime_deployer", "gcc") else "/usr/bin/" + cmd)

    # --dry-run writes nothing
    assert mod.main(["--rime-dir", str(tmp_path), "--rime-only", "--dry-run"]) == 0
    assert not (tmp_path / "lua").exists()
    assert not (tmp_path / "rime.lua").exists()

    # --rime-only --yes copies lua files and writes both patches
    assert mod.main(["--rime-dir", str(tmp_path), "--rime-only", "--yes"]) == 0
    assert (tmp_path / "lua" / "altype_processor.lua").is_file()
    assert (tmp_path / "lua" / "altype_filter.lua").is_file()
    assert (tmp_path / "lua" / "altype_core.lua").is_file()
    assert (tmp_path / "lua" / "altype_helper.py").is_file()
    assert (tmp_path / "rime.lua").is_file()
    assert (tmp_path / "bopomofo_tw.custom.yaml").is_file()
