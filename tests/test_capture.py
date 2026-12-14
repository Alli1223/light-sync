"""Choosing a capture backend, and how the engine handles backends that fail or hang."""

import threading
import time

import pytest

from lightsync.capture import available_backends, resolve_backend
from lightsync.capture.base import CaptureError
from lightsync.config import AppConfig

WAYLAND = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}


@pytest.mark.parametrize(
    ("name", "platform", "env", "expected"),
    [
        ("auto", "win32", {}, "dxgi"),
        ("auto", "linux", WAYLAND, "portal"),
        ("auto", "linux", {"WAYLAND_DISPLAY": "wayland-0"}, "portal"),
        ("auto", "linux", {"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "wayland-0"}, "mss"),
        ("auto", "linux", {"XDG_SESSION_TYPE": "tty"}, "mss"),
        ("auto", "linux", {}, "mss"),
        ("auto", "darwin", WAYLAND, "mss"),
        ("mss", "win32", {}, "mss"),
        ("mss", "linux", WAYLAND, "mss"),
        ("dxgi", "win32", {}, "dxgi"),
        ("portal", "linux", {}, "portal"),
        ("portal", "win32", {}, "dxgi"),
    ],
)
def test_backend_selection(name, platform, env, expected):
    assert resolve_backend(name, platform, env) == expected


def test_available_backends_per_platform():
    assert available_backends("win32") == ["dxgi", "mss"]
    assert available_backends("linux") == ["portal", "mss"]
    assert available_backends("darwin") == ["mss"]


def test_wayland_settings_round_trip():
    cfg = AppConfig.from_dict({"sync": {"capture_backend": "portal", "portal_restore_token": "abc"}})
    assert cfg.sync.capture_backend == "portal"
    assert cfg.sync.portal_restore_token == "abc"
    assert resolve_backend(cfg.sync.capture_backend, "win32") == "dxgi"
    assert resolve_backend(cfg.sync.capture_backend, "linux") == "portal"


# ------------------------------------------------------------------- engine
def _wait_for(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_engine_does_not_retry_refused_capture_until_settings_change(monkeypatch):
    import lightsync.engine as engine_mod

    calls = []

    def refused(settings, abort=None):
        calls.append(settings.monitor)
        raise CaptureError("capture was refused", retry=False)

    monkeypatch.setattr(engine_mod, "create_backend", refused)
    cfg = AppConfig()
    engine = engine_mod.SyncEngine(cfg)
    engine.start(send=False)
    try:
        assert _wait_for(lambda: calls)
        time.sleep(0.4)  # must not keep retrying
        assert len(calls) == 1
        assert "refused" in engine.stats.error
        cfg.sync.monitor = 1  # changed capture settings -> try again straight away
        assert _wait_for(lambda: len(calls) == 2)
    finally:
        engine.shutdown()


def test_engine_stale_capture_thread_exits_after_restart(monkeypatch):
    import lightsync.engine as engine_mod

    gate = threading.Event()
    calls = []

    def slow(settings, abort=None):
        calls.append((threading.current_thread(), abort))
        if len(calls) == 1:
            gate.wait(5)  # stuck opening the backend past stop()'s 3 s join
        raise CaptureError("x", retry=False)

    monkeypatch.setattr(engine_mod, "create_backend", slow)
    engine = engine_mod.SyncEngine(AppConfig())
    engine.start(send=False)
    try:
        assert _wait_for(lambda: calls)
        first = engine._capture_thread
        engine._running.clear()  # simulate stop() giving up on the join
        engine._capture_thread = None
        engine.start(send=False)
        assert _wait_for(lambda: len(calls) == 2)
        assert calls[1][0] is not first
        assert calls[0][1]() is True and calls[1][1]() is False
        gate.set()
        first.join(2)
        assert not first.is_alive()  # it saw it was stale and didn't keep capturing
        assert engine._capture_thread.is_alive()
    finally:
        engine.shutdown()


def test_settings_panel_lists_only_these_backends(app, monkeypatch):
    from lightsync.gui.settings_panel import SettingsPanel

    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    panel = SettingsPanel(AppConfig())
    data = [panel.backend.itemData(i) for i in range(panel.backend.count())]
    assert data == ["auto", *available_backends()]
    assert panel.monitor.isEnabled()
    panel.deleteLater()
