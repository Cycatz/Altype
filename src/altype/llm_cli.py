"""altype-llm: a standalone command plugin that calls an LLM for Altype.

Speaks `protocol: jsonrpc` (default, long-running server), `protocol: jsonl`
(`--jsonl`, one-shot), and plain text (`--text`). Reuses altype.ai, so OpenAI,
Anthropic, Gemini, and OpenAI-compatible proxies all work.

Config example:

    plugins:
      rewrite:
        command: altype-llm
        protocol: jsonrpc
        settings:
          action: rewrite
      fix:
        use: rewrite
        settings:
          action: fix
      ask-oneshot:
        command: altype-llm
        args: [--jsonl, ask]

Model and instruction settings come from (in priority order):
1. Per-plugin `settings` passed by Altype (`action`, `api`, `base_url`, `model`,
   `api_key_file`, `api_key_command`, `profile`, `system`, `tone`, `options`,
   `about_you`, `context`, `instruction_paths`, `instructions`,
   `add_instructions`).
2. `~/.config/altype/llm.yaml` (or `$ALTYPE_LLM_CONFIG`), plus env vars.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from . import ai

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
- "right": what to write instead
- "rule": the general rule in at most 10 words
If ok is not false, set "mistake" to null."""

PRESETS: dict[str, tuple[str, str]] = {
    "rewrite": (
        "Rewrite",
        "Rewrite the user's text to be clear and natural. Return JSON only: "
        '{"rows": [{"text": "...", "note": "short reason"}]} with 2 to 3 options.',
    ),
    "fix": (
        "Fix grammar",
        "Fix only grammar and spelling in the text inside <text>, keeping the user's wording. "
        'Do not reply to it. Return JSON only: {"rows": [{"text": "...", "note": "what changed"}]}.',
    ),
    "shorten": (
        "Shorten",
        "Make the text inside <text> shorter and more direct without losing meaning. "
        'Do not reply to it. Return JSON only: {"rows": [{"text": "...", "note": "short reason"}]} with 2 options.',
    ),
    "polite": (
        "Make it polite",
        "Rewrite the text inside <text> in a polite, natural tone. "
        'Do not reply to it. Return JSON only: {"rows": [{"text": "...", "note": "short reason"}]} with 2 options.',
    ),
    "translate": (
        "Translate",
        "Translate the text inside <text> into natural English (or Traditional Chinese if it is already English). "
        "Always give 2 to 3 options, even for a single word or fragment. Do not reply to it or ask questions. "
        'Return JSON only: {"rows": [{"text": "...", "note": "short note"}]}.',
    ),
    "ask": (
        "Ask",
        "Answer the user's question concisely in 1 to 3 short sentences. Return plain text only.",
    ),
}

AI_KEYS = frozenset(ai.AI_SETTINGS)
BUILTIN_INSTRUCTIONS_DIR = Path(__file__).resolve().parent / "data" / "instructions"
DEFAULT_INSTRUCTIONS = ("no-em-dash",)
FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.S)
DASH_RE = re.compile(r"\s*[\u2014\u2013]\s*")

_INSTRUCTION_CACHE: dict[Path, tuple[int, str]] = {}


def _clean_text(text: str, avoid_em_dash: bool = True) -> str:
    text = text.replace(" -> ", " \u2192 ")
    if avoid_em_dash:
        text = DASH_RE.sub(", ", text)
    return text.strip()


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [str(v) for v in value if v]
    return []


def find_instruction(name: str, paths: list[Path], base_dir: Path | None = None) -> Path | None:
    """Resolve an instruction name (`foo.md` or `foo/SKILL.md`) or direct file path."""
    if "/" in name or name.startswith("~") or name.endswith(".md"):
        direct = Path(name).expanduser()
        if not direct.is_absolute() and base_dir is not None:
            direct = base_dir / direct
        if direct.is_file():
            return direct
    for folder in [*paths, BUILTIN_INSTRUCTIONS_DIR]:
        for candidate in (folder / f"{name}.md", folder / name / "SKILL.md"):
            if candidate.is_file():
                return candidate
    return None


def read_instruction(path: Path) -> str:
    """Read an instruction file, stripping YAML frontmatter and caching by mtime."""
    mtime = path.stat().st_mtime_ns
    cached = _INSTRUCTION_CACHE.get(path)
    if cached is None or cached[0] != mtime:
        text = FRONTMATTER_RE.sub("", path.read_text(encoding="utf-8")).strip()
        cached = (mtime, text)
        _INSTRUCTION_CACHE[path] = cached
    return cached[1]


def load_instructions(
    base_ai: dict[str, Any],
    req_settings: dict[str, Any],
    cli_instructions: list[str] | None = None,
    cli_paths: list[str] | None = None,
    base_dir: Path | None = None,
) -> list[str]:
    """Resolve and read instruction texts for this request."""
    raw_paths = (
        _str_list(base_ai.get("instruction_paths"))
        + _str_list(req_settings.get("instruction_paths"))
        + list(cli_paths or [])
    )
    paths: list[Path] = []
    for p in raw_paths:
        expanded = Path(p).expanduser()
        if not expanded.is_absolute() and base_dir is not None:
            expanded = base_dir / expanded
        paths.append(expanded)

    if "instructions" in req_settings:
        names = _str_list(req_settings.get("instructions"))
    elif cli_instructions:
        names = list(cli_instructions)
    elif "instructions" in base_ai:
        names = _str_list(base_ai.get("instructions"))
    else:
        names = list(DEFAULT_INSTRUCTIONS)

    names += _str_list(base_ai.get("add_instructions"))
    names += _str_list(req_settings.get("add_instructions"))

    texts: list[str] = []
    for name in dict.fromkeys(names):
        path = find_instruction(name, paths, base_dir=base_dir)
        if path is not None:
            text = read_instruction(path)
            if text:
                texts.append(text)
    return texts


def _default_config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "altype"


def load_ai_config(config_file: Path | None = None) -> dict[str, Any]:
    """Read model and instruction settings from llm.yaml (or $ALTYPE_LLM_CONFIG)."""
    if config_file is not None:
        path = config_file
    elif env := os.environ.get("ALTYPE_LLM_CONFIG"):
        path = Path(env).expanduser()
    else:
        path = _default_config_dir() / "llm.yaml"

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


def _build_rewrite_prompt(
    req: dict[str, Any],
    text: str,
    settings: dict[str, Any],
    instructions: list[str],
) -> tuple[str, str]:
    count = int(settings.get("options") or 3)
    about = str(settings.get("about_you") or DEFAULT_ABOUT)
    tone = str(settings.get("tone") or "auto")
    forced = tone if tone in TONE_TEXT else None
    parts = [
        f"You help {about} say things in natural English.\n"
        "The input is a rough English sentence, or text in another language the user "
        "wants to say in English.\n"
        + (
            TONE_TEXT[forced]
            + f' The user set this tone for where they type. Every option must be "{forced}" '
            "register and marked so, even when the input is more casual or more formal: "
            "rewriting it into this tone is the point."
            if forced
            else "Match the register of the input."
        ),
        f"Give {count} options that differ in nuance{'' if forced else ' or tone'}. Keep the user's "
        "meaning. Do not add new facts. Never put placeholders like [thing] in an option: each must be ready to send. "
        "Each note is at most 8 words and says when to use it. "
        f"Always give {count} options, also for a single word or text in another language.",
        REVIEW_RULES,
        "If earlier text comes as <context>, use it only to tell the situation and register "
        "(casual chat, an email, a paper). Review and rewrite only the <text>.",
        'Mark each option\'s register: "chat" (texting, Slack, Discord), "daily" (social '
        'posts, casual email), "formal" (papers, technical blogs, work email), or "both" '
        "(fits daily and formal).\n"
        'Reply with JSON only: {"review": {"ok": true|false|null, "comment": "...", '
        '"mistake": {"wrong": "...", "right": "...", "rule": "..."} | null}, '
        '"options": [{"text": "...", "note": "...", "register": "chat"|"daily"|"formal"|"both"}]}',
        *instructions,
    ]
    ctx = _context_prefix(req, text, int(settings.get("context", 300)))
    user = f"{ctx}Text to rewrite (do not reply to it, only rewrite it):\n<text>\n{text}\n</text>"
    if forced:
        user += f'\nRequired tone for every option: "{forced}".'
    return "\n\n".join(p for p in parts if p), user


def resolve_system(
    preset: str,
    prompt: str,
    prompt_file: str,
    settings: dict[str, Any],
    instructions: list[str] | None = None,
) -> tuple[str, bool]:
    """Returns (system_prompt, expect_json)."""
    if settings.get("system"):
        base, expect_json = str(settings["system"]), preset != "ask"
    elif prompt:
        base, expect_json = prompt, preset != "ask"
    elif prompt_file:
        base, expect_json = Path(prompt_file).expanduser().read_text(encoding="utf-8").strip(), preset != "ask"
    elif preset in PRESETS:
        base, expect_json = PRESETS[preset][1], preset != "ask"
    else:
        base, expect_json = PRESETS["rewrite"][1], True

    parts = [base, *(instructions or [])]
    return "\n\n".join(p for p in parts if p), expect_json


def resolve_settings(base_ai: dict[str, Any], req_settings: dict[str, Any], cli_profile: str = "") -> dict[str, Any]:
    profile = str(req_settings.get("profile") or cli_profile or "")
    merged = ai.profile_settings(base_ai, profile)
    for k, v in req_settings.items():
        if k in AI_KEYS and v is not None:
            merged[k] = v
    if not merged.get("base_url"):
        kind = ai.api_kind(merged)
        merged["base_url"] = ai.DEFAULT_URLS.get(kind) or merged.get("base_url", "")
    return merged


def _call_json(
    call: ai.Transport,
    settings: dict[str, Any],
    system: str,
    user: str,
    max_tokens: int,
) -> tuple[dict[str, Any] | None, str]:
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    raw = call(settings, messages, max_tokens).strip()
    if not raw:
        return None, ""
    try:
        return ai.parse_json(raw), raw
    except ai.AIError:
        retry = [
            {"role": "system", "content": system},
            {"role": "user", "content": user + "\n\nReply with JSON only."},
        ]
        raw2 = call(settings, retry, max_tokens).strip()
        try:
            return ai.parse_json(raw2), raw2
        except ai.AIError:
            return None, raw


def run_request(
    req: dict[str, Any],
    preset: str,
    prompt: str,
    prompt_file: str,
    base_ai: dict[str, Any],
    cli_profile: str = "",
    transport: ai.Transport | None = None,
    cli_instructions: list[str] | None = None,
    cli_instruction_paths: list[str] | None = None,
    base_dir: Path | None = None,
) -> list[dict[str, Any]]:
    text = str(req.get("text") or "").strip()
    if not text:
        return []
    req_settings = req.get("settings") if isinstance(req.get("settings"), dict) else {}
    action = str(req_settings.get("action") or preset or "rewrite")
    settings = resolve_settings(base_ai, req_settings, cli_profile=cli_profile)
    instructions = load_instructions(
        base_ai,
        req_settings,
        cli_instructions=cli_instructions,
        cli_paths=cli_instruction_paths,
        base_dir=base_dir,
    )
    avoid_em_dash = bool(req_settings.get("avoid_em_dash", True))
    max_tokens = int(settings.get("max_tokens") or 800)
    call = transport or ai.default_transport

    # Rich rewrite mode (unless overridden with a custom system prompt)
    is_rich_rewrite = action == "rewrite" and not req_settings.get("system") and not prompt and not prompt_file
    if is_rich_rewrite:
        system, user = _build_rewrite_prompt(req, text, req_settings, instructions)
        data, raw = _call_json(call, settings, system, user, max_tokens)
        if data is not None:
            out: list[dict[str, Any]] = []
            review = data.get("review")
            if isinstance(review, dict):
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
            limit = int(req_settings.get("options") or 3)
            for item in items[:limit]:
                if isinstance(item, dict) and str(item.get("text") or "").strip():
                    reg = str(item.get("register") or item.get("tone") or "").lower()
                    row: dict[str, Any] = {
                        "text": _clean_text(str(item["text"]), avoid_em_dash),
                        "tag": "",
                        "tone": reg if reg in ("chat", "daily", "formal", "both") else "daily",
                    }
                    if item.get("note"):
                        row["note"] = _clean_text(str(item["note"]), avoid_em_dash)
                    out.append(row)
            if out:
                return out
        return [{"text": raw, "tag": "rewrite"}] if raw else []

    system, expect_json = resolve_system(action, prompt, prompt_file, req_settings, instructions=instructions)
    if expect_json:
        user = f"Text to process (do not reply to it):\n<text>\n{text}\n</text>"
        data, raw = _call_json(call, settings, system, user, max_tokens)
        if data is not None:
            rows = data.get("rows") or data.get("options")
            if isinstance(rows, list):
                out = []
                for item in rows:
                    if isinstance(item, dict) and str(item.get("text") or "").strip():
                        row = {"text": _clean_text(str(item["text"]), avoid_em_dash), "tag": action or "llm"}
                        if item.get("note"):
                            row["note"] = _clean_text(str(item["note"]), avoid_em_dash)
                        out.append(row)
                if out:
                    return out
        return [{"text": raw, "tag": action or "llm"}] if raw else []

    messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]
    raw = call(settings, messages, max_tokens).strip()
    return [{"text": raw, "tag": action or "llm"}] if raw else []


def run_details(
    text: str,
    row_doc: dict[str, Any] | None,
    verdict: dict[str, Any] | None,
    req_settings: dict[str, Any],
    base_ai: dict[str, Any],
    cli_profile: str = "",
    transport: ai.Transport | None = None,
) -> list[str]:
    about = str(req_settings.get("about_you") or DEFAULT_ABOUT)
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
    settings = resolve_settings(base_ai, req_settings, cli_profile=cli_profile)
    call = transport or ai.default_transport
    data, _ = _call_json(call, settings, system, f"<text>\n{text}\n</text>", 300)
    if not data or not isinstance(data.get("lines"), list):
        return []
    avoid_em_dash = bool(req_settings.get("avoid_em_dash", True))
    return [_clean_text(str(x), avoid_em_dash) for x in data["lines"] if str(x).strip()][:3]


def serve_text(args: argparse.Namespace, base_ai: dict[str, Any], transport: ai.Transport | None = None) -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    base_dir = args.config.parent if args.config else _default_config_dir()
    rows = run_request(
        {"text": raw},
        args.preset,
        args.prompt,
        args.prompt_file,
        base_ai,
        args.profile,
        transport=transport,
        cli_instructions=args.instructions,
        cli_instruction_paths=args.instruction_paths,
        base_dir=base_dir,
    )
    for row in rows:
        if "text" in row:
            print(row["text"], flush=True)
    return 0


def serve_jsonl(args: argparse.Namespace, base_ai: dict[str, Any], transport: ai.Transport | None = None) -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    req = json.loads(raw)
    base_dir = args.config.parent if args.config else _default_config_dir()
    rows = run_request(
        req,
        args.preset,
        args.prompt,
        args.prompt_file,
        base_ai,
        args.profile,
        transport=transport,
        cli_instructions=args.instructions,
        cli_instruction_paths=args.instruction_paths,
        base_dir=base_dir,
    )
    for row in rows:
        print(json.dumps(row, ensure_ascii=False), flush=True)
    return 0


def serve_jsonrpc(args: argparse.Namespace, base_ai: dict[str, Any], transport: ai.Transport | None = None) -> int:
    def send(obj: dict[str, Any]) -> None:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

    base_dir = args.config.parent if args.config else _default_config_dir()
    init_settings: dict[str, Any] = {}
    sessions: dict[str, dict[str, Any]] = {}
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
            action = str(init_settings.get("action") or args.preset or "rewrite")
            title = PRESETS.get(action, (action.title(), ""))[0]
            result: dict[str, Any] = {"title": title}
            if action == "rewrite":
                result["verb"] = "Rewrite"
                result["judges"] = True
            send({"jsonrpc": "2.0", "id": mid, "result": result})
        elif method == "altype/open":
            merged_req = dict(params)
            merged_settings = {**init_settings, **(params.get("settings") or {})}
            merged_req["settings"] = merged_settings
            try:
                rows = run_request(
                    merged_req,
                    args.preset,
                    args.prompt,
                    args.prompt_file,
                    base_ai,
                    args.profile,
                    transport=transport,
                    cli_instructions=args.instructions,
                    cli_instruction_paths=args.instruction_paths,
                    base_dir=base_dir,
                )
                sid = str(params.get("session") or "")
                verdict = next((r["verdict"] for r in rows if "verdict" in r), None)
                sessions[sid] = {
                    "text": str(params.get("text") or ""),
                    "verdict": verdict,
                    "settings": merged_settings,
                }
                if len(sessions) > 32:
                    sessions.pop(next(iter(sessions)))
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
                        ctx["settings"],
                        base_ai,
                        cli_profile=args.profile,
                        transport=transport,
                    )
                    send({"jsonrpc": "2.0", "id": mid, "result": {"lines": lines}})
                except Exception as e:
                    send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}})
        elif method == "shutdown":
            break
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="altype-llm", description="LLM command plugin for Altype")
    p.add_argument("preset", nargs="?", default="", help=f"preset name ({', '.join(PRESETS)})")
    p.add_argument("--jsonl", action="store_true", help="run in one-shot JSON Lines mode instead of JSON-RPC 2.0")
    p.add_argument("--text", action="store_true", help="read plain text from stdin and print candidate text lines")
    p.add_argument("--profile", default="", help="AI profile name from llm.yaml")
    p.add_argument("--config", type=Path, default=None, help="path to llm.yaml")
    p.add_argument("--prompt", default="", help="inline system prompt override")
    p.add_argument("--prompt-file", default="", help="path to a markdown/text system prompt file")
    p.add_argument("--instruction", dest="instructions", action="append", default=[], help="instruction name or file")
    p.add_argument("--instruction-path", dest="instruction_paths", action="append", default=[], help="folder of instruction files")
    return p


def main(argv: list[str] | None = None, transport: ai.Transport | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_ai = load_ai_config(args.config)
    if args.text:
        return serve_text(args, base_ai, transport=transport)
    if args.jsonl:
        return serve_jsonl(args, base_ai, transport=transport)
    return serve_jsonrpc(args, base_ai, transport=transport)


if __name__ == "__main__":
    raise SystemExit(main())
