from __future__ import annotations

import json
import struct
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from altype import Altype
from altype.core import wait_until_done


class FakeAI:
    """A transport that records requests and answers from a function."""

    def __init__(self, answer: Callable[[list[dict[str, str]]], Any] | None = None) -> None:
        self.answer = answer or (lambda messages: {"lines": ["one", "two"]})
        self.requests: list[dict[str, Any]] = []

    def __call__(self, settings: dict[str, Any], messages: list[dict[str, str]], max_tokens: int) -> str:
        self.requests.append({"settings": settings, "messages": messages, "max_tokens": max_tokens})
        reply = self.answer(messages)
        return reply if isinstance(reply, str) else json.dumps(reply)

    @property
    def systems(self) -> list[str]:
        return [r["messages"][0]["content"] for r in self.requests]


AI_SETTINGS = {"base_url": "http://fake/v1", "model": "fake", "api_key_command": "echo k"}


@pytest.fixture
def make_altype(tmp_path: Path) -> Iterator[Callable[..., Altype]]:
    made: list[Altype] = []

    def make(config: dict[str, Any] | None = None, files: dict[str, Any] | None = None,
             plugins: dict[str, type] | None = None, transport: Any = None) -> Altype:
        for name, content in (files or {}).items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content if isinstance(content, str) else yaml.safe_dump(content, allow_unicode=True, sort_keys=False))
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.safe_dump(config or {}, allow_unicode=True, sort_keys=False))
        altype = Altype(cfg, plugins=plugins, transport=transport or FakeAI())
        made.append(altype)
        return altype

    yield make
    for altype in made:
        altype.shutdown()


def done(altype: Altype, view: dict[str, Any]) -> dict[str, Any]:
    return wait_until_done(altype, view, timeout=10)


def texts(view: dict[str, Any]) -> list[str]:
    return [row["text"] for row in view["rows"]]


def row(view: dict[str, Any], text: str) -> dict[str, Any]:
    return next(r for r in view["rows"] if r["text"] == text)


def write_stardict(base: Path, entries: dict[str, str], name: str = "Test") -> Path:
    """A small StarDict book, sorted the StarDict way."""
    base.parent.mkdir(parents=True, exist_ok=True)
    idx = bytearray()
    data = bytearray()
    for word in sorted(entries, key=lambda w: (w.encode().lower(), w.encode())):
        blob = entries[word].encode()
        idx += word.encode() + b"\0" + struct.pack(">II", len(data), len(blob))
        data += blob
    base.with_suffix(".idx").write_bytes(bytes(idx))
    base.with_suffix(".dict").write_bytes(bytes(data))
    base.with_suffix(".ifo").write_text(
        f"StarDict's dict ifo file\nversion=2.4.2\nwordcount={len(entries)}\n"
        f"idxfilesize={len(idx)}\nbookname={name}\nsametypesequence=m\n"
    )
    return base
