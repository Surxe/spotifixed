"""The tray menu without the bus: its entries, their labels, and what each one sends."""

from __future__ import annotations

from spotifixed.config import load_settings
from spotifixed.tray.main import (
    NEXT,
    OPEN_LOGS,
    OPEN_PLAYER,
    OVERLAY,
    PAUSE,
    PLAY,
    QUIT,
    VOLUME_DOWN,
    VOLUME_UP,
    TrayApp,
)
from spotifixed.tray.menu import Menu, MenuItem


class Daemon:
    def __init__(self, **documents):
        self.documents = documents
        self.sent: list[tuple[str, dict]] = []

    def fetch(self, path: str):
        return self.documents.get(path.rsplit("/", 1)[1])

    def send(self, path: str, body: dict) -> None:
        self.sent.append((path, body))


def app(daemon: Daemon, tmp_path, **env):
    opened: list[str] = []
    quit: list[bool] = []
    settings = load_settings(
        environ={"SPOTIFIXED_LOG_DIR": str(tmp_path / "logs"), "SPOTIFIXED_PORT": "9100", **env}
    )
    made = TrayApp(
        settings,
        send=daemon.send,
        fetch=daemon.fetch,
        open_uri=opened.append,
        quit=lambda: quit.append(True),
    )
    return made, opened, quit


def number(menu: Menu, label: str) -> int:
    return next(n for n, item in enumerate(menu.items, start=1) if item.label == label)


def test_each_entry_does_what_it_says(tmp_path):
    daemon = Daemon(state={"paused": False}, overlay={"enabled": True, "managed": True})
    tray, opened, quit = app(daemon, tmp_path, SPOTIFIXED_SHORTCUT_VOLUME_STEP="4")
    menu = tray.menu
    assert menu.refresh() is True  # labelled from the daemon as it opens
    for label in (PAUSE, NEXT, VOLUME_UP, VOLUME_DOWN, OVERLAY):
        menu.click(number(menu, label))
    assert daemon.sent == [
        ("/api/v1/player/toggle", {}),
        ("/api/v1/player/next", {}),
        ("/api/v1/player/volume", {"delta": 4}),
        ("/api/v1/player/volume", {"delta": -4}),
        ("/api/v1/overlay/enabled", {"enabled": False}),
    ]
    menu.click(number(menu, OPEN_PLAYER))
    menu.click(number(menu, OPEN_LOGS))
    assert opened == ["http://127.0.0.1:9100/", (tmp_path / "logs").as_uri()]
    assert (tmp_path / "logs").is_dir()  # made, so there is a folder to open
    menu.click(number(menu, QUIT))
    assert quit == [True]


def test_labels_follow_what_is_playing_and_the_overlay_switch(tmp_path):
    daemon = Daemon(state={"paused": True}, overlay={"enabled": False, "managed": True})
    tray, _opened, _quit = app(daemon, tmp_path)
    tray.menu.refresh()
    overlay = tray.menu.items[number(tray.menu, OVERLAY) - 1]
    assert number(tray.menu, PLAY) and overlay.visible and overlay.checked is False
    assert overlay.properties()["toggle-state"] == 0
    tray.menu.click(number(tray.menu, OVERLAY))
    assert daemon.sent == [("/api/v1/overlay/enabled", {"enabled": True})]
    assert tray.menu.refresh() is False  # nothing changed: no new revision


def test_with_no_daemon_answering_the_player_entries_do_nothing(tmp_path):
    daemon = Daemon()
    tray, _opened, _quit = app(daemon, tmp_path)
    tray.menu.refresh()
    for label in (PLAY, NEXT, VOLUME_UP, VOLUME_DOWN, OVERLAY):
        tray.menu.click(number(tray.menu, label))
    assert daemon.sent == []


def test_menu_properties_are_dbusmenu_shaped():
    menu = Menu([MenuItem("A"), MenuItem(separator=True), MenuItem("B", checked=True)])
    assert menu.properties(0) == {"children-display": "submenu"}
    assert menu.properties(1) == {"label": "A", "enabled": True, "visible": True}
    assert menu.properties(2) == {"type": "separator", "visible": True}
    assert menu.properties(3)["toggle-type"] == "checkmark"
    assert menu.properties(3)["toggle-state"] == 1
    assert menu.properties(4) == {}
    menu.click(4)  # no such item: nothing happens
