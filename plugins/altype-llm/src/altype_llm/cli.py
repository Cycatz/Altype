"""altype-llm: standalone command plugin that calls an LLM for Altype.

Speaks `protocol: jsonrpc` (default, long-running server), `protocol: jsonl`
(`--jsonl`, one-shot), and plain text (`--text`). Supports OpenAI, Anthropic,
Gemini, and OpenAI-compatible proxies, with YAML-first gptel-style composable
presets.

Config lookup (in priority order):
1. Per-plugin `settings` passed by Altype (`preset` / `action`, `api`,
   `base_url`, `model`, `profile`, `system`, `tone`, `options`, `review`,
   `tones`, `explain`, `format`, `context`, `preset_paths`, ...).
2. `~/.config/altype/plugins/altype-llm/config.yaml` (or `$ALTYPE_LLM_CONFIG`,
   falling back to legacy `~/.config/altype/llm.yaml`), plus sibling
   `presets.yaml` and environment variables.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import textwrap
from pathlib import Path
from typing import Any, Callable

import yaml

from . import presets, transports

DEFAULT_ABOUT = "someone who writes in English as a second language"

TONE_TEXT = {
    "formal": "Formal writing: papers, technical blogs, work email.",
    "daily": "Everyday writing: social posts, casual email, journaling.",
    "chat": (
        "Chat messages: Slack, Discord, texting. Write like a native speaker typing to "
        "a friend or teammate: short, relaxed, contractions, no stiff words. In the "
        "review, texting style is fine: lowercase, no final period, dropped subjects "
        '("sounds good"), and common short forms ("tmr", "lol", "btw").'
    ),
}

REVIEW_RULES = """Also review the English the user wrote, and set "ok". The user wants
a strict review.

"ok": true only if a careful native speaker would send it exactly as written.
"ok": false if a native speaker would change any word or word order:
- question word order ("why it's so bad" -> "why is it so bad")
- a missing word, object, or ending ("let's try anyway" -> "let's try it anyway")
- two sentences joined with only a comma
- grammar, tense, or agreement ("sub milliseconds is" -> "sub-millisecond latency is")
- a wrong, vague, or unnatural word or phrase ("I got noticed" means people noticed me)
- a misspelled word, or a key or product name in lowercase ("tab" -> "Tab")
- correct but not how a native speaker would say it: a word-for-word translation,
  a stiff or bookish word in chat, or a noun phrase where natives use a verb
  ("what is the meaning of this?" -> "what does this mean?")
  Ask yourself: would a native speaker type these exact words here? If not, it is an issue.

Still "ok": true:
- casual chat that natives really type ("lol that's wild", "sounds good, see you tmr")
- only a missing final period, or a lowercase first letter
- another language mixed into the sentence (review only the English part)
- a word like "it" or "that" that points to something earlier in the talk
- casual chat (the text or the <context> reads like texting): lowercase "i", a
  lowercase start, no final period, and short replies are all fine there. Never
  set ok false only for these, and never only because a reply is short

If ok is false, name the main problem in at most 15 words. If ok is true, say so in
a few plain words; do not praise. Only if the text has no English at all, set ok to
null and leave the comment empty; still give the options.

If ok is false, also describe the main mistake in "mistake":
- "wrong": the exact wrong words from the user's text, at most 4 words
- "right": what to write instead, as one string (one fix only; never two joined by "or")
- "rule": the general rule in at most 10 words
If ok is not false, set "mistake" to null."""

REGISTER_GUIDE = (
    'Mark each option\'s register: "chat" (texting, Slack, Discord), "daily" (social '
    'posts, casual email), "formal" (papers, technical blogs, work email), or "both" '
    "(fits daily and formal)."
)

DASH_RE = re.compile(r"\s*[\u2014\u2013]\s*")
REPLY_SHOWN = 70

# Expose built-in preset titles for inspection and doc generation.
PRESETS: dict[str, tuple[str, str]] = {
    name: (info.title, info.description) for name, info in presets.builtin_presets().items()
}


def _shorten(text: str, width: int = REPLY_SHOWN) -> str:
    line = " ".join(text.split())
    return line if len(line) <= width else line[: width - 1].rstrip() + "\u2026"


def _clean_text(text: str, avoid_em_dash: bool = True) -> str:
    text = text.replace(" -> ", " \u2192 ")
    if avoid_em_dash:
        text = DASH_RE.sub(", ", text)
    return text.strip()


def load_ai_config(config_file: Path | None = None) -> dict[str, Any]:
    """Read model and preset settings from config.yaml (or $ALTYPE_LLM_CONFIG)."""
    path = presets.resolve_config_path(config_file)
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _context_prefix(req: dict[str, Any], text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    before = str(req.get("before") or "")
    if not before:
        return ""
    idx = before.rfind(text)
    ctx = before[:idx].strip() if idx > 0 else ""
    if not ctx:
        return ""
    if len(ctx) > limit:
        ctx = ctx[-limit:].lstrip()
    return f"<context>\n{ctx}\n</context>\n\n"


def _render_template(text: str, values: dict[str, str]) -> str:
    """Substitute known `{key}` tokens without disturbing JSON braces in prompts."""
    out = text
    for key, val in values.items():
        out = out.replace("{" + key + "}", val)
    return out


def _schema_instruction(review: bool, tones: bool) -> str:
    if review and tones:
        return (
            f"{REGISTER_GUIDE}\n"
            'Reply with JSON only: {"review": {"ok": true|false|null, "comment": "...", '
            '"mistake": {"wrong": "...", "right": "...", "rule": "..."} | null}, '
            '"options": [{"text": "...", "note": "...", "register": "chat"|"daily"|"formal"|"both"}]}'
        )
    if review:
        return (
            'Reply with JSON only: {"review": {"ok": true|false|null, "comment": "...", '
            '"mistake": {"wrong": "...", "right": "...", "rule": "..."} | null}, '
            '"options": [{"text": "...", "note": "..."}]}'
        )
    if tones:
        return (
            f"{REGISTER_GUIDE}\n"
            'Reply with JSON only: {"options": [{"text": "...", "note": "...", '
            '"register": "chat"|"daily"|"formal"|"both"}]}'
        )
    return ""


def _build_messages(
    req: dict[str, Any],
    text: str,
    state: dict[str, Any],
    talk: list[tuple[str, str]] | None = None,
) -> tuple[str, str]:
    count = int(state.get("options") or 3)
    about = str(state.get("about_you") or DEFAULT_ABOUT)
    tone = str(state.get("tone") or "auto")
    forced = tone if tone in TONE_TEXT else None
    tone_instruction = (
        TONE_TEXT[forced]
        + f' The user set this tone for where they type. Every option must be "{forced}" '
        "register and marked so, even when the input is more casual or more formal: "
        "rewriting it into this tone is the point."
        if forced
        else "Match the register of the input."
    )

    base_system = _render_template(
        str(state.get("system") or ""),
        {
            "about_you": about,
            "options": str(count),
            "tone": tone,
            "tone_instruction": tone_instruction,
            "nuance_scope": "" if forced else " or tone",
        },
    ).strip()

    review = bool(state.get("review", False))
    tones = bool(state.get("tones", False))
    follow_up = bool(state.get("follow_up", False))
    fmt = str(state.get("format") or "json").lower()
    context_limit = int(state.get("context") or 0)

    parts: list[str] = []
    if base_system:
        parts.append(base_system)
    if review:
        parts.append(REVIEW_RULES)
    if context_limit > 0:
        parts.append(
            "If earlier text comes as <context>, use it only to tell the situation and register "
            "(casual chat, an email, a paper). Process only the <text>."
        )
    if follow_up:
        parts.append(
            "Also suggest one short follow-up question the user would likely ask next, in the same language.\n"
            'Reply with JSON only: {"reply": "...", "follow_up": "..."}'
        )
    elif fmt == "json":
        schema = _schema_instruction(review, tones)
        if schema:
            parts.append(schema)
        elif "json" not in base_system.lower():
            parts.append('Return JSON only: {"rows": [{"text": "...", "note": "short reason"}]}.')

    system = "\n\n".join(p for p in parts if p)

    ctx = _context_prefix(req, text, context_limit)
    history_prefix = (
        "The talk so far:\n" + "".join(f"Q: {q}\nA: {a}\n\n" for q, a in talk)
        if talk
        else ""
    )
    if follow_up:
        user = f"{ctx}{history_prefix}Question:\n<question>\n{text}\n</question>"
    elif bool(state.get("wrap_text", fmt != "text")):
        header = str(state.get("user_prompt") or "Text to process (do not reply to it):")
        user = f"{ctx}{history_prefix}{header}\n<text>\n{text}\n</text>"
    else:
        user = f"{ctx}{history_prefix}{text}"
    if tones and forced:
        user += f'\nRequired tone for every option: "{forced}".'
    return system, user


def check_reply(data: dict[str, Any], *, review: bool = False, follow_up: bool = False) -> str | None:
    """What is wrong with a parsed reply, in words the AI can act on, or
    None when it is usable."""
    if follow_up:
        if not isinstance(data.get("reply") or data.get("text"), str):
            return '"reply" must be one string'
        return None
    items = data.get("options", data.get("rows"))
    if not isinstance(items, list) or not items:
        return '"options" must be a list with at least one option'
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            return f'option {i} must be an object with a non-empty "text" string'
        for key in ("note", "register"):
            if key in item and not isinstance(item[key], str):
                return f'"{key}" in option {i} must be one string'
    if review:
        rv = data.get("review")
        if not isinstance(rv, dict):
            return '"review" must be an object'
        if rv.get("ok") not in (True, False, None):
            return '"ok" must be true, false, or null'
        if not isinstance(rv.get("comment", ""), str):
            return '"comment" must be one string'
        mistake = rv.get("mistake")
        if mistake is not None:
            if not isinstance(mistake, dict):
                return '"mistake" must be an object or null'
            for key, value in mistake.items():
                if not isinstance(value, str):
                    return f'"{key}" in "mistake" must be one string'
    return None


def _call_json(
    call: transports.Transport,
    settings: dict[str, Any],
    system: str,
    user: str,
    max_tokens: int,
    check: Callable[[dict[str, Any]], str | None] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Asks for JSON and checks the reply. On a broken or wrong reply, asks
    once more and says what was wrong. If that fails too, keeps the best of
    the two: a reply that parses, else what still reads in a broken one."""

    def read(raw: str) -> tuple[dict[str, Any] | None, str | None]:
        try:
            data = transports.parse_json(raw)
        except transports.AIError as e:
            return None, str(e).removeprefix("the AI's ").replace("JSON is broken", "reply is not valid JSON")
        return data, check(data) if check else None

    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    raw = call(settings, messages, max_tokens).strip()
    if not raw:
        return None, ""
    data, problem = read(raw)
    if problem is None:
        return data, raw
    retry = messages + [
        {"role": "assistant", "content": raw},
        {"role": "user", "content": (
            f"Your reply has a problem: {problem}. Send the whole reply again as valid "
            "JSON only, in the same format. Every value is one string, list, or object."
        )},
    ]
    raw2 = call(settings, retry, max_tokens).strip()
    data2, problem2 = read(raw2) if raw2 else (None, "empty")
    if problem2 is None:
        return data2, raw2
    for d, r in ((data2, raw2), (data, raw)):
        if d is not None:
            return d, r
    for r in (raw2, raw):
        if r and (salvaged := transports.salvage_json(r)) is not None:
            return salvaged, r
    return None, raw


# Settings and flags that 0.2.0 removed. They used to add instruction files
# to the prompt. Warn in the list so the prompt does not change quietly.
REMOVED_SETTINGS = ("instructions", "instruction_paths", "add_instructions")
REMOVED_FLAGS = {"--instruction": "removed_instruction", "--instruction-path": "removed_instruction_path"}
REMOVED_HINT = "Put the text in a preset: system: {append: <text or file>}."


def removed_warnings(
    base_ai: dict[str, Any], req_settings: dict[str, Any], legacy_flags: list[str] | None = None
) -> list[str]:
    """One message for each removed setting or flag that is still in use."""
    msgs = [f"`{k}:` in config.yaml was removed in 0.2.0" for k in REMOVED_SETTINGS if k in base_ai]
    msgs += [f"`{k}:` in plugin settings was removed in 0.2.0" for k in REMOVED_SETTINGS if k in req_settings]
    msgs += [f"`{f}` was removed in 0.2.0" for f in legacy_flags or []]
    return msgs


def _info_rows(msgs: list[str]) -> list[dict[str, Any]]:
    return [{"info": f"altype-llm: {m}", "lines": [REMOVED_HINT]} for m in msgs]


def _fallback_rows(raw: str, with_apply: Any, avoid_em_dash: bool, tag: str) -> list[dict[str, Any]]:
    """The reply when it gave no usable JSON. Plain prose becomes one row;
    broken JSON never does, since picking it would type the JSON into
    your text."""
    if not raw:
        return []
    if transports.looks_like_json(raw):
        return [{"info": "altype-llm: the AI's reply was broken JSON. Try again."}]
    return [with_apply({"text": _clean_text(raw, avoid_em_dash), "tag": tag})]


def run_request(
    req: dict[str, Any],
    preset: str,
    prompt: str,
    prompt_file: str,
    base_ai: dict[str, Any],
    cli_profile: str = "",
    transport: transports.Transport | None = None,
    cli_preset_paths: list[str] | None = None,
    base_dir: Path | None = None,
    talk: list[tuple[str, str]] | None = None,
    apply_override: str = "",
    legacy_flags: list[str] | None = None,
    follow_rows: bool = True,
) -> list[dict[str, Any]]:
    """Rows for one request. Set `follow_rows=False` in the one-shot modes
    (`--jsonl`, `--text`): they cannot answer a later `altype/action`, so a
    follow-up row there would do nothing when picked."""
    text = str(req.get("text") or "").strip()
    if not text:
        return []
    req_settings = req.get("settings") if isinstance(req.get("settings"), dict) else {}
    warn_rows = _info_rows(removed_warnings(base_ai, req_settings, legacy_flags))
    return warn_rows + _run_request(
        req, text, req_settings, preset, prompt, prompt_file, base_ai, cli_profile,
        transport, cli_preset_paths, base_dir, talk, apply_override, follow_rows,
    )


def _run_request(
    req: dict[str, Any],
    text: str,
    req_settings: dict[str, Any],
    preset: str,
    prompt: str,
    prompt_file: str,
    base_ai: dict[str, Any],
    cli_profile: str,
    transport: transports.Transport | None,
    cli_preset_paths: list[str] | None,
    base_dir: Path | None,
    talk: list[tuple[str, str]] | None,
    apply_override: str,
    follow_rows: bool,
) -> list[dict[str, Any]]:
    primary_name, state = presets.resolve_effective(
        base_ai,
        req_settings,
        preset,
        cli_profile=cli_profile,
        cli_prompt=prompt,
        cli_prompt_file=prompt_file,
        cli_preset_paths=cli_preset_paths,
        base_dir=base_dir,
    )
    avoid_em_dash = bool(state.get("avoid_em_dash", True))
    max_tokens = int(state.get("max_tokens") or 800)
    call = transport or transports.default_transport
    fmt = str(state.get("format") or "json").lower()
    review_on = bool(state.get("review", False))
    tones_on = bool(state.get("tones", False))
    follow_up_on = bool(state.get("follow_up", False))
    apply_mode = apply_override or str(state.get("apply") or "replace")
    tag = str(state.get("tag") if state.get("tag") is not None else primary_name)

    def with_apply(row: dict[str, Any]) -> dict[str, Any]:
        if apply_mode and apply_mode != "replace":
            row["apply"] = apply_mode
        return row

    system, user = _build_messages(req, text, state, talk=talk)

    if follow_up_on:
        data, raw = _call_json(call, state, system, user, max_tokens, lambda d: check_reply(d, follow_up=True))
        if data is not None:
            reply_raw = str(data.get("reply") or data.get("text") or "").strip()
            follow_raw = str(data.get("follow_up") or "").strip()
            out: list[dict[str, Any]] = []
            if reply_raw:
                clean_reply = _clean_text(reply_raw, avoid_em_dash)
                row: dict[str, Any] = {"text": clean_reply, "note": "reply", "tag": tag or primary_name or "llm"}
                short = _shorten(clean_reply)
                if short != clean_reply:
                    row["display"] = short
                out.append(with_apply(row))
            if follow_raw and follow_rows:
                clean_follow = _clean_text(follow_raw, avoid_em_dash)
                out.append({
                    "action": "follow",
                    "title": f"Ask: {clean_follow}",
                    "group": "new",
                    "data": {"question": clean_follow},
                })
            if out:
                return out
        return _fallback_rows(raw, with_apply, avoid_em_dash, tag or primary_name or "llm")

    if fmt == "json":
        data, raw = _call_json(call, state, system, user, max_tokens, lambda d: check_reply(d, review=review_on))
        if data is not None:
            out = []
            review = data.get("review")
            if review_on and isinstance(review, dict):
                ok = review.get("ok") if review.get("ok") in (True, False) else None
                verdict_obj: dict[str, Any] = {
                    "ok": ok,
                    "comment": _clean_text(str(review.get("comment") or ""), avoid_em_dash),
                }
                mistake = review.get("mistake")
                if ok is False and isinstance(mistake, dict):
                    verdict_obj["mistake"] = {
                        k: _clean_text(str(v), avoid_em_dash) for k, v in mistake.items() if v is not None
                    }
                out.append({"verdict": verdict_obj})

            items = data.get("options") or data.get("rows") or []
            limit = int(state.get("options") or 0)
            if isinstance(items, list):
                selected = items[:limit] if limit > 0 else items
                for item in selected:
                    if isinstance(item, dict) and str(item.get("text") or "").strip():
                        row = {
                            "text": _clean_text(str(item["text"]), avoid_em_dash),
                            "tag": tag,
                        }
                        if tones_on:
                            reg = str(item.get("register") or item.get("tone") or "").lower()
                            row["tone"] = reg if reg in ("chat", "daily", "formal", "both") else "daily"
                        if item.get("note"):
                            row["note"] = _clean_text(str(item["note"]), avoid_em_dash)
                        out.append(with_apply(row))
            if out:
                return out
        return _fallback_rows(raw, with_apply, avoid_em_dash, tag or primary_name or "llm")

    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    raw = call(state, messages, max_tokens).strip()
    return [with_apply({"text": _clean_text(raw, avoid_em_dash), "tag": tag or primary_name or "llm"})] if raw else []


def run_details(
    text: str,
    row_doc: dict[str, Any] | None,
    verdict: dict[str, Any] | None,
    state: dict[str, Any],
    transport: transports.Transport | None = None,
) -> list[str]:
    if state.get("follow_up", False):
        # A follow-up reply is an answer, not a suggestion to explain: Right
        # shows the whole reply when the row cut it short.
        if isinstance(row_doc, dict) and row_doc.get("text"):
            full = str(row_doc["text"])
            if len(full) > REPLY_SHOWN:
                return textwrap.wrap(full, REPLY_SHOWN)[:12]
        return []
    if not state.get("explain", False):
        return []
    about = str(state.get("about_you") or DEFAULT_ABOUT)
    custom_explain = str(state.get("explain_prompt") or "").strip()
    if custom_explain:
        system = custom_explain
        if "json" not in system.lower():
            system += '\nReply with JSON only: {"lines": ["...", "...", "..."]}'
        user_parts = [f"<text>\n{text}\n</text>"]
        if isinstance(row_doc, dict) and row_doc.get("text"):
            user_parts.append(f"<suggestion>{row_doc['text']}</suggestion>")
        if verdict is not None:
            user_parts.append(f"<review>{json.dumps(verdict, ensure_ascii=False)}</review>")
        user_msg = "\n".join(user_parts)
    else:
        if isinstance(row_doc, dict) and row_doc.get("text"):
            task = (
                "The user wrote the text below, and a suggested way to say it is:\n"
                f"<suggestion>{row_doc['text']}</suggestion>\n"
                "Explain the difference. Line 1: what the key words in the suggestion mean or do. "
                "Line 2: how that differs from the user's wording (or, if the user's wording is "
                "fine, when to pick the suggestion instead). Line 3: one new example sentence "
                "that uses the suggestion's key words in another situation, in quotes."
            )
        elif row_doc is None and verdict is not None:
            task = (
                f"Explain the review of the user's text below. The review said: {json.dumps(verdict, ensure_ascii=False)}\n"
                "Line 1: what is wrong (or, if ok, what makes it natural). Line 2: the general "
                "rule. Line 3: one new example sentence that follows the rule, in quotes."
            )
        else:
            return []
        system = (
            f"You explain English usage to {about}. Plain words, at most 14 words per line, "
            f"no grammar jargon, no praise. {task}\n"
            'Reply with JSON only: {"lines": ["...", "...", "..."]}'
        )
        user_msg = f"<text>\n{text}\n</text>"

    call = transport or transports.default_transport
    data, _ = _call_json(call, state, system, user_msg, 300)
    if not data or not isinstance(data.get("lines"), list):
        return []
    avoid_em_dash = bool(state.get("avoid_em_dash", True))
    return [_clean_text(str(x), avoid_em_dash) for x in data["lines"] if str(x).strip()][:3]


def _base_dir(config_file: Path | None) -> Path:
    return presets.resolve_config_path(config_file).parent


def serve_text(args: argparse.Namespace, base_ai: dict[str, Any], transport: transports.Transport | None = None) -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    rows = run_request(
        {"text": raw},
        args.preset,
        args.prompt,
        args.prompt_file,
        base_ai,
        args.profile,
        transport=transport,
        cli_preset_paths=args.preset_paths,
        base_dir=_base_dir(args.config),
        legacy_flags=getattr(args, "legacy_flags", None),
        follow_rows=False,
    )
    for row in rows:
        if "text" in row:
            print(row["text"], flush=True)
        elif "info" in row:
            print(row["info"], file=sys.stderr, flush=True)
    return 0


def serve_jsonl(args: argparse.Namespace, base_ai: dict[str, Any], transport: transports.Transport | None = None) -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    req = json.loads(raw)
    rows = run_request(
        req,
        args.preset,
        args.prompt,
        args.prompt_file,
        base_ai,
        args.profile,
        transport=transport,
        cli_preset_paths=args.preset_paths,
        base_dir=_base_dir(args.config),
        legacy_flags=getattr(args, "legacy_flags", None),
        follow_rows=False,
    )
    for row in rows:
        print(json.dumps(row, ensure_ascii=False), flush=True)
    return 0


def serve_jsonrpc(args: argparse.Namespace, base_ai: dict[str, Any], transport: transports.Transport | None = None) -> int:
    def send(obj: dict[str, Any]) -> None:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

    base_dir = _base_dir(args.config)
    init_settings: dict[str, Any] = {}
    sessions: dict[str, dict[str, Any]] = {}

    def _remember_session(sid: str, entry: dict[str, Any]) -> None:
        sessions[sid] = entry
        if len(sessions) > 32:
            sessions.pop(next(iter(sessions)))

    def _run_turn(sid: str, ctx: dict[str, Any], text: str, req_doc: dict[str, Any]) -> list[dict[str, Any]]:
        # A prompted turn answers a question you typed, not your text, so the
        # answer never replaces your text: it goes in at the cursor. Only
        # `apply: after` with text there (`input: prompt`) keeps its mode,
        # for the space between your text and the answer.
        has_text = bool(str(ctx["req"].get("text") or "").strip())
        keep_after = has_text and str(ctx["state"].get("apply") or "replace") == "after"
        apply_override = "insert" if ctx.get("prompted") and not keep_after else ""
        rows = run_request(
            {**req_doc, "text": text, "settings": ctx["settings"]},
            args.preset,
            args.prompt,
            args.prompt_file,
            base_ai,
            args.profile,
            transport=transport,
            cli_preset_paths=args.preset_paths,
            base_dir=base_dir,
            talk=ctx["talk"],
            apply_override=apply_override,
            legacy_flags=getattr(args, "legacy_flags", None),
        )
        ctx["text"] = text
        ctx["verdict"] = next((r["verdict"] for r in rows if "verdict" in r), None)
        if ctx["state"].get("follow_up"):
            reply_text = next((str(r["text"]) for r in rows if "text" in r), "")
            if reply_text:
                ctx["talk"].append((text, reply_text))
        return rows

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            if isinstance(params.get("settings"), dict):
                init_settings = params["settings"]
            try:
                _name, state = presets.resolve_effective(
                    base_ai,
                    init_settings,
                    args.preset,
                    cli_profile=args.profile,
                    cli_prompt=args.prompt,
                    cli_prompt_file=args.prompt_file,
                    cli_preset_paths=args.preset_paths,
                    base_dir=base_dir,
                )
            except Exception as e:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}})
                continue
            result: dict[str, Any] = {"title": state["title"]}
            if state.get("description"):
                result["description"] = state["description"]
            if state.get("verb"):
                result["verb"] = state["verb"]
            if state.get("review"):
                result["judges"] = True
            if str(state.get("input") or "text") in ("prompt", "auto"):
                result["needs_text"] = False
            if str(state.get("apply") or "replace") != "replace":
                result["apply"] = str(state["apply"])
            send({"jsonrpc": "2.0", "id": mid, "result": result})
        elif method == "altype/open":
            merged_req = dict(params)
            merged_settings = {**init_settings, **(params.get("settings") or {})}
            merged_req["settings"] = merged_settings
            try:
                _name, state = presets.resolve_effective(
                    base_ai,
                    merged_settings,
                    args.preset,
                    cli_profile=args.profile,
                    cli_prompt=args.prompt,
                    cli_prompt_file=args.prompt_file,
                    cli_preset_paths=args.preset_paths,
                    base_dir=base_dir,
                )
                sid = str(params.get("session") or "")
                input_mode = str(state.get("input") or "text")
                text = str(params.get("text") or "").strip()
                if input_mode == "prompt" or (input_mode == "auto" and not text):
                    ctx = {
                        "text": "",
                        "verdict": None,
                        "state": state,
                        "settings": merged_settings,
                        "req": merged_req,
                        "talk": [],
                        "prompted": True,
                    }
                    _remember_session(sid, ctx)
                    prompt_label = str(state.get("input_prompt") or f"{state['title']}: ")
                    send({"jsonrpc": "2.0", "method": "altype/input", "params": {"session": sid, "prompt": prompt_label}})
                    send({"jsonrpc": "2.0", "id": mid, "result": {}})
                else:
                    ctx = {
                        "text": text,
                        "verdict": None,
                        "state": state,
                        "settings": merged_settings,
                        "req": merged_req,
                        "talk": [],
                        "prompted": False,
                    }
                    _remember_session(sid, ctx)
                    rows = _run_turn(sid, ctx, text, merged_req)
                    for row in rows:
                        send({"jsonrpc": "2.0", "method": "altype/row", "params": {"session": sid, "row": row}})
                    send({"jsonrpc": "2.0", "id": mid, "result": {}})
            except Exception as e:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}})
        elif method == "altype/submit":
            sid = str(params.get("session") or "")
            ctx = sessions.get(sid)
            if ctx is None:
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
                continue
            try:
                question = str(params.get("text") or "").strip()
                if not question:
                    prompt_label = str(ctx["state"].get("input_prompt") or f"{ctx['state']['title']}: ")
                    send({"jsonrpc": "2.0", "method": "altype/input", "params": {"session": sid, "prompt": prompt_label}})
                    send({"jsonrpc": "2.0", "id": mid, "result": {}})
                    continue
                rows = _run_turn(sid, ctx, question, ctx["req"])
                for row in rows:
                    send({"jsonrpc": "2.0", "method": "altype/row", "params": {"session": sid, "row": row}})
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
            except Exception as e:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}})
        elif method == "altype/action":
            sid = str(params.get("session") or "")
            ctx = sessions.get(sid)
            if ctx is None:
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
                continue
            try:
                if params.get("action") == "follow":
                    row_data = (params.get("row") or {}).get("data") or {}
                    question = str(row_data.get("question") or "").strip()
                    if question:
                        send({"jsonrpc": "2.0", "method": "altype/clear", "params": {"session": sid}})
                        rows = _run_turn(sid, ctx, question, ctx["req"])
                        for row in rows:
                            send({"jsonrpc": "2.0", "method": "altype/row", "params": {"session": sid, "row": row}})
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
            except Exception as e:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}})
        elif method == "altype/details":
            sid = str(params.get("session") or "")
            ctx = sessions.get(sid)
            if ctx is None:
                send({"jsonrpc": "2.0", "id": mid, "result": {"lines": []}})
            else:
                try:
                    lines = run_details(
                        ctx["text"],
                        params.get("row"),
                        ctx.get("verdict"),
                        ctx["state"],
                        transport=transport,
                    )
                    send({"jsonrpc": "2.0", "id": mid, "result": {"lines": lines}})
                except Exception as e:
                    send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}})
        elif method == "altype/close":
            sid = str(params.get("session") or "")
            sessions.pop(sid, None)
        elif method == "shutdown":
            break
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="altype-llm", description="LLM command plugin for Altype")
    p.add_argument("preset", nargs="?", default="", help=f"preset name or file ({', '.join(PRESETS)})")
    p.add_argument("--jsonl", action="store_true", help="run in one-shot JSON Lines mode instead of JSON-RPC 2.0")
    p.add_argument("--text", action="store_true", help="read plain text from stdin and print candidate text lines")
    p.add_argument("--list-presets", action="store_true", help="list available presets and exit")
    p.add_argument("--profile", default="", help="AI profile name from config.yaml")
    p.add_argument("--config", type=Path, default=None, help="path to altype-llm config.yaml")
    p.add_argument("--prompt", default="", help="inline system prompt override")
    p.add_argument("--prompt-file", default="", help="path to a markdown/text system prompt file")
    p.add_argument("--preset-path", dest="preset_paths", action="append", default=[], help="extra preset YAML file or folder")
    # Removed in 0.2.0. Still accepted, so an old config warns in the list
    # and keeps working, in place of exiting with a usage error.
    for flag in REMOVED_FLAGS:
        p.add_argument(flag, dest=REMOVED_FLAGS[flag], action="append", default=[], help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None, transport: transports.Transport | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.legacy_flags = [flag for flag, dest in REMOVED_FLAGS.items() if getattr(args, dest)]
    base_ai = load_ai_config(args.config)
    if args.list_presets:
        reg = presets.make_registry(base_ai, cli_preset_paths=args.preset_paths, base_dir=_base_dir(args.config))
        for info in reg.list_presets():
            desc = f" - {info.description}" if info.description else ""
            print(f"{info.name:12s} {info.title}{desc}")
        return 0
    if args.text:
        return serve_text(args, base_ai, transport=transport)
    if args.jsonl:
        return serve_jsonl(args, base_ai, transport=transport)
    return serve_jsonrpc(args, base_ai, transport=transport)


if __name__ == "__main__":
    raise SystemExit(main())
