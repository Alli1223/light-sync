"""Shared test setup: no real settings, and Qt for the GUI tests.

One QApplication for the whole session, torn down explicitly at the end:
leaving Qt widgets for the interpreter to destroy at exit can segfault on
Linux (seen intermittently in CI after all tests had passed).
"""

import gc
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def no_real_settings(tmp_path_factory, monkeypatch):
    """Keep every test away from the developer's own settings folders
    (%LOCALAPPDATA%\\LightSync and the old %LOCALAPPDATA%\\EspSync): a CLI
    command run without --config would otherwise copy or save them."""
    from lightsync import config

    root = tmp_path_factory.mktemp("settings")
    monkeypatch.setattr(config, "config_dir", lambda app_name=config.APP_NAME: root / app_name)
    for var in (config.CONFIG_ENV, config.LEGACY_CONFIG_ENV):
        monkeypatch.setenv(var, "")  # so teardown also undoes what a test's code sets
        monkeypatch.delenv(var)


@pytest.fixture(scope="session")
def app():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return
    qapp = QApplication.instance()
    if qapp is None:
        return
    for widget in QApplication.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QApplication.processEvents()
    gc.collect()
    qapp.shutdown()
