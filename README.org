#+title: Altype

Altype is an inline text helper. Press a key wherever you type, and it sends
your text to a tool you already use (an LLM, a CLI agent, Emacs, a dictionary,
or a shell script). The results show up in a small window at your cursor, and
the one you pick replaces your text.

[[file:docs/demo.gif]]

Above: =Alt+/= in a text editor, a chat in Firefox, and Emacs in a terminal.
Pick a plugin, then pick an option to replace your text in place.

*Platform:* Linux, with fcitx5 (IBus support is experimental). Altype does not
run on macOS or Windows yet.

*Keeps your input method:* Altype adds itself to fcitx5 as a module. Rime,
Mozc, Hangul, or a plain keyboard keep working as before, with the same keys.
Only =Alt+/= is new, and =make uninstall= removes Altype again.

*Privacy:* Altype sends nothing while you type. Only when you press a trigger
key does it read the text at your cursor, and only the plugin you picked gets it.

See [[#quick-start][Quick start]] to get started, or
[[#how-it-works][How it works]] for a closer look. Enjoy!

* Quick start
:PROPERTIES:
:CUSTOM_ID: quick-start
:END:

*Using a coding agent?* Give it this line, and it installs and sets up Altype
with you:

#+begin_example
Read https://github.com/Cycatz/altype/blob/main/docs/agent-setup.md and set up Altype for me.
#+end_example

Or do it by hand, below. Altype supports *fcitx5* out of the box. If your
desktop uses *IBus* (such as GNOME), see
[[#input-method-engine-setup][Input method engine setup]]
first.

** 1. Install Altype
:PROPERTIES:
:CUSTOM_ID: 1-install-altype
:END:

#+begin_src sh
git clone https://github.com/Cycatz/altype.git && cd altype && make install
#+end_src

=make install= first checks for the build dependencies (fcitx5 dev files,
=cmake=, a C++ compiler, Python, =uv=, Rust, and a few more). If some are
missing, it shows the exact commands for your distro (Debian, Ubuntu, Fedora,
or Arch) and asks before it runs them. Then it installs the =altype= command,
starts its user service, builds the fcitx5 module, and reloads fcitx5.

If fcitx5 is not running yet, enable it first (see
[[file:docs/input-method-setup.org][docs/input-method-setup.org]]). To install the
dependencies yourself, or for another distro, see
[[file:docs/manual-install.org][docs/manual-install.org]]. =make update= pulls
the latest code and reinstalls (check the version with =altype --version=).
=make uninstall= removes everything again, but keeps your config.

** 2. Try it with a local command

Add a local plugin under =plugins:= in =~/.config/altype/config.yaml= (Altype
rereads the file when it changes):

#+begin_src yaml
  upper:
    title: UPPERCASE
    pipe: "tr a-z A-Z"
#+end_src

Test it in the terminal with =altype try "hello there" -p upper=. Then type a
sentence in any app, press =Alt+/=, and pick *UPPERCASE*. If your text
changes in place, fcitx5, the daemon, and the module all work.

** 3. Set up and try the LLM

Create =~/.config/altype/plugins/altype-llm/config.yaml= for =altype-llm=
(OpenAI, Anthropic, Gemini, or any OpenAI-compatible server):

#+begin_src yaml
api: anthropic                       # openai | anthropic | gemini
model: claude-haiku-4-5
api_key_file: ~/.config/altype/key   # or ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY
#+end_src

Check your config and test from the terminal without fcitx5:

#+begin_src sh
altype check
altype try "i cant sleep tonight, maybe i drink too much coffee" -p rewrite
#+end_src

Then press =Alt+/= after a sentence in any app and pick *Rewrite*. If nothing
happens, run =systemctl --user status altype= and =fcitx5-diagnose=.

* How it works
:PROPERTIES:
:CUSTOM_ID: how-it-works
:END:

*How?* Input method engines! (An input method engine composes the keyboard
letters you type into CJK characters.) Most apps already share the text around
your cursor with the input method. Altype runs in the same place, so it can read
and change that text without accessibility access or clipboard tricks. You never
have to copy and paste into another window: it opens right at your cursor and
swaps in the result you pick.

*One new key, and the rest works like your input method.* Press =Alt+/=, and a
candidate window opens at your cursor. Select a candidate the way you always
do, with its selection key or the arrow keys and Enter. Altype commits it in
place of your text.

- If you type with an input method engine (such as [[https://rime.im/][Rime]] for Chinese, [[https://github.com/google/mozc][Mozc]] for
  Japanese, or [[https://github.com/libhangul/libhangul][Hangul]] for Korean), it is the same candidate window, with the
  same selection keys. It also works while you are still composing.
- If you don't, a small pop-up window opens at your cursor with the results.
  Pick one, and Altype replaces your text inline. No copy and paste.

For example, I press =Alt+/=, pick *Rewrite* to ask an AI to check my text and
suggest a few options, and pick one to replace the text I just typed. (That is
why it is called Altype.)

*Ready to use, and you can change all of it.* It comes with =Alt+/= (plugin
menu) and a built-in LLM client (=altype-llm=). You can bind direct shortcuts
for favorite plugins, and swap in your own tools and rules for each app.

With everything going through one place, you can also keep your history
together and even build things like a personal writing coach.

* Example Config

One short =~/.config/altype/config.yaml= turns any program into an inline
plugin, and adapts automatically to the app you are typing in:

#+begin_src yaml
triggers:
  menu: [Alt+slash]
  # rewrite: [Alt+period]    # optional direct shortcut

plugins:
  # 1. Built-in LLM runner (OpenAI, Anthropic, Gemini)
  rewrite:
    command: altype-llm
    protocol: jsonrpc
    settings:
      preset: rewrite

  # 2. Reuse a plugin with `use:` (deep-merges `settings:`)
  fix:
    use: rewrite
    settings:
      preset: fix

  # 3. Call an AI coding agent CLI directly
  claude-polish:
    title: Claude polish
    command: claude
    args: [-p, "Fix grammar and make this concise. Return only the revised text."]
    protocol: text
    timeout: 30

  # 4. Your own script: common phrases from NetSpeak (example/plugins/netspeak)
  netspeak:
    title: NetSpeak phrases
    command: netspeak
    args: [--altype]
    scope: line                     # "I love the sandy ?" -> "the sandy beach"
    timeout: 20

  # 5. Any shell one-liner (or offline StarDict dictionary)
  upper:
    title: UPPERCASE
    pipe: "tr a-z A-Z"
    scope: word
  dictionary: dictionary.yaml       # offline StarDict lookup, settings in its own file
  menu: {}                          # built-in menu, no settings

# Context-aware rules: same hotkey, different behavior per app
rules:
  passwords:
    when: {app: "keepassxc|bitwarden|1password"}
    never_send: true
  coding-agents:
    when: {program: "^(claude|codex|opencode|hermes)$"}
    clipboard: true                 # terminals hide the text around the cursor: read copied text
  work-email:
    when: {app: "thunderbird|mutt"}
    plugins:
      rewrite:
        settings:
          tone: formal
  git-commit:
    when: {program: "^(n?vim|hx)$", args: COMMIT_EDITMSG}
    plugins:
      rewrite:
        settings:
          system:
            append: "Write concise imperative commit messages."
#+end_src

Altype handles reading text from the app, finding the sentence or word, masking
secrets, enforcing =never_send=, streaming rows, and applying the edit. Your
plugin just turns input text into output rows.

See [[file:docs/config-schema.org][docs/config-schema.org]] for every config
option and [[file:docs/command-plugins.org][docs/command-plugins.org]] for
the command, pipe, JSONL, JSON-RPC 2.0, and self-contained Emacs =gptel= specs.
To write a plugin with a coding agent, point it at
[[file:docs/agent-plugins.md][docs/agent-plugins.md]].

* Input method engine setup
:PROPERTIES:
:CUSTOM_ID: input-method-engine-setup
:END:

Altype plugs into *fcitx5*; your plain keyboard layout is enough, no specific
input method needed. IBus support (such as on GNOME) is experimental. To turn on fcitx5 for
your desktop, switch to Altype's fcitx5 theme, or try IBus, see
[[file:docs/input-method-setup.org][docs/input-method-setup.org]].

* Privacy

- *Nothing leaves while you type.* Altype is not a keylogger. It reads text
  only when you press a trigger key. Then the plugin you picked gets the
  current sentence, word, or selection. JSON plugins (such as =altype-llm=)
  also get the text before the cursor that the app shares, and the window's
  app and title. Local plugins (such as =tr= or a dictionary) send nothing over
  the network.
- *Password fields:* with fcitx5, Altype stays off in fields the app marks
  as a password or as private. Its keys go to the app, and it keeps no copy
  of what you type there.
- =never_send: true= in =rules:= blocks all plugins and history in matching
  apps (such as password managers).
- *Secret masking:* known API keys and secret-looking tokens (gitleaks rules)
  are masked before text leaves Altype or enters history.
- =altype try ... --dry-run= shows what would leave without sending anything.
  It runs no command plugin, and shows the input each one would get.
- =history:= is off by default (mode 600 JSONL when enabled; never recorded in
  =never_send= apps). The daemon log never records your text.

* Documentation

- [[file:docs/config-schema.org][docs/config-schema.org]]: full =config.yaml=
  and =rules:= schema (auto-generated from code).
- [[file:docs/command-plugins.org][docs/command-plugins.org]]: =command:=,
  =pipe:=, JSONL, JSON-RPC 2.0, =use:=, =altype-llm=, and Emacs =gptel= guide.
- [[file:plugins/altype-llm/README.org][plugins/altype-llm/README.org]]:
  standalone =altype-llm= config, built-in presets, custom presets, and switches.
- [[file:docs/how-it-works.org][docs/how-it-works.org]]: architecture, Wayland
  input handling, window detection, and Python plugin API.
- [[file:docs/agent-setup.md][docs/agent-setup.md]]: step-by-step setup guide
  for AI coding agents.
- [[file:docs/agent-plugins.md][docs/agent-plugins.md]]: how an AI coding agent
  writes and tests a plugin with you.
- [[file:CHANGELOG.org][CHANGELOG.org]]: what changed in each version, and how to
  upgrade.
- [[file:example/][example/]]: annotated sample configs, and
  [[file:example/plugins/netspeak/][a NetSpeak phrase plugin]].

* Disclaimer

Altype is still early, so config keys and plugin interfaces can change. Put
password managers under =rules:= with =never_send: true=.

* Motivation

I use polishing, translation, and similar tools a lot, sometimes with AI, but
it gets troublesome to copy, paste, and open multiple apps every time. As an
input method engine user, I am already used to composing characters and picking
from a candidate list. The system already gives input method engines the access
and control they need, so it felt like a natural place to turn into a frontend.

* License

MIT. See [[file:LICENSE][LICENSE]].
