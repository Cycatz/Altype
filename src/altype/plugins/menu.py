"""The menu plugin: a list of the other plugins' lists, for the same text.

    open:
      menu: [Alt+m]
    plugins:
      menu: {}

Picking a row opens that plugin's list in place, about the text the menu
was opened for. Plugins that open no list (such as instructions) are left
out, and so are plugins whose when: does not match here.
"""

from __future__ import annotations

from altype import rules
from altype.model import Action, Item, Status
from altype.plugin import Plugin
from altype.session import PluginSession

DEFAULT_PROMPT = "Altype Menu: "
SETTINGS = ("prompt",)


class Menu(Plugin):
    name = "menu"
    title = "Menu"
    needs_text = False

    def check(self) -> list[str]:
        problems = [
            f"unknown setting {k!r}{rules.did_you_mean(k, SETTINGS)}"
            for k in self.settings
            if k not in SETTINGS
        ]
        prompt = self.settings.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            problems.append("prompt: must be text, like 'Altype Menu: '")
        return problems

    def open(self, s: PluginSession) -> None:
        openers = s.opener_info()
        if not openers:
            s.add(Status("No text here: type a sentence, or select some first"))
            return
        s.data["openers"] = openers
        prompt = self.settings.get("prompt")
        s.set_input(prompt if isinstance(prompt, str) else DEFAULT_PROMPT, live=True)
        self._show(s, "")

    def change(self, s: PluginSession, text: str) -> None:
        self._show(s, text)

    def _show(self, s: PluginSession, query: str) -> None:
        s.remove(*[i for i in s.items if i.plugin == self.name])
        openers: list[tuple[str, str, str]] = s.data.get("openers") or []
        parts = query.lower().split()
        matched = [
            (name, title, desc)
            for name, title, desc in openers
            if all(part in f"{name} {title} {desc}".lower() for part in parts)
        ]
        if not matched:
            s.add(Status(f"No match for {query.strip()!r}"))
            return
        s.add(*(Action(title, "open", note=desc, group="new", data={"plugin": name}) for name, title, desc in matched))

    def action(self, s: PluginSession, item: Item) -> None:
        if isinstance(item, Action) and item.action == "open":
            s.switch(str(item.data["plugin"]))
