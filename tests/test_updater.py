import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lightsync import updater


@pytest.fixture
def server(monkeypatch):
    files: dict[str, bytes] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = files.get(self.path)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setenv(updater.URL_OVERRIDE_ENV, base + "/latest")
    yield base, files
    httpd.shutdown()


def release(base, payload=b"installer", tag="v9.1.0", digest=None, linux_payload=None, **extra):
    digest = digest if digest is not None else "sha256:" + hashlib.sha256(payload).hexdigest()
    assets = [
        {"name": "source.zip", "browser_download_url": base + "/src", "size": 1},
        {
            "name": f"LightSync-Setup-{tag[1:]}.exe",
            "browser_download_url": base + "/setup.exe",
            "size": len(payload),
            "digest": digest,
        },
    ]
    lp = payload if linux_payload is None else linux_payload
    if lp is not False:
        ldigest = digest if linux_payload is None else "sha256:" + hashlib.sha256(lp).hexdigest()
        assets.append(
            {
                "name": f"LightSync-{tag[1:]}-linux-x86_64.tar.gz",
                "browser_download_url": base + "/linux.tar.gz",
                "size": len(lp),
                "digest": ldigest,
            }
        )
    data = {
        "tag_name": tag,
        "html_url": "https://github.com/Alli1223/light-sync/releases/tag/" + tag,
        "body": "notes",
        "draft": False,
        "prerelease": False,
        "assets": assets,
    }
    data.update(extra)
    return json.dumps(data).encode()


def _make_linux_tarball(path: Path, entries: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, content in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o755 if name.endswith(("light-sync", "light-sync-cli", "install.sh")) else 0o644
            tf.addfile(info, io.BytesIO(content))
    return path


@pytest.mark.parametrize(
    ("candidate", "current", "newer"),
    [
        ("v0.2.0", "0.1.0", True),
        ("0.1.1", "0.1.0.57", True),  # a release beats any dev build of the previous version
        ("v0.1.0", "0.1.0.57", False),  # dev build from main is newer than the release it follows
        ("v0.1.0", "0.1.0", False),
        ("v1.0.0-beta2", "0.9.9", True),
        ("garbage", "0.1.0", False),
    ],
)
def test_is_newer(candidate, current, newer):
    assert updater.is_newer(candidate, current) is newer


def test_parse_release_picks_platform_asset_and_digest():
    raw = json.loads(release("http://x"))
    win = updater.parse_release(raw, plat="win32")
    assert win.version == "9.1.0" and win.asset_name == "LightSync-Setup-9.1.0.exe"
    assert win.sha256 == hashlib.sha256(b"installer").hexdigest()

    linux = updater.parse_release(raw, plat="linux", machine="x86_64")
    assert linux.version == "9.1.0" and linux.asset_name == "LightSync-9.1.0-linux-x86_64.tar.gz"
    assert linux.installable

    arm = updater.parse_release(raw, plat="linux", machine="aarch64")
    assert arm is not None and not arm.installable

    no_linux = updater.parse_release(json.loads(release("http://x", linux_payload=False)), plat="linux", machine="x86_64")
    assert no_linux is not None and not no_linux.installable

    assert updater.parse_release(json.loads(release("http://x", prerelease=True))) is None
    assert updater.parse_release(json.loads(release("http://x", draft=True))) is None


def test_check_against_server(server):
    base, files = server
    files["/latest"] = release(base)
    assert updater.check("0.1.0").version == "9.1.0"
    assert updater.check("9.1.0") is None


def test_download_verifies_hash(server, tmp_path):
    base, files = server
    payload = b"x" * 300_000
    files["/latest"] = release(base, payload)
    files["/setup.exe"] = payload
    files["/linux.tar.gz"] = payload
    seen = []
    path = updater.download(updater.check("0.1.0"), tmp_path, progress=lambda d, t: seen.append((d, t)))
    assert path.read_bytes() == payload
    assert seen[-1] == (len(payload), len(payload))


def test_download_rejects_corrupt_file(server, tmp_path):
    base, files = server
    files["/latest"] = release(base, b"good", digest="sha256:" + "0" * 64)
    files["/setup.exe"] = b"good"
    files["/linux.tar.gz"] = b"good"
    with pytest.raises(updater.UpdateError, match="SHA-256"):
        updater.download(updater.check("0.1.0"), tmp_path)
    assert list(tmp_path.iterdir()) == []  # no partial or bad file left behind


def test_download_refuses_untrusted_hosts(monkeypatch, tmp_path):
    monkeypatch.delenv(updater.URL_OVERRIDE_ENV, raising=False)
    info = updater.UpdateInfo("9.0.0", "v9.0.0", "", "", "LightSync-Setup-9.0.0.exe", "https://evil.example/x.exe", 1)
    with pytest.raises(updater.UpdateError, match="refusing"):
        updater.download(info, tmp_path)
    info.asset_url = "http://github.com/x.exe"
    with pytest.raises(updater.UpdateError, match="refusing"):
        updater.download(info, tmp_path)


def test_installer_args_and_scope(monkeypatch, tmp_path):
    args = updater.installer_args(Path("setup.exe"), "currentuser")
    assert "/SILENT" in args and "/CURRENTUSER" in args and "/relaunch=1" in args
    assert "/ALLUSERS" in updater.installer_args(Path("s.exe"), "allusers", relaunch=False)
    pf = tmp_path / "Program Files"
    (pf / "LightSync").mkdir(parents=True)
    monkeypatch.setenv("ProgramFiles", str(pf))
    assert updater.install_scope(pf / "LightSync" / "light-sync.exe") == "allusers"
    assert updater.install_scope(tmp_path / "Local" / "light-sync.exe") == "currentuser"


def test_source_runs_are_not_installed_builds():
    assert updater.is_installed_build() is False


def test_is_installed_build_linux_bundle_and_symlink(tmp_path):
    app_dir = tmp_path / "LightSync"
    (app_dir / "_internal").mkdir(parents=True)
    exe = app_dir / "light-sync"
    exe.write_bytes(b"bin")
    assert updater.is_installed_build(plat="linux", frozen=True, exe=exe, machine="x86_64") is True
    assert updater.is_installed_build(plat="linux", frozen=True, exe=exe, machine="aarch64") is False
    assert updater.is_installed_build(plat="linux", frozen=False, exe=exe, machine="x86_64") is False

    # Symlink in ~/.local/bin resolves to the bundle dir.
    if sys.platform.startswith("linux"):
        link = tmp_path / "light-sync-link"
        link.symlink_to(exe)
        assert updater.is_installed_build(plat="linux", frozen=True, exe=link, machine="x86_64") is True

    # Without _internal, not a valid bundle.
    (app_dir / "_internal").rmdir()
    assert updater.is_installed_build(plat="linux", frozen=True, exe=exe, machine="x86_64") is False


def test_stage_linux_update_validates_and_rejects_bad_archives(tmp_path):
    app_dir = tmp_path / "LightSync"
    app_dir.mkdir()

    # Valid bundle
    good = _make_linux_tarball(
        tmp_path / "good.tar.gz",
        {
            "LightSync/light-sync": b"#!/bin/sh\n",
            "LightSync/light-sync-cli": b"#!/bin/sh\n",
            "LightSync/_internal/data.txt": b"v2",
        },
    )
    stage_dir, new_dir = updater.stage_linux_update(good, app_dir)
    assert stage_dir.parent == tmp_path
    assert (new_dir / "_internal" / "data.txt").read_bytes() == b"v2"
    if sys.platform.startswith("linux"):
        assert (new_dir / "light-sync").stat().st_mode & stat.S_IXUSR

    # Missing _internal -> rejected and staging folder cleaned up
    bad = _make_linux_tarball(tmp_path / "bad.tar.gz", {"LightSync/light-sync": b"x"})
    with pytest.raises(updater.UpdateError, match="valid LightSync Linux bundle"):
        updater.stage_linux_update(bad, app_dir)
    assert [p for p in tmp_path.iterdir() if p.name.startswith(".LightSync-update-")] == [stage_dir]

    # Path traversal -> rejected and staging folder cleaned up
    evil = _make_linux_tarball(tmp_path / "evil.tar.gz", {"../escaped.txt": b"nope"})
    with pytest.raises(updater.UpdateError, match="unsafe archive path"):
        updater.stage_linux_update(evil, app_dir)
    assert not (tmp_path / "escaped.txt").exists()


def test_clean_linux_env_restores_ld_library_path(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/old/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")
    cleaned = updater._clean_linux_env()
    assert cleaned["LD_LIBRARY_PATH"] == "/usr/local/lib"
    assert "LD_LIBRARY_PATH_ORIG" not in cleaned

    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    cleaned2 = updater._clean_linux_env()
    assert "LD_LIBRARY_PATH" not in cleaned2


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux self-update swap test")
def test_linux_self_update_swaps_atomically_and_relaunches(tmp_path, monkeypatch):
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    app_dir = tmp_path / "share" / "LightSync"
    (app_dir / "_internal").mkdir(parents=True)
    (app_dir / "light-sync").write_text("#!/bin/sh\necho old\n", encoding="utf-8")
    (app_dir / "_internal" / "version.txt").write_text("0.8.0", encoding="utf-8")

    # Symlink like ~/.local/bin/light-sync -> ~/.local/share/LightSync/light-sync
    bin_link = tmp_path / "light-sync"
    bin_link.symlink_to(app_dir / "light-sync")

    relaunch_marker = tmp_path / "relaunched.txt"
    archive = _make_linux_tarball(
        tmp_path / "LightSync-0.9.0-linux-x86_64.tar.gz",
        {
            "LightSync/light-sync": f"#!/bin/sh\necho 0.9.0 > {relaunch_marker}\n".encode(),
            "LightSync/light-sync-cli": b"#!/bin/sh\necho cli-0.9.0\n",
            "LightSync/_internal/version.txt": b"0.9.0",
        },
    )

    # Short-lived dummy process standing in for the exiting old LightSync PID.
    dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
    script = updater._launch_linux_updater(archive, app_dir=app_dir, old_pid=dummy.pid, relaunch=True)
    dummy.wait(timeout=5)

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not relaunch_marker.exists():
        time.sleep(0.05)

    assert relaunch_marker.exists() and relaunch_marker.read_text(encoding="utf-8").strip() == "0.9.0"
    assert (app_dir / "_internal" / "version.txt").read_text(encoding="utf-8") == "0.9.0"
    assert bin_link.resolve() == (app_dir / "light-sync").resolve()
    assert not archive.exists()
    assert not script.exists()
    leftovers = [p.name for p in app_dir.parent.iterdir() if p.name.startswith(".LightSync-")]
    assert leftovers == []
