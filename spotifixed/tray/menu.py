"""The tray menu as plain data: its items, their properties, and what a click does.

Kept apart from :mod:`spotifixed.tray.sni`, which sends it over D-Bus, so that it can be
built and tested without the GObject bindings. Item properties are those of the
``com.canonical.dbusmenu`` format; item 0 is the menu itself, the others are numbered
from 1 in order.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field


@dataclass
class MenuItem:
    """One line of the menu. ``checked`` None is a plain item, True or False a checkbox."""

    label: str = ""
    on_click: Callable[[], None] | None = None
    separator: bool = False
    checked: bool | None = None
    enabled: bool = True
    visible: bool = True

    def properties(self) -> dict[str, str | bool | int]:
        if self.separator:
            return {"type": "separator", "visible": self.visible}
        props: dict[str, str | bool | int] = {
            "label": self.label,
            "enabled": self.enabled,
            "visible": self.visible,
        }
        if self.checked is not None:
            props["toggle-type"] = "checkmark"
            props["toggle-state"] = 1 if self.checked else 0
        return props


def separator() -> MenuItem:
    return MenuItem(separator=True)


@dataclass
class Menu:
    """A flat menu. ``before_show`` may change the items; it runs each time the menu opens."""

    items: Sequence[MenuItem]
    before_show: Callable[[], None] = lambda: None
    revision: int = field(default=1, init=False)

    def properties(self, number: int) -> dict[str, str | bool | int]:
        if number == 0:
            return {"children-display": "submenu"}
        if 1 <= number <= len(self.items):
            return self.items[number - 1].properties()
        return {}

    def refresh(self) -> bool:
        """Run ``before_show``; True (with a new revision) when any item changed."""
        before = [item.properties() for item in self.items]
        self.before_show()
        if [item.properties() for item in self.items] == before:
            return False
        self.revision += 1
        return True

    def click(self, number: int) -> None:
        if 1 <= number <= len(self.items):
            item = self.items[number - 1]
            if item.on_click is not None and item.enabled and item.visible:
                item.on_click()
