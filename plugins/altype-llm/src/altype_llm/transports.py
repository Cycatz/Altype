"""Standalone HTTP transports for altype-llm (OpenAI, Anthropic, Gemini).

This module has zero imports from `altype` so `altype_llm` remains an
independent plugin package.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any


class AIError(Exception):
    pass


# A transport sends one request and returns the reply text.
Transport = Callable[[dict[str, Any], list[dict[str, str]], int], str]

AI_APIS = ("openai", "anthropic", "gemini")
AI_SETTINGS = (
    "api",
    "base_url",
    "model",
    "api_key_file",
    "api_key_command",
    "max_tokens",
    "temperature",
    "timeout",
    "retries",
    "headers",
)
AI_KEYS = frozenset(AI_SETTINGS)
DEFAULTS: dict[str, Any] = {
    "max_tokens": 800,
    "temperature": None,
    "timeout": 20,
    "retries": 1,
}
DEFAULT_URLS = {
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}
ANTHROPIC_VERSION = "2023-06-01"


def api_kind(settings: dict[str, Any]) -> str:
    """Which HTTP API a profile speaks: openai, anthropic, or gemini."""
    explicit = str(settings.get("api") or "").strip().lower()
    if explicit:
        return explicit
    url = str(settings.get("base_url") or "").lower()
    if "anthropic.com" in url:
        return "anthropic"
    if "generativelanguage.googleapis.com" in url and "/openai" not in url:
        return "gemini"
    return "openai"


def profile_settings(ai_cfg: dict[str, Any], name: str = "") -> dict[str, Any]:
    """Settings of profile `name` (or the default), filled from defaults and env."""
    profiles = ai_cfg.get("profiles") if isinstance(ai_cfg.get("profiles"), dict) else {}
    default_name = str(ai_cfg.get("default") or (next(iter(profiles)) if profiles else ""))
    merged: dict[str, Any] = dict(DEFAULTS)
    for k, v in ai_cfg.items():
        if k in AI_KEYS:
            merged[k] = v
    if default_name in profiles and isinstance(profiles[default_name], dict):
        for k, v in profiles[default_name].items():
            if k in AI_KEYS:
                merged[k] = v
    if name and name in profiles and isinstance(profiles[name], dict):
        for k, v in profiles[name].items():
            if k in AI_KEYS:
                merged[k] = v
    kind = api_kind(merged)
    if not merged.get("base_url"):
        merged["base_url"] = DEFAULT_URLS.get(kind) or os.environ.get("ALTYPE_LLM_BASE_URL", "")
    merged.setdefault("model", os.environ.get("ALTYPE_LLM_MODEL", ""))
    return merged


_key_cache: dict[tuple[str, str], str] = {}


def api_key(settings: dict[str, Any]) -> str:
    """Resolve the API key from api_key_file, api_key_command, or environment."""
    if path := settings.get("api_key_file"):
        try:
            return Path(str(path)).expanduser().read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    if command := settings.get("api_key_command"):
        cache_key = ("command", str(command))
        if cache_key not in _key_cache:
            try:
                out = subprocess.run(str(command), shell=True, capture_output=True, text=True, timeout=10)
                _key_cache[cache_key] = out.stdout.strip() if out.returncode == 0 else ""
            except (OSError, subprocess.TimeoutExpired):
                _key_cache[cache_key] = ""
        return _key_cache[cache_key]
    if env_key := os.environ.get("ALTYPE_LLM_API_KEY", ""):
        return env_key
    kind = api_kind(settings)
    if kind == "anthropic":
        return os.environ.get("ANTHROPIC_API_KEY", "")
    if kind == "gemini":
        return os.environ.get("GEMINI_API_KEY", "")
    if kind == "openai":
        return os.environ.get("OPENAI_API_KEY", "")
    return ""


def configured(ai_cfg: dict[str, Any], name: str = "") -> bool:
    settings = profile_settings(ai_cfg, name)
    return bool(settings.get("base_url") and settings.get("model") and api_key(settings))


_clients: dict[tuple[Any, ...], Any] = {}


def openai_transport(settings: dict[str, Any], messages: list[dict[str, str]], max_tokens: int) -> str:
    from openai import OpenAI

    key = api_key(settings)
    headers = settings.get("headers") if isinstance(settings.get("headers"), dict) else {}
    cache_key = (
        settings.get("base_url"),
        key,
        float(settings["timeout"]),
        int(settings["retries"]),
        tuple(sorted((str(k), str(v)) for k, v in headers.items())),
    )
    if cache_key not in _clients:
        _clients[cache_key] = OpenAI(
            api_key=key,
            base_url=settings.get("base_url") or None,
            timeout=float(settings["timeout"]),
            max_retries=int(settings["retries"]),
            default_headers={str(k): str(v) for k, v in headers.items()} or None,
        )
    kwargs: dict[str, Any] = {"model": settings["model"], "max_tokens": max_tokens, "messages": messages}
    if settings.get("temperature") is not None:
        kwargs["temperature"] = float(settings["temperature"])
    resp = _clients[cache_key].chat.completions.create(**kwargs)
    return resp.choices[0].message.content or ""


def _post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def anthropic_transport(
    settings: dict[str, Any],
    messages: list[dict[str, str]],
    max_tokens: int,
    poster: Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]] | None = None,
) -> str:
    """Native Anthropic Messages API (/v1/messages) over stdlib urllib."""
    key = api_key(settings)
    base = str(settings.get("base_url") or DEFAULT_URLS["anthropic"]).rstrip("/")
    url = base if base.endswith("/v1/messages") else (f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages")
    system_parts = [m["content"] for m in messages if m.get("role") == "system" and m.get("content")]
    chat = [{"role": m["role"], "content": m["content"]} for m in messages if m.get("role") != "system"]
    body: dict[str, Any] = {"model": settings["model"], "max_tokens": max_tokens, "messages": chat}
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    if settings.get("temperature") is not None:
        body["temperature"] = float(settings["temperature"])
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    if isinstance(settings.get("headers"), dict):
        headers.update({str(k): str(v) for k, v in settings["headers"].items()})

    status, raw = (poster or _post_json)(url, headers, body, float(settings.get("timeout", 20)))
    if status >= 400:
        try:
            err = json.loads(raw).get("error", {})
            msg = err.get("message") if isinstance(err, dict) else str(err)
        except Exception:
            msg = raw.strip()
        raise AIError(f"Anthropic HTTP {status}: {msg or 'request failed'}")
    data = json.loads(raw)
    blocks = data.get("content") or []
    return "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")


def gemini_transport(
    settings: dict[str, Any],
    messages: list[dict[str, str]],
    max_tokens: int,
    poster: Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]] | None = None,
) -> str:
    """Native Gemini generateContent API over stdlib urllib."""
    key = api_key(settings)
    base = str(settings.get("base_url") or DEFAULT_URLS["gemini"]).rstrip("/")
    model = str(settings["model"])
    if not model.startswith("models/"):
        model = f"models/{model}"
    url = f"{base}/{model}:generateContent"
    system_parts = [m["content"] for m in messages if m.get("role") == "system" and m.get("content")]
    contents = [
        {"role": "model" if m.get("role") == "assistant" else "user", "parts": [{"text": m["content"]}]}
        for m in messages
        if m.get("role") != "system"
    ]
    gen_cfg: dict[str, Any] = {"maxOutputTokens": max_tokens}
    if settings.get("temperature") is not None:
        gen_cfg["temperature"] = float(settings["temperature"])
    body: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
    if system_parts:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    headers = {"x-goog-api-key": key, "content-type": "application/json"}
    if isinstance(settings.get("headers"), dict):
        headers.update({str(k): str(v) for k, v in settings["headers"].items()})

    status, raw = (poster or _post_json)(url, headers, body, float(settings.get("timeout", 20)))
    if status >= 400:
        try:
            err = json.loads(raw).get("error", {})
            msg = err.get("message") if isinstance(err, dict) else str(err)
        except Exception:
            msg = raw.strip()
        raise AIError(f"Gemini HTTP {status}: {msg or 'request failed'}")
    data = json.loads(raw)
    cands = data.get("candidates") or []
    if not cands:
        return ""
    parts = (cands[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict))


def default_transport(settings: dict[str, Any], messages: list[dict[str, str]], max_tokens: int) -> str:
    """Dispatch to OpenAI, Anthropic, or Gemini based on profile settings."""
    kind = api_kind(settings)
    if kind == "anthropic":
        return anthropic_transport(settings, messages, max_tokens)
    if kind == "gemini":
        return gemini_transport(settings, messages, max_tokens)
    return openai_transport(settings, messages, max_tokens)


def parse_json(text: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise AIError("the AI did not answer in JSON")
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise AIError(f"the AI's JSON is broken: {e.msg}") from e
    if not isinstance(data, dict):
        raise AIError("the AI's JSON is not an object")
    return data


_STR = r'"((?:[^"\\]|\\.)*)"'


def looks_like_json(text: str) -> bool:
    """True for a reply meant as JSON, even a broken one."""
    s = text.lstrip()
    return s.startswith(("{", "```")) or bool(re.search(r'"(options|rows|review|reply)"\s*:', text))


def _unquote(s: str) -> str:
    try:
        return json.loads(f'"{s}"')
    except json.JSONDecodeError:
        return s


def _field(body: str, key: str) -> str | None:
    m = re.search(rf'"{key}"\s*:\s*' + _STR, body)
    return _unquote(m.group(1)) if m else None


def salvage_json(text: str) -> dict[str, Any] | None:
    """Best effort for broken JSON, such as a value written as
    "a" or "b". Keeps each option that is valid JSON by itself, and the
    review's ok and comment; drops the rest. None when nothing is left."""
    out: dict[str, Any] = {}
    m = re.search(r'"(options|rows)"\s*:\s*\[', text)
    if m:
        items = []
        for obj in re.finditer(r"\{[^{}]*\}", text[m.end():]):
            # Only an option that is valid JSON by itself: a broken one
            # could give half its text.
            try:
                item = json.loads(obj.group(0))
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                items.append(item)
        if items:
            out["options"] = items
    reply = _field(text, "reply")
    if reply is not None:
        out["reply"] = reply
    if not out:
        return None
    review: dict[str, Any] = {}
    if ok := re.search(r'"ok"\s*:\s*(true|false|null)', text):
        review["ok"] = {"true": True, "false": False}.get(ok.group(1))
    if (comment := _field(text, "comment")) is not None:
        review["comment"] = comment
    if review:
        out["review"] = review
    return out
