---
name: altype-plugin
description: Write, test, and install an Altype plugin (a command that turns the text at the cursor into rows to pick). Use when the user asks to add a tool, script, dictionary, web service, or LLM to Altype.
---

# Writing an Altype plugin (guide for AI agents)

This guide is for an AI coding agent writing a plugin with a human. You do not
need to read Altype's source code. The full reference is
[command-plugins.org](command-plugins.org); this page is the workflow.

An Altype plugin is a command. Altype gives it the text at the cursor, the
command prints rows, and the user picks one to replace their text.

## 1. Ask the human

- What should the plugin do with the text? Get one example input and the
  output they want.
- Does it send text off the machine (a web API, an LLM)? If yes, tell them,
  and ask where it must never run (such as a password manager or work chat).
- Which key should open it? Check `triggers:` in `~/.config/altype/config.yaml`
  for keys already in use. Without a key, it is still in the menu.

## 2. Pick a protocol and a scope

| You need                                       | Use                                   |
|------------------------------------------------|---------------------------------------|
| A shell one-liner, one result                  | `pipe:` (protocol `text`)             |
| A few results, one per output line             | `protocol: lines`                     |
| Notes, info rows, partial replace, `apply: after \| insert`, a verdict | `protocol: jsonl` (a script) |
| Slow startup, `→` details, inline prompts (`altype/input` / `altype/submit`), or follow-up `action` rows | `protocol: jsonrpc` (a server) |

| The text the plugin gets           | `scope:`    |
|------------------------------------|-------------|
| The selection, else the sentence   | `auto`      |
| The last sentence                  | `sentence`  |
| The whole last line, as typed (use it if `?`, `!`, or `...` mean something to your plugin) | `line` |
| The last word                      | `word`      |

A pick replaces all the text the plugin got. To change only a few words, a
`jsonl` or `jsonrpc` row gives `"replace": [start, end]`, in characters of
`text` (Unicode code points, as Python counts them).

## 3. Write it

Put the script in a folder the human agrees to, such as
`~/.config/altype/scripts/`, and make it executable. A minimal `jsonl` plugin:

```python
#!/usr/bin/env python3
import json, sys

req = json.load(sys.stdin)            # one JSON object: text, scope, settings, ...
text = req["text"]
for word in ("glad", "pleased"):
    print(json.dumps({"text": word, "note": "synonym"}), flush=True)   # one row per line
```

Rules that catch most first attempts:

- Flush after each row, so rows appear while the plugin works.
- `jsonl`: print only JSON lines on stdout. Send logs and errors to stderr.
- On failure, print one clear line to stderr and exit non-zero. Altype shows
  that line (for a Python traceback, the exception line).
- `text` and `lines` plugins get the text with a final newline.
- Put your own options under `settings:` in the config. A top-level key that
  Altype does not know fails `altype check`.
- Keep it fast. The default `timeout` is 15 seconds.

## 4. Add it to the config

```yaml
triggers:
  synonyms: [Alt+s]          # optional

plugins:
  synonyms:
    title: Synonyms
    verb: Synonyms for       # header: Synonyms for "happy"
    command: ~/.config/altype/scripts/synonyms.py
    scope: word
    settings:
      limit: 5
```

For a plugin that sends text out, add a rule so it never runs in private apps:

```yaml
rules:
  private:
    when: {app: "keepassxc|bitwarden"}
    never_send: true
```

## 5. Test it, then show the human

Altype rereads `config.yaml` the next time a list opens. New trigger keys
need `altype reload`.

```sh
altype check                                         # must print OK
altype try "I am happy" -p synonyms                  # the list
altype try "I am happy" -p synonyms --pick 1         # the edit, and the text after it
altype try "x" -p synonyms --selection "so happy"    # with selected text
altype try "Done. " -p synonyms --composing "我今天"  # while Rime is composing
altype try "I am happy" -p synonyms --more 1         # press → on row 1 (jsonrpc details)
altype try "I am happy" -p synonyms --dry-run        # run nothing; show what the plugin would get
```

Check each of these before you say it works:

1. `altype check` prints OK.
2. `--pick 1` prints the `text after:` the human expects.
3. Odd input (a word it does not know, a very long line) gives an info row,
   not a crash. Empty input shows "No text here" unless you set
   `needs_text: false`.
4. If it sends text out, `--dry-run` shows exactly what it would send. Show
   that to the human.

Then tell the human the key to press, or to open the menu and pick the
plugin's title.

## A complete example

[example/plugins/netspeak](../example/plugins/netspeak/) is a `jsonl` plugin in
one Python file with no dependencies. It uses `scope: line`, `replace`,
`note`, info rows, `settings`, and a web service, and its README covers setup
and privacy.
