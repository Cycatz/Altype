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

from altype.model import Action, Item, Status
from altype.plugin import Plugin
from altype.session import PluginSession


class Menu(Plugin):
    name = "menu"
    title = "Menu"
    needs_text = False

    def open(self, s: PluginSession) -> None:
        openers = s.openers()
        if not openers:
            s.add(Status("No text here: type a sentence, or select some first"))
            return
        s.data["openers"] = openers
        s.set_input("Menu: ", live=True)
        self._show(s, "")

    def change(self, s: PluginSession, text: str) -> None:
        self._show(s, text)

    def _show(self, s: PluginSession, query: str) -> None:
        s.remove(*[i for i in s.items if i.plugin == self.name])
        openers: list[tuple[str, str]] = s.data.get("openers") or []
        parts = query.lower().split()
        matched = [
            (name, title)
            for name, title in openers
            if all(part in f"{name} {title}".lower() for part in parts)
        ]
        if not matched:
            s.add(Status(f"No match for {query.strip()!r}"))
            return
        s.add(*(Action(title, "open", group="new", data={"plugin": name}) for name, title in matched))

    def action(self, s: PluginSession, item: Item) -> None:
        if isinstance(item, Action) and item.action == "open":
            s.switch(str(item.data["plugin"]))
