"""Wiring for the ``start`` command: the daemon, the overlay and the page as one thing.

The daemon runs in this process, exactly as ``serve`` runs it. The overlay is a child
process: it has to load its layer-shell library before anything else is imported and it
owns a GTK main loop, so it cannot share this one. It is started once the daemon is
listening and stopped when the daemon stops, which makes one terminal hold the whole
application: Ctrl-C there, or closing it, ends all of it. In between it follows the
overlay switch on the page: switched off, the overlay process is stopped altogether, and
switched on, it is started again.

The keyboard shortcuts are a second child, for the same reason (a GLib main loop of
their own). They have no switch: they run for as long as the daemon does, whenever a
shortcut is set. When the desktop cannot hold them, that child says why and ends, and
the rest carries on.

With ``tray`` there is no terminal to hold it all. The tray icon is a third child, and
choosing Quit in its menu ends that child with :data:`~spotifixed.tray.main.QUIT_STATUS`,
which stops the daemon (and so everything else) just as Ctrl-C would. Everything the
process and its children print goes to a new file in the log directory instead, and
when spotifixed cannot start, or the tray icon stops by itself, a desktop notification
says so, since there is no window to read the reason in.
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections.abc import Callable, Sequence
from pathlib import Path

from .config import Settings
from .errors import PlaylistPlayerError
from .server.app import Daemon
from .server.app import run as serve
from .server.overlay_config import OverlayConfig
from .shortcut_settings import from_settings as shortcuts_from
from .tray.main import QUIT_STATUS

# How long a stopping overlay gets before it is killed.
_STOP_TIMEOUT_S = 3.0
# How many of start's own log files are kept, the newest.
LOGS_KEPT = 10
# Where the overlay's problem sentence on the page sends the reader for the reason.
_WINDOW_SAYS_WHY = "the spotifixed window says why"
_LOG_SAYS_WHY = "Open log folder in the Spotifixed tray icon's menu to see why"


def child_command(command: str, settings_argv: Sequence[str]) -> list[str]:
    """``command`` as a command line, on this interpreter and with these settings flags."""
    return [sys.executable, "-m", "spotifixed", command, *settings_argv]


def overlay_command(settings_argv: Sequence[str]) -> list[str]:
    """The overlay as a command line, on this interpreter and with these settings flags."""
    return child_command("overlay", settings_argv)


def child_environment() -> dict[str, str]:
    """The environment for a child: this one, with no more to import than this process."""
    env = dict(os.environ)
    if sys.flags.no_user_site:
        env["PYTHONNOUSERSITE"] = "1"
    return env


class Overlay:
    """The overlay as a child process that follows the daemon's on/off switch.

    It runs while the switch is on, for as long as the daemon runs. Switched off, the
    process is stopped, not hidden, so nothing of the overlay is left running; switched on
    again, a new one is started. An overlay that cannot start, or that ends by itself, is
    reported (on the terminal and on the page) and left alone until it is switched off
    and on again: the daemon and the page are worth having without it.
    """

    def __init__(
        self,
        command: Sequence[str],
        config: OverlayConfig,
        stopping: threading.Event,
        *,
        says_why: str = _WINDOW_SAYS_WHY,
    ) -> None:
        self._command = list(command)
        self._config = config
        self._stopping = stopping
        self._says_why = says_why
        # One start or stop at a time; reentrant because a report wakes the listener.
        self._acting = threading.RLock()
        self._following = False  # the switch position last acted on
        self._process: subprocess.Popen[bytes] | None = None
        self._unsubscribe: Callable[[], None] | None = None

    def follow(self) -> None:
        """Follow the switch from now on, starting the overlay at once if it is on."""
        self._config.set_managed(True)
        self._unsubscribe = self._config.subscribe(self._sync)
        if not self._config.enabled:
            print(
                "The lyric overlay is switched off; it can be switched on in the page's Settings.",
                flush=True,
            )
        self._sync()

    def _sync(self) -> None:
        # Called after every change to the overlay document, so it acts only on the switch.
        enabled = self._config.enabled
        with self._acting:
            if self._stopping.is_set() or enabled == self._following:
                return
            self._following = enabled
            if enabled:
                self._start()
            else:
                self._end()

    def _start(self) -> None:
        process = subprocess.Popen(self._command, env=child_environment())
        self._process = process
        threading.Thread(target=self._watch, args=(process,), daemon=True).start()

    def _watch(self, process: subprocess.Popen[bytes]) -> None:
        status = process.wait()
        # Closing the terminal ends the overlay and the daemon together, and the daemon
        # takes a moment to say so; that is not an overlay that stopped by itself.
        if self._stopping.wait(1.0):
            return
        with self._acting:
            if process is not self._process:
                return  # switched off, and so stopped on purpose
            self._process = None
        print(
            f"spotifixed: the overlay stopped (exit status {status}); "
            "the daemon and the page carry on without it",
            file=sys.stderr,
            flush=True,
        )
        self._config.report_problem(
            f"The overlay stopped unexpectedly; {self._says_why}. "
            "Switch it off and on again to retry."
        )

    def _end(self) -> None:
        """Stop the overlay process, if one is running. Called with ``_acting`` held."""
        process, self._process = self._process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=_STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def stop(self) -> None:
        """Stop following the switch and stop the overlay, as the daemon stops."""
        self._stopping.set()
        if self._unsubscribe is not None:
            self._unsubscribe()
        with self._acting:
            self._end()


class Shortcuts:
    """The keyboard shortcuts as a child process, for as long as the daemon runs.

    Started once. If it ends early (the desktop has no shortcuts portal, say), it has
    already printed why, and it is not started again.
    """

    def __init__(self, command: Sequence[str]) -> None:
        self._command = list(command)
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self._process = subprocess.Popen(self._command, env=child_environment())

    def stop(self) -> None:
        process, self._process = self._process, None
        _stop_process(process)


def _stop_process(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=_STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class Tray:
    """The tray icon as a child process, for as long as the daemon runs.

    ``on_quit`` is called when Quit was chosen in its menu. ``on_lost`` is called when it
    ended by itself any other way: then nothing is left to quit with, and the caller stops.
    """

    def __init__(
        self,
        command: Sequence[str],
        stopping: threading.Event,
        *,
        on_quit: Callable[[], None],
        on_lost: Callable[[int], None],
    ) -> None:
        self._command = list(command)
        self._stopping = stopping
        self._on_quit = on_quit
        self._on_lost = on_lost
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        process = subprocess.Popen(self._command, env=child_environment())
        self._process = process
        threading.Thread(target=self._watch, args=(process,), daemon=True).start()

    def _watch(self, process: subprocess.Popen[bytes]) -> None:
        status = process.wait()
        if status == QUIT_STATUS:
            self._on_quit()
        elif not self._stopping.wait(1.0):  # not merely stopped along with the daemon
            self._on_lost(status)

    def stop(self) -> None:
        process, self._process = self._process, None
        _stop_process(process)


def log_to_file(log_dir: Path, *, keep: int = LOGS_KEPT) -> Path:
    """Send this process's output, and so its children's, to a new file in ``log_dir``.

    The oldest files past the newest ``keep`` are removed. Returns the new file.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = log_dir / f"spotifixed-{stamp}.log"
    sys.stdout.flush()
    sys.stderr.flush()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    print(f"spotifixed started {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    for old in sorted(log_dir.glob("spotifixed-*.log"))[:-keep]:
        with contextlib.suppress(OSError):
            old.unlink()
    return path


def notify(summary: str, body: str) -> None:
    """Show a desktop notification, from a child so this process never loads GObject.

    Best effort: with no desktop to show it on, there is nobody to tell.
    """
    command = child_command("tray", ["--notify", summary, "--body", body])
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(command, env=child_environment(), timeout=10, check=False)


def is_listening(settings: Settings) -> bool:
    """Whether something already answers on the daemon's address."""
    try:
        with socket.create_connection((settings.host, settings.port), timeout=0.5):
            return True
    except OSError:
        return False


def run(
    settings: Settings,
    *,
    settings_argv: Sequence[str] = (),
    overlay: bool = True,
    shortcuts: bool = True,
    open_page: bool = True,
    tray: bool = False,
    open_url: Callable[[str], object] = webbrowser.open,
    redirect: Callable[[Path], Path] = log_to_file,
    tell: Callable[[str, str], None] = notify,
) -> int:
    """Run the daemon with the overlay beside it until stopped; open the page once it is up.

    With ``overlay`` false the overlay is neither started nor switchable from the page.
    With ``shortcuts`` false, or no shortcut set, the shortcuts child is not started.
    With ``tray`` the tray icon is started too, output goes to ``redirect(log_dir)``, and
    a failure is reported through ``tell(summary, body)`` instead of raised.
    """
    if open_page and is_listening(settings):
        # Started a second time, e.g. from a launcher: show what is already running.
        print(f"spotifixed is already running; opening {settings.base_url}/", flush=True)
        open_url(f"{settings.base_url}/")
        return 0

    children: list[Overlay | Shortcuts | Tray] = []
    log = redirect(settings.log_dir) if tray else None
    # Read where the person is told to look, not the log's own name: it is new each run.
    look_in = f"The reason is in the newest file in {settings.log_dir}."

    started: list[bool] = []

    def ready(daemon: Daemon) -> None:
        started.append(True)

        def stop() -> None:
            # shutdown() waits for serve_forever to return, so never on its own thread.
            threading.Thread(target=daemon.shutdown, daemon=True).start()

        def lost(status: int) -> None:
            print(
                f"spotifixed: the tray icon stopped (exit status {status}); "
                "stopping, since there is nothing left to quit with",
                file=sys.stderr,
                flush=True,
            )
            tell("Spotifixed stopped", f"Its tray icon could not keep running. {look_in}")
            stop()

        if tray:
            icon = Tray(
                child_command("tray", settings_argv), daemon.stopping, on_quit=stop, on_lost=lost
            )
            children.append(icon)
            icon.start()
        if overlay:
            says_why = _LOG_SAYS_WHY if tray else _WINDOW_SAYS_WHY
            child = Overlay(
                overlay_command(settings_argv), daemon.overlay, daemon.stopping, says_why=says_why
            )
            children.append(child)
            child.follow()
        if shortcuts and shortcuts_from(settings):
            keys = Shortcuts(child_command("shortcuts", settings_argv))
            children.append(keys)
            keys.start()
        if open_page:
            open_url(f"{daemon.url}/")
        if tray:
            print("Quit in the tray icon's menu stops spotifixed.", flush=True)
        else:
            print("Ctrl-C, or closing this terminal, stops spotifixed.", flush=True)

    try:
        status = serve(settings, on_ready=ready)
    except Exception as exc:
        if log is None:
            raise
        if isinstance(exc, PlaylistPlayerError):
            print(f"spotifixed: {exc}", file=sys.stderr, flush=True)
        else:
            traceback.print_exc()
        status = 1
    finally:
        for child in children:
            # After the terminal is gone there is nowhere to report a failure to.
            with contextlib.suppress(Exception):
                child.stop()
    if log is not None and status != 0:
        summary = "Spotifixed stopped unexpectedly" if started else "Spotifixed could not start"
        tell(summary, look_in)
    return status
