"""Self-update from GitHub Releases.

The installed Windows app and the standalone Linux bundle check the repo's
latest (non-prerelease) release.  When it is newer, the updater downloads the
matching asset (`LightSync-Setup-*.exe` on Windows,
`LightSync-*-linux-x86_64.tar.gz` on Linux), verifies its SHA-256 against the
digest GitHub publishes for the asset, and installs it:

* Windows: runs the Inno Setup installer silently, which upgrades in place and
  starts LightSync again (see `ShouldRelaunch` in packaging/installer.iss).
* Linux: extracts and validates the new bundle into a sibling staging folder,
  then runs a small detached helper that waits for LightSync to exit, atomically
  swaps the bundle directory (rolling back on error), and relaunches LightSync.

Running from source (or from a read-only install directory) only reports that an
update exists, with a link to the release page.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform as _platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from . import __version__

log = logging.getLogger(__name__)

REPO = "Alli1223/light-sync"  # renamed from Alli1223/EspSync; GitHub redirects the old path
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
ASSET_RE = re.compile(r"^LightSync-Setup-.+\.exe$", re.IGNORECASE)
# Releases also carry the same installer as EspSync-Setup-<version>.exe: that
# is the name copies installed before the rename (0.6 and older) look for.
# Prefer the new name, but take the old one if it's all a release has.
LEGACY_ASSET_RE = re.compile(r"^EspSync-Setup-.+\.exe$", re.IGNORECASE)
LINUX_ASSET_RE = re.compile(r"^LightSync-.+-linux-x86_64\.tar\.gz$", re.IGNORECASE)
TRUSTED_HOSTS = {"github.com", "api.github.com"}
# For testing against a local server: point the updater at another
# "latest release" JSON. Any download URL is then accepted.
URL_OVERRIDE_ENV = "LIGHTSYNC_UPDATE_URL"


class UpdateError(RuntimeError):
    pass


@dataclass
class UpdateInfo:
    version: str
    tag: str
    notes: str
    page_url: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    sha256: str = ""

    @property
    def installable(self) -> bool:
        return bool(self.asset_url)


# --------------------------------------------------------------------- versions


def parse_version(text: str) -> tuple[int, int, int, int]:
    """'v0.2.0' -> (0, 2, 0, 0); '0.1.0.57' -> (0, 1, 0, 57). Suffixes are ignored."""
    m = re.match(r"\s*[vV]?(\d+(?:\.\d+){0,3})", text or "")
    if not m:
        return (0, 0, 0, 0)
    nums = [int(n) for n in m.group(1).split(".")]
    return tuple(nums + [0] * (4 - len(nums)))  # type: ignore[return-value]


def is_newer(candidate: str, current: str) -> bool:
    return parse_version(candidate) > parse_version(current)


def current_version() -> str:
    return __version__


# ------------------------------------------------------------- install context


def _is_linux_x86_64(machine: str | None = None) -> bool:
    arch = (machine if machine is not None else _platform.machine()).lower()
    return arch in ("x86_64", "amd64")


def asset_patterns(plat: str | None = None, machine: str | None = None) -> tuple[re.Pattern[str], ...]:
    """Release asset filename patterns for this OS / CPU, in preference order."""
    plat = plat or sys.platform
    if plat == "win32":
        return (ASSET_RE, LEGACY_ASSET_RE)
    if plat.startswith("linux") and _is_linux_x86_64(machine):
        return (LINUX_ASSET_RE,)
    return ()


def linux_install_dir(exe: Path | None = None) -> Path:
    """The bundle folder containing light-sync, light-sync-cli and _internal."""
    return (exe or Path(sys.executable)).resolve().parent


def is_installed_build(
    *,
    plat: str | None = None,
    frozen: bool | None = None,
    exe: Path | None = None,
    machine: str | None = None,
) -> bool:
    """True for an app package we can update in place (Windows installer or writable Linux bundle)."""
    plat = plat or sys.platform
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if not is_frozen:
        return False
    exe_path = exe or Path(sys.executable)
    if plat == "win32":
        return exe_path.with_name("unins000.exe").exists()
    if plat.startswith("linux") and _is_linux_x86_64(machine):
        app_dir = linux_install_dir(exe_path)
        return (
            (app_dir / "_internal").is_dir()
            and os.access(app_dir, os.W_OK)
            and os.access(app_dir.parent, os.W_OK)
        )
    return False


def install_scope(exe: Path | None = None) -> str:
    """'allusers' if installed under Program Files, else 'currentuser'."""
    exe = (exe or Path(sys.executable)).resolve()
    for var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        root = os.environ.get(var)
        if root and str(exe).lower().startswith(str(Path(root).resolve()).lower() + os.sep):
            return "allusers"
    return "currentuser"


# ----------------------------------------------------------------------- check


def _request(url: str, accept: str) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": f"LightSync/{current_version()} (+https://github.com/{REPO})",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )


def fetch_latest(url: str | None = None, timeout: float = 10.0) -> dict:
    url = url or os.environ.get(URL_OVERRIDE_ENV) or LATEST_URL
    with urllib.request.urlopen(_request(url, "application/vnd.github+json"), timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_release(data: dict, plat: str | None = None, machine: str | None = None) -> UpdateInfo | None:
    if data.get("draft") or data.get("prerelease") or not data.get("tag_name"):
        return None
    tag = str(data["tag_name"])
    info = UpdateInfo(
        version=tag.lstrip("vV"),
        tag=tag,
        notes=str(data.get("body") or ""),
        page_url=str(data.get("html_url") or RELEASES_PAGE),
    )
    assets = data.get("assets") or []
    patterns = asset_patterns(plat, machine)
    asset = next(
        (a for pattern in patterns for a in assets if pattern.match(str(a.get("name", "")))),
        None,
    )
    if asset:
        info.asset_name = str(asset["name"])
        info.asset_url = str(asset.get("browser_download_url") or "")
        info.asset_size = int(asset.get("size") or 0)
        digest = str(asset.get("digest") or "")
        if digest.lower().startswith("sha256:"):
            info.sha256 = digest.split(":", 1)[1].lower()
    return info


def check(
    current: str | None = None,
    url: str | None = None,
    *,
    plat: str | None = None,
    machine: str | None = None,
) -> UpdateInfo | None:
    """The latest release if it is newer than `current`, else None."""
    info = parse_release(fetch_latest(url), plat=plat, machine=machine)
    current = current or current_version()
    if info is None or not is_newer(info.version, current):
        return None
    return info


# -------------------------------------------------------------------- download


def _check_url(url: str) -> None:
    if os.environ.get(URL_OVERRIDE_ENV):
        return
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in TRUSTED_HOSTS:
        raise UpdateError(f"refusing to download from {url}")


def download(
    info: UpdateInfo,
    dest_dir: Path | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Path:
    """Download the update package and verify its size and SHA-256."""
    if not info.installable:
        raise UpdateError("this release has no update package for this platform")
    _check_url(info.asset_url)
    dest_dir = dest_dir or download_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / Path(info.asset_name).name
    partial = final.with_suffix(final.suffix + ".part")
    sha = hashlib.sha256()
    done = 0
    try:
        with urllib.request.urlopen(_request(info.asset_url, "application/octet-stream"), timeout=30) as resp, \
                partial.open("wb") as out:
            total = int(resp.headers.get("Content-Length") or info.asset_size or 0)
            while chunk := resp.read(256 * 1024):
                if cancelled and cancelled():
                    raise UpdateError("download cancelled")
                out.write(chunk)
                sha.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if info.asset_size and done != info.asset_size:
            raise UpdateError(f"download incomplete ({done} of {info.asset_size} bytes)")
        if info.sha256:
            if sha.hexdigest() != info.sha256:
                raise UpdateError("download is corrupt (SHA-256 does not match the release)")
        else:
            log.warning("release asset has no published digest; only the size was checked")
        os.replace(partial, final)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    log.info("downloaded %s (%d bytes, sha256 ok=%s)", final, done, bool(info.sha256))
    return final


def download_dir() -> Path:
    return Path(tempfile.gettempdir()) / "LightSync-update"


def legacy_download_dir() -> Path:
    """Where EspSync (before the rename) downloaded the installer that updated it to LightSync."""
    return Path(tempfile.gettempdir()) / "EspSync-update"


def cleanup_downloads() -> None:
    """Remove installers left over from earlier updates (ignores files still in use),
    and EspSync's download folder once it's empty."""
    for folder in (download_dir(), legacy_download_dir()):
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            try:
                item.unlink()
            except OSError:
                pass
    try:
        legacy_download_dir().rmdir()
    except OSError:
        pass


# --------------------------------------------------------------------- install


def installer_args(installer: Path, scope: str, relaunch: bool = True) -> list[str]:
    args = [
        str(installer),
        "/SILENT",  # progress window only, no questions
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
        "/ALLUSERS" if scope == "allusers" else "/CURRENTUSER",
    ]
    if relaunch:
        args.append("/relaunch=1")
    return args


def _clean_linux_env() -> dict[str, str]:
    """Remove PyInstaller's LD_LIBRARY_PATH override so the relaunched app loads its own libs."""
    env = os.environ.copy()
    orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if orig is not None:
        env["LD_LIBRARY_PATH"] = orig
    elif getattr(sys, "frozen", False):
        env.pop("LD_LIBRARY_PATH", None)
    return env


def _safe_extract_tar(archive: Path, dest: Path) -> None:
    """Extract a .tar.gz into `dest`, rejecting path traversal and unsafe links."""
    root = dest.resolve()
    try:
        with tarfile.open(archive, "r:gz") as tf:
            for member in tf.getmembers():
                target = (root / member.name).resolve()
                if target != root and root not in target.parents:
                    raise UpdateError(f"refusing to extract unsafe archive path: {member.name}")
                if member.issym() or member.islnk():
                    link_base = target.parent if member.issym() else root
                    link_target = (link_base / member.linkname).resolve()
                    if link_target != root and root not in link_target.parents:
                        raise UpdateError(f"refusing to extract unsafe link: {member.name} -> {member.linkname}")
                elif not (member.isdir() or member.isreg()):
                    raise UpdateError(f"refusing to extract special file from archive: {member.name}")
            if sys.version_info >= (3, 12):
                tf.extractall(root, filter="data")
            else:
                tf.extractall(root)  # noqa: S202 - every member validated above
    except tarfile.TarError as exc:
        raise UpdateError(f"could not unpack update archive: {exc}") from exc


def stage_linux_update(archive: Path, app_dir: Path) -> tuple[Path, Path]:
    """Extract and validate a Linux bundle beside `app_dir` for an atomic same-fs swap.

    Returns ``(stage_dir, new_bundle_dir)``.
    """
    parent = app_dir.parent
    stage_dir = Path(tempfile.mkdtemp(prefix=".LightSync-update-", dir=parent))
    try:
        _safe_extract_tar(archive, stage_dir)
        candidate = stage_dir / "LightSync" if (stage_dir / "LightSync").is_dir() else stage_dir
        if not ((candidate / "light-sync").is_file() and (candidate / "_internal").is_dir()):
            raise UpdateError("update archive does not contain a valid LightSync Linux bundle")
        for exe_name in ("light-sync", "light-sync-cli", "install.sh"):
            p = candidate / exe_name
            if p.is_file():
                p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return stage_dir, candidate
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def _linux_swap_script(
    *,
    old_pid: int,
    app_dir: Path,
    stage_dir: Path,
    new_dir: Path,
    archive: Path,
    relaunch: bool,
) -> str:
    backup_dir = app_dir.parent / f".LightSync-backup-{old_pid}"
    icon_dest = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "icons/hicolor/256x256/apps/light-sync.png"
    lines = [
        "#!/bin/sh",
        "set -u",
        f"OLD_PID={int(old_pid)}",
        f"APP_DIR={shlex.quote(str(app_dir))}",
        f"STAGE_DIR={shlex.quote(str(stage_dir))}",
        f"NEW_DIR={shlex.quote(str(new_dir))}",
        f"BACKUP_DIR={shlex.quote(str(backup_dir))}",
        f"ARCHIVE={shlex.quote(str(archive))}",
        f"ICON_DEST={shlex.quote(str(icon_dest))}",
        # Wait up to ~20 s for LightSync to restore the lights and exit.
        "i=0",
        'while [ "$i" -lt 200 ] && kill -0 "$OLD_PID" 2>/dev/null; do',
        "  sleep 0.1",
        "  i=$((i + 1))",
        "done",
        'rm -rf "$BACKUP_DIR"',
        'if ! mv "$APP_DIR" "$BACKUP_DIR"; then',
        '  rm -rf "$STAGE_DIR"',
        '  rm -f "$0"',
        "  exit 1",
        "fi",
        'if ! mv "$NEW_DIR" "$APP_DIR"; then',
        '  mv "$BACKUP_DIR" "$APP_DIR" 2>/dev/null || true',
        '  rm -rf "$STAGE_DIR"',
        '  rm -f "$0"',
        "  exit 1",
        "fi",
        'if [ -f "$ICON_DEST" ] && [ -f "$APP_DIR/lightsync.png" ]; then',
        '  cp -f "$APP_DIR/lightsync.png" "$ICON_DEST" 2>/dev/null || true',
        "fi",
        'rm -rf "$BACKUP_DIR" "$STAGE_DIR" "$ARCHIVE"',
    ]
    if relaunch:
        lines.append('"$APP_DIR/light-sync" >/dev/null 2>&1 &')
    lines.append('rm -f "$0"')
    return "\n".join(lines) + "\n"


def _launch_linux_updater(
    archive: Path,
    *,
    app_dir: Path | None = None,
    old_pid: int | None = None,
    relaunch: bool = True,
) -> Path:
    target_dir = (app_dir or linux_install_dir()).resolve()
    stage_dir, new_dir = stage_linux_update(archive, target_dir)
    pid = os.getpid() if old_pid is None else old_pid
    script_text = _linux_swap_script(
        old_pid=pid,
        app_dir=target_dir,
        stage_dir=stage_dir,
        new_dir=new_dir,
        archive=archive,
        relaunch=relaunch,
    )
    script_dir = download_dir()
    script_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(prefix="apply-update-", suffix=".sh", dir=script_dir)
    script_path = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(script_text)
        script_path.chmod(0o700)
        log.info("launching Linux updater helper %s for %s", script_path, target_dir)
        subprocess.Popen(  # noqa: S603 - locally generated helper for verified archive
            ["/bin/sh", str(script_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=_clean_linux_env(),
        )
    except BaseException:
        script_path.unlink(missing_ok=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    return script_path


def launch_installer(installer: Path, scope: str | None = None, relaunch: bool = True) -> None:
    """Start the platform updater detached; the caller should exit straight after."""
    if sys.platform.startswith("linux"):
        _launch_linux_updater(installer, relaunch=relaunch)
        return
    args = installer_args(installer, scope or install_scope(), relaunch)
    log.info("launching installer: %s", " ".join(args))
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, creationflags=flags, close_fds=True)  # noqa: S603 - verified download
