"""The rename from EspSync to LightSync: existing installs keep their settings and updates."""

import json
import os
from pathlib import Path

import pytest

from lightsync import config as cfg
from lightsync import updater
from lightsync.config import (
    CONFIG_ENV,
    LEGACY_CONFIG_ENV,
    AppConfig,
    LightConfig,
    default_config_path,
    load_config,
    migrate_legacy_config,
    save_config,
)


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """Settings folders under tmp_path, never the real %LOCALAPPDATA% ones."""
    for var in (CONFIG_ENV, LEGACY_CONFIG_ENV):
        monkeypatch.setenv(var, "")  # so teardown also undoes what the code under test sets
        monkeypatch.delenv(var)
    root = tmp_path / "AppData" / "Local"
    monkeypatch.setattr(cfg, "config_dir", lambda app_name=cfg.APP_NAME: root / app_name)
    return root / "LightSync", root / "EspSync"


def old_install(old: Path, name: str = "Desk lamp") -> AppConfig:
    """What EspSync 0.6 leaves behind: config.json, logs, a half-saved temp file."""
    config = AppConfig(lights=[LightConfig(name=name)])
    save_config(config, old / "config.json")
    (old / "Logs").mkdir()
    (old / "Logs" / "espsync.log").write_text("old log\n", encoding="utf-8")
    (old / "config.tmp").write_text("{", encoding="utf-8")
    (old / "extra.json").write_text("{}", encoding="utf-8")
    return config


def test_names():
    assert cfg.APP_NAME == "LightSync"
    assert (CONFIG_ENV, LEGACY_CONFIG_ENV) == ("LIGHTSYNC_CONFIG", "ESPSYNC_CONFIG")


# --------------------------------------------------------------- config path


def test_default_path_is_the_lightsync_folder(dirs):
    new, _old = dirs
    assert default_config_path() == new / "config.json"


def test_lightsync_config_variable(dirs, tmp_path, monkeypatch):
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "mine.json"))
    monkeypatch.setenv(LEGACY_CONFIG_ENV, str(tmp_path / "old.json"))
    assert default_config_path() == tmp_path / "mine.json"


def test_espsync_config_variable_still_works(dirs, tmp_path, monkeypatch):
    monkeypatch.setenv(LEGACY_CONFIG_ENV, str(tmp_path / "old.json"))
    assert default_config_path() == tmp_path / "old.json"


# ----------------------------------------------------------------- migration


def test_first_run_copies_the_espsync_settings(dirs):
    new, old = dirs
    config = old_install(old)
    before = {p.relative_to(old): p.read_bytes() for p in old.rglob("*") if p.is_file()}

    assert migrate_legacy_config() is True
    assert load_config() == config  # the default path now finds them
    assert sorted(p.name for p in new.iterdir()) == ["config.json", "extra.json"]  # no logs, no temp file
    # The old folder is left exactly as it was.
    assert {p.relative_to(old): p.read_bytes() for p in old.rglob("*") if p.is_file()} == before

    # Only once: later changes to the old folder aren't copied again.
    save_config(AppConfig(), old / "config.json")
    assert migrate_legacy_config() is False
    assert load_config() == config


def test_copies_even_if_logging_made_the_folder_first(dirs):
    new, old = dirs
    config = old_install(old)
    (new / "Logs").mkdir(parents=True)  # the GUI sets up its log file before loading settings
    assert migrate_legacy_config() is True
    assert load_config() == config


def test_never_overwrites_lightsync_settings(dirs):
    new, old = dirs
    old_install(old, name="old lamp")
    mine = AppConfig(lights=[LightConfig(name="new lamp")])
    save_config(mine, new / "config.json")
    (new / "extra.json").write_text('{"mine": true}', encoding="utf-8")
    assert migrate_legacy_config() is False
    assert load_config() == mine
    assert json.loads((new / "extra.json").read_text(encoding="utf-8")) == {"mine": True}


def test_nothing_to_copy(dirs):
    new, old = dirs
    assert migrate_legacy_config() is False
    old.mkdir(parents=True)
    (old / "Logs").mkdir()
    assert migrate_legacy_config() is False
    assert not new.exists()


@pytest.mark.parametrize("var", [CONFIG_ENV, LEGACY_CONFIG_ENV])
def test_a_chosen_config_file_skips_the_copy(dirs, tmp_path, monkeypatch, var):
    new, old = dirs
    old_install(old)
    monkeypatch.setenv(var, str(tmp_path / "chosen.json"))
    assert migrate_legacy_config() is False
    assert not new.exists()


def test_a_failed_copy_is_retried_next_time(dirs, monkeypatch):
    new, old = dirs
    config = old_install(old)
    real_copy = cfg.shutil.copy2

    def fail_on_config(src, dst, *args, **kwargs):
        if Path(src).name == "config.json":
            raise PermissionError(13, "Access is denied")
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(cfg.shutil, "copy2", fail_on_config)
    assert migrate_legacy_config() is False
    assert not (new / "config.json").exists()

    monkeypatch.setattr(cfg.shutil, "copy2", real_copy)
    assert migrate_legacy_config() is True
    assert load_config() == config


def test_cli_copies_the_settings_unless_given_a_config(dirs, tmp_path, capsys):
    from lightsync.cli import main

    new, old = dirs
    old_install(old)
    assert main(["--config", str(tmp_path / "other.json"), "show"]) == 0
    assert not (new / "config.json").exists()
    capsys.readouterr()

    assert main(["show"]) == 0
    assert (new / "config.json").is_file()
    assert "Desk lamp" in capsys.readouterr().out


def test_gui_copies_the_settings_after_reading_its_config_flag(dirs, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    from lightsync.gui import app as gui_app

    class Stop(Exception):
        pass

    def no_qt(*_args):
        raise Stop  # stop before any window is made

    seen = []
    monkeypatch.setattr(gui_app, "_setup_logging", lambda verbose: None)
    monkeypatch.setattr(gui_app, "migrate_legacy_config", lambda: seen.append(os.environ.get(CONFIG_ENV)))
    monkeypatch.setattr(gui_app, "QApplication", no_qt)

    with pytest.raises(Stop):
        gui_app.main([])
    with pytest.raises(Stop):
        gui_app.main(["--config", str(tmp_path / "other.json")])
    # Without --config it copies; with it, the variable is already set, which skips the copy.
    assert seen == [None, str((tmp_path / "other.json").resolve())]


# ------------------------------------------------------------------- updates


def _release(*names):
    return {
        "tag_name": "v0.7.0",
        "html_url": "https://github.com/Alli1223/light-sync/releases/tag/v0.7.0",
        "assets": [
            {"name": n, "browser_download_url": f"https://github.com/Alli1223/light-sync/releases/download/v0.7.0/{n}",
             "size": 10}
            for n in names
        ],
    }


def test_updater_uses_the_renamed_repo():
    assert updater.REPO == "Alli1223/light-sync"
    assert updater.LATEST_URL == "https://api.github.com/repos/Alli1223/light-sync/releases/latest"


def test_release_has_both_installers_prefers_the_new_name():
    info = updater.parse_release(_release("EspSync-Setup-0.7.0.exe", "LightSync-Setup-0.7.0.exe"), plat="win32")
    assert info.asset_name == "LightSync-Setup-0.7.0.exe"


def test_release_with_only_the_old_installer_name_still_updates():
    info = updater.parse_release(_release("EspSync-Setup-0.7.0.exe"), plat="win32")
    assert info.asset_name == "EspSync-Setup-0.7.0.exe" and info.installable


def test_releases_also_carry_the_installer_under_its_old_name():
    """EspSync 0.6 and older only take an asset named EspSync-Setup-*.exe."""
    workflow = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "windows-installer.yml"
    text = workflow.read_text(encoding="utf-8")
    assert r'"dist\EspSync-Setup-${{ steps.version.outputs.version }}.exe"' in text
    assert "dist/EspSync-Setup-*.exe" in text


def test_cleanup_removes_espsyncs_download_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    legacy = tmp_path / "EspSync-update"
    legacy.mkdir()
    (legacy / "EspSync-Setup-0.7.0.exe").write_bytes(b"x")
    current = updater.download_dir()
    current.mkdir()
    (current / "LightSync-Setup-0.7.0.exe").write_bytes(b"x")

    updater.cleanup_downloads()
    assert not legacy.exists()
    assert current.is_dir() and not any(current.iterdir())


# ----------------------------------------------------------------- installer


def test_installer_keeps_its_app_id_and_replaces_espsync():
    iss = (Path(__file__).resolve().parent.parent / "packaging" / "installer.iss").read_text(encoding="utf-8")
    # Changing AppId would install a second copy next to EspSync instead of upgrading it.
    assert "AppId={{70B4A519-FC75-4D17-8C39-674B00CAF0C4}" in iss
    assert '#define MyAppExe "light-sync.exe"' in iss
    for old in (
        r"{app}\EspSync.exe",
        r"{app}\espsync-cli.exe",
        r"{autoprograms}\EspSync\EspSync.lnk",
        r"{autodesktop}\EspSync.lnk",
        r"{userstartup}\EspSync.lnk",
    ):
        assert f'Name: "{old}"' in iss
