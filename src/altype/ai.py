"""The AI service: plugins call the AI through here, never directly.

Connection settings live in config.yaml's ai: section, as one connection or
named profiles:

    ai:
      default: fast
      profiles:
        fast: {base_url: ..., model: haiku, api_key_file: ~/.config/llm/key, max_tokens: 800}
        smart: {model: sonnet}                 # unset fields come from the default
      never_send:                              # rules: no AI request from these places
        passwords: {when: {app: keepassxc}}

Any OpenAI-compatible server works. The key comes from api_key_file,
api_key_command, or ALTYPE_LLM_API_KEY; never from config.yaml itself.
ALTYPE_LLM_BASE_URL and ALTYPE_LLM_MODEL fill in when unset.

What leaves the machine passes through here, so the core limits it once
for every plugin:

    ai:
      rules:                     # per place, the first match wins
        work-chat:
          when: {app: Slack}
          context: 0             # at most this much text before yours
          profile: local         # this profile only

Secrets are masked in every request (see secrets.py), and each request is
kept with the session as it left, for history and `altype try --dry-run`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import rules, secrets


class AIError(Exception):
    pass


class AIBlocked(AIError):
    """A never_send rule matched where you type."""


class Cancelled(AIError):
    """The list closed: the answer is not wanted anymore."""


@dataclass
class AIRequest:
    purpose: str  # a free word hooks can check, such as "rewrite"
    system: list[str]  # parts of the system prompt; hooks append
    user: str
    profile: str = ""
    max_tokens: int = 0  # 0: the profile's


# A transport sends one request and returns the reply text. The default
# speaks the OpenAI API; tests pass a fake.
Transport = Callable[[dict[str, Any], list[dict[str, str]], int], str]

AI_APIS = ("openai", "anthropic", "gemini")
AI_SETTINGS = (
    "api", "base_url", "model", "api_key_file", "api_key_command", "max_tokens",
    "temperature", "timeout", "retries", "headers",
)
DEFAULTS = {"max_tokens": 800, "temperature": None, "timeout": 20, "retries": 1}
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


def profile_settings(ai: dict[str, Any], name: str = "") -> dict[str, Any]:
    """The settings of profile `name` (or the default), filled in from the
    default profile, the top level of ai:, the environment, and DEFAULTS."""
    profiles = ai.get("profiles") if isinstance(ai.get("profiles"), dict) else {}
    default_name = str(ai.get("default") or (next(iter(profiles)) if profiles else ""))
    merged: dict[str, Any] = dict(DEFAULTS)
    merged.update({k: v for k, v in ai.items() if k not in ("profiles", "default", "never_send", "rules")})
    if default_name in profiles and isinstance(profiles[default_name], dict):
        merged.update(profiles[default_name])
    if name and name in profiles and isinstance(profiles[name], dict):
        merged.update(profiles[name])
    kind = api_kind(merged)
    if not merged.get("base_url"):
        merged["base_url"] = DEFAULT_URLS.get(kind) or os.environ.get("ALTYPE_LLM_BASE_URL", "")
    merged.setdefault("model", os.environ.get("ALTYPE_LLM_MODEL", ""))
    return merged


_key_cache: dict[tuple[str, str], str] = {}


def api_key(settings: dict[str, Any]) -> str:
    """The key for these settings. Every key read is remembered, so it is
    masked wherever a copy of it shows up."""
    key = _read_key(settings)
    secrets.remember(key)
    headers = settings.get("headers")
    for value in headers.values() if isinstance(headers, dict) else []:
        secrets.remember(value)
    return key


def _read_key(settings: dict[str, Any]) -> str:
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
    return ""


def configured(ai: dict[str, Any], name: str = "") -> bool:
    settings = profile_settings(ai, name)
    return bool(settings.get("base_url") and settings.get("model") and api_key(settings))


_clients: dict[tuple[Any, ...], Any] = {}


def openai_transport(settings: dict[str, Any], messages: list[dict[str, str]], max_tokens: int) -> str:
    from openai import OpenAI

    key = api_key(settings)
    headers = settings.get("headers") if isinstance(settings.get("headers"), dict) else {}
    cache_key = (settings.get("base_url"), key, float(settings["timeout"]), int(settings["retries"]), tuple(headers.items()))
    if cache_key not in _clients:
        _clients[cache_key] = OpenAI(
            api_key=key,
            base_url=settings.get("base_url"),
            timeout=float(settings["timeout"]),
            max_retries=int(settings["retries"]),
            default_headers=headers or None,
        )
    kwargs: dict[str, Any] = {"model": settings["model"], "max_tokens": max_tokens, "messages": messages}
    if settings.get("temperature") is not None:
        kwargs["temperature"] = float(settings["temperature"])
    resp = _clients[cache_key].chat.completions.create(**kwargs)
    return resp.choices[0].message.content or ""


def _post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> tuple[int, str]:
    import urllib.error
    import urllib.request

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
        for m in messages if m.get("role") != "system"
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


class SessionAI:
    """The AI for one session and one plugin: s.ai in a hook."""

    def __init__(self, session: Any, transport: Transport) -> None:
        self._session = session
        self._transport = transport

    @property
    def available(self) -> bool:
        return self.blocked_by() is None

    @property
    def dry_run(self) -> bool:
        """True for `altype try --dry-run`: requests are kept, not sent."""
        return bool(getattr(self._session, "dry_run", False))

    def blocked_by(self) -> str | None:
        """The never_send rule that matches where you type, or None."""
        return self._session.config.never_send(self._session.place)

    def _limits(self) -> dict[str, Any]:
        return {}

    def clean(self, text: str) -> str:
        """`text` as it may leave the machine: secrets masked. For plugins
        that send text out on their own, such as translate's Google engine."""
        return secrets.mask(text, patterns=self._session.subject.settings.mask_secrets)

    def note_sent(self, entry: dict[str, Any]) -> None:
        """Keep what a plugin sent out on its own (already cleaned), for
        history and --dry-run."""
        self._session.note_sent(entry)

    def text(self, purpose: str, system: str | list[str], user: str, profile: str = "", max_tokens: int = 0) -> str:
        """One request; the reply text. Raises AIBlocked, Cancelled, or
        AIError."""
        req = AIRequest(purpose, [system] if isinstance(system, str) else list(system), user, profile, max_tokens)
        self._session.run_ai_request_hooks(req)
        if rule := self.blocked_by():
            raise AIBlocked(f"not sent: never_send rule {rule!r} matches here")
        if self._session.closed:
            raise Cancelled("the list closed")
        limits = self._limits()
        if "profile" in limits:  # the place decides, not the plugin
            req.profile = str(limits["profile"])
        ai_cfg = getattr(self._session.config, "ai", {})
        settings = profile_settings(ai_cfg, req.profile)
        if not configured(ai_cfg, req.profile):
            raise AIError("no AI set up: configure plugins/altype-llm/config.yaml and use altype-llm")
        messages = [
            {"role": "system", "content": self.clean("\n\n".join(p.strip() for p in req.system if p and p.strip()))},
            {"role": "user", "content": self.clean(req.user)},
        ]
        tokens = int(req.max_tokens or settings["max_tokens"])
        entry: dict[str, Any] = {
            "to": "ai", "purpose": req.purpose, "profile": req.profile, "model": settings.get("model", ""),
            "messages": messages,
        }
        if self.dry_run:
            self.note_sent(entry)
            raise Cancelled("dry run: not sent")
        start = time.monotonic()
        try:
            reply = self._transport(settings, messages, tokens)
        finally:
            entry["ms"] = round((time.monotonic() - start) * 1000)
            self.note_sent(entry)
        entry["reply"] = self.clean(reply)
        if self._session.closed:
            raise Cancelled("the list closed while the AI answered")
        return reply

    def json(self, purpose: str, system: str | list[str], user: str, profile: str = "", max_tokens: int = 0) -> dict[str, Any]:
        """Like text(), for a reply that holds one JSON object; asks once
        more if the reply is not valid JSON."""
        reply = self.text(purpose, system, user, profile, max_tokens)
        try:
            return parse_json(reply)
        except AIError:
            return parse_json(self.text(purpose, system, user + "\n\nReply with JSON only.", profile, max_tokens))


@dataclass
class AIUsage:
    """Not used yet: token counts per request, for a later cost view."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    requests: list[str] = field(default_factory=list)
