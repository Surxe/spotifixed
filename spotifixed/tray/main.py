"""Wiring for the ``tray`` command: the tray icon's menu, and what each entry asks the daemon.

:class:`TrayApp` is the menu and its actions with no GObject in it, so it can be tested
in the test process; :func:`run` puts it on the session bus. Like the shortcuts, the
tray is a pure API client: everything it does is a request to the daemon, sent on a
worker thread one at a time so the GLib main loop never waits on HTTP. The one
exception is the moment the menu opens, when it asks the daemon whether music is
playing and whether the overlay is on, with a short timeout, to label the entries.

Choosing Quit ends the tray with :data:`QUIT_STATUS`, which is how ``start`` knows to
stop everything else (see :mod:`spotifixed.launch`). Stopped by a signal, it ends with 0.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ..config import Settings
from ..errors import HttpError, PlaylistPlayerError
from ..http import HttpClient
from .menu import Menu, MenuItem, separator

API = "/api/v1"
QUIT_STATUS = 3
ICON = Path(__file__).resolve().parent.parent / "server" / "static" / "icon.svg"
TITLE = "Spotifixed"

# Labels, as the person using spotifixed reads them. The overlay switch has the page's name.
OPEN_PLAYER = "Open player"
PLAY = "Play"
PAUSE = "Pause"
NEXT = "Next song"
VOLUME_UP = "Volume up"
VOLUME_DOWN = "Volume down"
OVERLAY = "Show lyrics on top of other windows"
OPEN_LOGS = "Open log folder"
QUIT = "Quit Spotifixed"

_STATE_TIMEOUT_S = 0.5  # the menu waits for this before it opens


class TrayApp:
    """The menu and its actions.

    ``send(path, body)`` posts to the daemon and returns at once; ``fetch(path)`` gets a
    document from it, or None when it does not answer. ``open_uri`` shows a URL or
    folder with the desktop's default application, and ``quit`` ends the tray.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        send: Callable[[str, dict[str, Any]], None],
        fetch: Callable[[str], dict[str, Any] | None],
        open_uri: Callable[[str], None],
        quit: Callable[[], None],
    ) -> None:
        self._page = f"{settings.base_url}/"
        self._log_dir = settings.log_dir
        self._step = max(1, min(100, settings.shortcut_volume_step))
        self._send = send
        self._fetch = fetch
        self._open_uri = open_uri
        self._toggle = MenuItem(PLAY, self.play_pause)
        self._next = MenuItem(NEXT, lambda: send(f"{API}/player/next", {}))
        self._up = MenuItem(VOLUME_UP, lambda: self.volume(1))
        self._down = MenuItem(VOLUME_DOWN, lambda: self.volume(-1))
        self._overlay = MenuItem(OVERLAY, self._switch_overlay, checked=True, visible=False)
        self.menu = Menu(
            [
                MenuItem(OPEN_PLAYER, self.open_page),
                separator(),
                self._toggle,
                self._next,
                self._up,
                self._down,
                separator(),
                self._overlay,
                separator(),
                MenuItem(OPEN_LOGS, self.open_logs),
                MenuItem(QUIT, quit),
            ],
            before_show=self.refresh,
        )

    def open_page(self) -> None:
        self._open_uri(self._page)

    def open_logs(self) -> None:
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._open_uri(self._log_dir.as_uri())

    def play_pause(self) -> None:
        self._send(f"{API}/player/toggle", {})

    def volume(self, steps: int) -> None:
        self._send(f"{API}/player/volume", {"delta": steps * self._step})

    def _switch_overlay(self) -> None:
        self._send(f"{API}/overlay/enabled", {"enabled": not self._overlay.checked})

    def refresh(self) -> None:
        """Label the entries from what the daemon says now; called as the menu opens."""
        state = self._fetch(f"{API}/state")
        answering = state is not None
        self._toggle.label = PAUSE if state and not state.get("paused", True) else PLAY
        for item in (self._toggle, self._next, self._up, self._down):
            item.enabled = answering
        overlay = self._fetch(f"{API}/overlay") if answering else None
        # Only offered when something follows the switch; under `start --no-overlay`
        # switching it would do nothing.
        self._overlay.visible = bool(overlay and overlay.get("managed"))
        self._overlay.checked = bool(overlay and overlay.get("enabled"))


def _http(
    settings: Settings,
) -> tuple[
    Callable[[str, dict[str, Any]], None],
    Callable[[str], dict[str, Any] | None],
    Callable[[], None],
]:
    """``send`` and ``fetch`` for :class:`TrayApp` against the daemon, and a way to stop them."""
    client = HttpClient(timeout=5.0, retries=1)  # one attempt: a late change is a wrong one
    sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tray")

    def post(path: str, body: dict[str, Any]) -> None:
        try:
            client.post_json(settings.base_url + path, body)
        except HttpError as exc:
            reason = "spotifixed is not running" if exc.status is None else exc.detail or exc
            print(f"spotifixed: the tray's {path} did nothing: {reason}", file=sys.stderr,
                  flush=True)  # fmt: skip
        except Exception as exc:  # on a worker thread nothing else would ever show it
            print(f"spotifixed: a tray action failed: {exc!r}", file=sys.stderr, flush=True)

    def send(path: str, body: dict[str, Any]) -> None:
        sender.submit(post, path, body)

    def fetch(path: str) -> dict[str, Any] | None:
        try:
            found = client.get_json(settings.base_url + path, timeout=_STATE_TIMEOUT_S)
        except HttpError:
            return None
        return found if isinstance(found, dict) else None

    def stop() -> None:
        sender.shutdown(wait=True, cancel_futures=True)

    return send, fetch, stop


def run(settings: Settings) -> int:
    """Show the tray icon until Quit is chosen (:data:`QUIT_STATUS`) or a signal stops it (0)."""
    try:
        from .sni import TrayError
        from .sni import run as hold
    except (ImportError, ValueError) as exc:
        raise PlaylistPlayerError(f"the GObject bindings are not available: {exc}") from exc

    send, fetch, stop = _http(settings)
    try:
        quit_chosen = hold(
            lambda quit, open_uri: TrayApp(
                settings, send=send, fetch=fetch, open_uri=open_uri, quit=quit
            ),
            title=TITLE,
            icon=ICON,
        )
    except TrayError as exc:
        raise PlaylistPlayerError(f"the tray icon is not available: {exc}") from exc
    finally:
        stop()
    return QUIT_STATUS if quit_chosen else 0


def notify(summary: str, body: str) -> int:
    """Show one desktop notification; for ``start`` to say why it stopped, with no window."""
    try:
        from .sni import notify as show
    except (ImportError, ValueError) as exc:
        raise PlaylistPlayerError(f"the GObject bindings are not available: {exc}") from exc
    show(TITLE, summary, body, icon=ICON)
    return 0
