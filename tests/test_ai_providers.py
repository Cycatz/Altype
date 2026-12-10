"""Tests for native Anthropic and Gemini AI transports."""

from __future__ import annotations

import json

import pytest

from altype import ai


def test_api_kind_and_default_urls():
    assert ai.api_kind({"api": "anthropic"}) == "anthropic"
    assert ai.api_kind({"api": "gemini"}) == "gemini"
    assert ai.api_kind({"base_url": "https://api.anthropic.com"}) == "anthropic"
    assert ai.api_kind({"base_url": "https://generativelanguage.googleapis.com/v1beta"}) == "gemini"
    assert ai.api_kind({"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/"}) == "openai"
    assert ai.api_kind({"base_url": "https://api.openai.com/v1"}) == "openai"

    anth = ai.profile_settings({"api": "anthropic", "model": "claude-haiku-4-5"})
    assert anth["base_url"] == "https://api.anthropic.com"
    gem = ai.profile_settings({"api": "gemini", "model": "gemini-2.5-flash"})
    assert gem["base_url"] == "https://generativelanguage.googleapis.com/v1beta"


def test_provider_env_var_fallback(monkeypatch):
    monkeypatch.delenv("ALTYPE_LLM_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-test")
    assert ai.api_key({"api": "anthropic"}) == "sk-ant-test"
    assert ai.api_key({"api": "gemini"}) == "AIza-test"


def test_anthropic_transport_request_and_response():
    seen: list[tuple[str, dict, dict, float]] = []

    def poster(url, headers, body, timeout):
        seen.append((url, headers, body, timeout))
        return 200, json.dumps({"content": [{"type": "text", "text": "Hello "}, {"type": "text", "text": "world"}]})

    settings = ai.profile_settings({
        "api": "anthropic",
        "model": "claude-haiku-4-5",
        "api_key_command": "echo sk-ant-secret",
        "temperature": 0.2,
    })
    messages = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Hi"},
    ]
    out = ai.anthropic_transport(settings, messages, max_tokens=200, poster=poster)
    assert out == "Hello world"
    url, headers, body, _ = seen[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "sk-ant-secret"
    assert headers["anthropic-version"] == ai.ANTHROPIC_VERSION
    assert body["model"] == "claude-haiku-4-5"
    assert body["system"] == "Be brief."
    assert body["messages"] == [{"role": "user", "content": "Hi"}]
    assert body["max_tokens"] == 200
    assert body["temperature"] == 0.2


def test_anthropic_transport_error():
    poster = lambda u, h, b, t: (400, json.dumps({"error": {"message": "bad model"}}))
    settings = ai.profile_settings({"api": "anthropic", "model": "bad", "api_key_command": "echo k"})
    with pytest.raises(ai.AIError, match="Anthropic HTTP 400: bad model"):
        ai.anthropic_transport(settings, [{"role": "user", "content": "hi"}], 50, poster=poster)


def test_gemini_transport_request_and_response():
    seen: list[tuple[str, dict, dict, float]] = []

    def poster(url, headers, body, timeout):
        seen.append((url, headers, body, timeout))
        return 200, json.dumps({"candidates": [{"content": {"parts": [{"text": "Fixed "}, {"text": "text"}]}}]})

    settings = ai.profile_settings({
        "api": "gemini",
        "model": "gemini-2.5-flash",
        "api_key_command": "echo AIza-secret",
    })
    messages = [
        {"role": "system", "content": "Fix grammar."},
        {"role": "user", "content": "i has apple"},
        {"role": "assistant", "content": "I have an apple."},
        {"role": "user", "content": "shorter"},
    ]
    out = ai.gemini_transport(settings, messages, max_tokens=150, poster=poster)
    assert out == "Fixed text"
    url, headers, body, _ = seen[0]
    assert url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    assert headers["x-goog-api-key"] == "AIza-secret"
    assert "AIza-secret" not in url
    assert body["systemInstruction"] == {"parts": [{"text": "Fix grammar."}]}
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    assert body["generationConfig"]["maxOutputTokens"] == 150


def test_gemini_transport_error():
    poster = lambda u, h, b, t: (403, json.dumps({"error": {"message": "invalid key"}}))
    settings = ai.profile_settings({"api": "gemini", "model": "gemini-2.5-flash", "api_key_command": "echo k"})
    with pytest.raises(ai.AIError, match="Gemini HTTP 403: invalid key"):
        ai.gemini_transport(settings, [{"role": "user", "content": "hi"}], 50, poster=poster)


def test_top_level_ai_section_is_rejected(make_altype):
    bad = make_altype({"ai": {"api": "anthropic", "model": "claude-haiku-4-5"}, "plugins": {}})
    assert any("unknown section 'ai'" in p for p in bad.check())
    assert ai.AI_APIS == ("openai", "anthropic", "gemini")
