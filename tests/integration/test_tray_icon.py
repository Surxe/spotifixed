"""The ``tray`` command against a stand-in system tray on a private session bus.

The tray is ``tests/support/fake_tray_host.py`` in its own process, driven over its stdin;
the daemon is a loopback fake that records the requests the menu turns into. Nothing
here reaches the real desktop: the private bus has only these processes on it.
"""

from __future__ import annotations

import json
import shutil
import signal
import subprocess
import sys
import time
from importlib.util import find_spec
from pathlib import Path

import pytest

from spotifixed.config import REPO_ROOT
from spotifixed.tray.main import QUIT_STATUS

FAKE_TRAY = Path(__file__).resolve().parent.parent / "support" / "fake_tray_host.py"

pytestmark = [
    pytest.mark.skipif(
        shutil.which("dbus-daemon") is None, reason="needs dbus-daemon for a private session bus"
    ),
    # Looked up, not imported: see test_shortcuts_portal.
    pytest.mark.skipif(find_spec("gi") is None, reason="needs the system GObject bindings"),
]


@pytest.fixture
def session_bus(monkeypatch):
    bus = subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        address = bus.stdout.readline().strip()
        assert address, "the private session bus did not start"
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", address)
        yield address
    finally:
        bus.terminate()
        bus.wait(timeout=5)


class Host:
    """The stand-in tray: send it a command, read back its JSON answer."""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process

    def read(self) -> dict | list:
        line = self.process.stdout.readline()
        assert line, "the stand-in tray ended"
        return json.loads(line)

    def ask(self, command: str) -> dict | list:
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()
        return self.read()


@pytest.fixture
def host(session_bus):
    process = subprocess.Popen(
        [sys.executable, "-I", str(FAKE_TRAY)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "ready", "the stand-in tray did not start"
        yield Host(process)
    finally:
        process.terminate()
        process.wait(timeout=5)


def tray_process(port: int, *flags: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "spotifixed", "tray", "--port", str(port), *flags],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def port_of(url: str) -> int:
    return int(url.rsplit(":", 1)[1])


def wait_for(condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail("timed out")
        time.sleep(0.05)


def posts(server) -> list[tuple[str, dict]]:
    return [(r.path, r.json()) for r in server.requests if r.method == "POST"]


def labels(layout: list[dict]) -> list[str]:
    return [item["label"] for item in layout if item.get("type") != "separator"]


@pytest.fixture
def daemon(fake_server):
    fake_server.route("GET", "/api/v1/state", (200, {"paused": False, "volume": 50}))
    fake_server.route("GET", "/api/v1/overlay", (200, {"enabled": True, "managed": True}))
    for verb in ("toggle", "next", "volume"):
        fake_server.route("POST", f"/api/v1/player/{verb}", (200, {"ok": True}))
    fake_server.route("POST", "/api/v1/overlay/enabled", (200, {"enabled": False}))
    return fake_server


def test_the_icon_registers_and_its_menu_reflects_the_daemon_and_sends_each_action(host, daemon):
    tray = tray_process(port_of(daemon.url), "--shortcut-volume-step", "7")
    try:
        registered = host.read()
        assert registered["registered"].startswith("org.kde.StatusNotifierItem-")

        props = host.ask("props")
        assert props["Id"] == "spotifixed" and props["Title"] == "Spotifixed"
        assert props["ItemIsMenu"] is False
        assert [w for w, _h, _n in props["icon_sizes"]] == [22, 32, 48, 64]
        assert all(n == w * h * 4 for w, h, n in props["icon_sizes"])

        layout = host.ask("layout")
        assert labels(layout) == [
            "Open player", "Pause", "Next song", "Volume up", "Volume down",
            "Show lyrics on top of other windows", "Open log folder", "Quit Spotifixed",
        ]  # fmt: skip
        overlay = next(i for i in layout if i.get("label", "").startswith("Show lyrics"))
        assert overlay["toggle-type"] == "checkmark" and overlay["toggle-state"] == 1

        for label in ("Pause", "Next song", "Volume up", "Volume down"):
            host.ask(f"click {label}")
        host.ask("click Show lyrics on top of other windows")
        host.ask("secondary")  # a middle click plays or pauses
        host.ask("scroll 240")  # two notches up
        host.ask("scroll -60")  # half a notch: nothing yet
        host.ask("scroll -60")  # the other half
        wait_for(lambda: len(posts(daemon)) >= 8)
        time.sleep(0.3)
        assert posts(daemon) == [
            ("/api/v1/player/toggle", {}),
            ("/api/v1/player/next", {}),
            ("/api/v1/player/volume", {"delta": 7}),
            ("/api/v1/player/volume", {"delta": -7}),
            ("/api/v1/overlay/enabled", {"enabled": False}),
            ("/api/v1/player/toggle", {}),
            ("/api/v1/player/volume", {"delta": 14}),
            ("/api/v1/player/volume", {"delta": -7}),
        ]
    finally:
        tray.send_signal(signal.SIGTERM)
        _out, err = tray.communicate(timeout=5)
    assert tray.returncode == 0, err


def test_quit_ends_the_tray_with_the_status_start_stops_on(host, daemon):
    tray = tray_process(port_of(daemon.url))
    try:
        host.read()
        host.ask("click Quit Spotifixed")
        assert tray.wait(timeout=5) == QUIT_STATUS
    finally:
        if tray.poll() is None:
            tray.kill()
        tray.communicate(timeout=5)


def test_with_no_daemon_the_player_entries_are_greyed_and_the_overlay_switch_hidden(
    host, fake_server
):
    tray = tray_process(port_of(fake_server.url))  # answers nothing it was not given
    try:
        host.read()
        layout = {item["label"]: item for item in host.ask("layout") if "label" in item}
        assert layout["Play"]["enabled"] is False and layout["Next song"]["enabled"] is False
        assert layout["Show lyrics on top of other windows"]["visible"] is False
        assert layout["Open player"]["enabled"] is True and layout["Quit Spotifixed"]["enabled"]
    finally:
        tray.send_signal(signal.SIGTERM)
        tray.communicate(timeout=5)


def test_the_overlay_switch_is_hidden_when_nothing_follows_it(host, fake_server):
    fake_server.route("GET", "/api/v1/state", (200, {"paused": True}))
    fake_server.route("GET", "/api/v1/overlay", (200, {"enabled": True, "managed": False}))
    tray = tray_process(port_of(fake_server.url))
    try:
        host.read()
        layout = {item["label"]: item for item in host.ask("layout") if "label" in item}
        assert layout["Play"]["enabled"] is True
        assert layout["Show lyrics on top of other windows"]["visible"] is False
    finally:
        tray.send_signal(signal.SIGTERM)
        tray.communicate(timeout=5)


def test_a_tray_that_comes_up_later_is_still_registered_with(session_bus, fake_server):
    tray = tray_process(port_of(fake_server.url))
    try:
        time.sleep(0.5)  # the icon is up with no tray to show it
        process = subprocess.Popen(
            [sys.executable, "-I", str(FAKE_TRAY)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert process.stdout.readline().strip() == "ready"
            assert Host(process).read()["registered"].startswith("org.kde.StatusNotifierItem-")
        finally:
            process.terminate()
            process.wait(timeout=5)
    finally:
        tray.send_signal(signal.SIGTERM)
        tray.communicate(timeout=5)
