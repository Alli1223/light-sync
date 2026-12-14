# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build for Windows and Linux: one folder with light-sync (GUI) and
light-sync-cli (CLI) sharing the same runtime.

    pyinstaller packaging/lightsync.spec --noconfirm

Set LIGHTSYNC_VERSION (e.g. 0.8.0 or 0.8.0.17) to stamp the build version.
"""

import os
import re
import sys

from PyInstaller.utils.hooks import collect_submodules

IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))  # noqa: F821 - provided by PyInstaller
ICON = os.path.join(SPECPATH, "lightsync.ico")  # noqa: F821

with open(os.path.join(ROOT, "lightsync", "__init__.py"), encoding="utf-8") as fh:
    base_version = re.search(r'__version__ = "([^"]+)"', fh.read()).group(1)
version = os.environ.get("LIGHTSYNC_VERSION") or base_version
nums = [int(n) for n in re.findall(r"\d+", version)][:4]
nums += [0] * (4 - len(nums))

os.makedirs(workpath, exist_ok=True)  # noqa: F821

version_file = None
if IS_WIN:
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VarFileInfo,
        VarStruct,
        VSVersionInfo,
    )

    version_info = VSVersionInfo(
        ffi=FixedFileInfo(filevers=tuple(nums), prodvers=tuple(nums)),
        kids=[
            StringFileInfo([
                StringTable("040904B0", [
                    StringStruct("CompanyName", "LightSync"),
                    StringStruct("FileDescription", "LightSync - screen sync for ESPHome and Philips Hue lights"),
                    StringStruct("FileVersion", version),
                    StringStruct("InternalName", "LightSync"),
                    StringStruct("OriginalFilename", "light-sync.exe"),
                    StringStruct("ProductName", "LightSync"),
                    StringStruct("ProductVersion", version),
                ])
            ]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )
    version_file = os.path.join(workpath, "version_info.txt")  # noqa: F821
    with open(version_file, "w", encoding="utf-8") as fh:
        fh.write(str(version_info))

# The app reads its exact build version from this module (lightsync/__init__.py),
# which is what the updater compares against the latest release.
with open(os.path.join(workpath, "lightsync_build.py"), "w", encoding="utf-8") as fh:  # noqa: F821
    fh.write(f'VERSION = "{version}"\n')

# aioesphomeapi and zeroconf import parts of themselves dynamically (and ship
# compiled extension modules), so collect them wholesale.  The Hue Entertainment
# stream's DTLS (lightsync.lights.dtls) only needs cryptography's AES-GCM, which
# aioesphomeapi already uses; PyInstaller's cryptography hook bundles it.
hidden = (
    collect_submodules("aioesphomeapi")
    + collect_submodules("zeroconf")
    + collect_submodules("lightsync")
    + (collect_submodules("jeepney") if IS_LINUX else [])
    + ["lightsync_build"]
)

# The World of Warcraft addon, for Settings -> Game effects -> Install WoW addon
# (lightsync/wow_install.py finds it at _internal/integrations/wow/LightSync).
# installer.iss also copies it to "<app>/WoW addon/LightSync" for manual installs.
addon_datas = [(os.path.join(ROOT, "integrations", "wow", "LightSync"), os.path.join("integrations", "wow", "LightSync"))]

# Qt modules we never use; keeps the bundle and installer small.
excludes = [
    "tkinter",
    "pytest",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.Qt3DCore",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtSql",
    "PySide6.QtDesigner",
    "PySide6.QtTest",
]


def analysis(script, datas=()):
    return Analysis(  # noqa: F821
        [os.path.join(SPECPATH, script)],  # noqa: F821
        pathex=[ROOT, workpath],  # noqa: F821 - workpath holds lightsync_build.py
        datas=list(datas),
        hiddenimports=hidden,
        excludes=excludes,
        noarchive=False,
    )


gui = analysis("lightsync_gui.py", addon_datas)
cli = analysis("lightsync_cli.py")

# Files Qt's hooks pull in that a QPainter/Widgets app doesn't need: the 20 MB
# software OpenGL fallback, QML/Quick and PDF (dragged in by plugins), and
# translations (the UI is English).
DROP = re.compile(
    r"(opengl32sw\.dll|(?:lib)?Qt6(Quick|Qml|QmlModels|QmlMeta|QmlWorkerScript|Pdf|VirtualKeyboard)\w*\.(?:dll|so[\d.]*)"
    r"|[\\/]translations[\\/]|[\\/]qml[\\/]|(?:lib)?qpdf\.(?:dll|so)|(?:lib)?qtvirtualkeyboardplugin\.(?:dll|so))",
    re.IGNORECASE,
)

# On Linux, system libraries must come from the host so Qt's Wayland/EGL/X11
# plugins match the host graphics driver and PortalBackend's ctypes GStreamer
# calls load the host's PipeWire/GStreamer plugins without GLib ABI conflicts.
LINUX_HOST_LIBS = re.compile(
    r"(?:^|[\\/])lib("
    r"glib-2\.0|gobject-2\.0|gmodule-2\.0|gio-2\.0|gthread-2\.0"
    r"|gstreamer-1\.0|gst\w+-1\.0|pipewire-0\.3"
    r"|dbus-1|wayland-\w+|EGL|GL|GLX|GLdispatch|drm|gbm"
    r"|xcb(?:-\w+)?|X11(?:-\w+)?|xkbcommon(?:-\w+)?"
    r"|fontconfig|freetype|stdc\+\+|gcc_s"
    r")\.so(?:\.|$)"
)


def _trim(toc):
    out = [entry for entry in toc if not DROP.search(entry[0])]
    if IS_LINUX:
        out = [entry for entry in out if not LINUX_HOST_LIBS.search(entry[0])]
    return out


for a in (gui, cli):
    a.binaries = _trim(a.binaries)
    a.datas = _trim(a.datas)

gui_exe = EXE(  # noqa: F821
    PYZ(gui.pure),  # noqa: F821
    gui.scripts,
    [],
    exclude_binaries=True,
    name="light-sync",  # installer.iss MyAppExe
    console=False,
    icon=ICON if IS_WIN else None,
    version=version_file,
    upx=False,
)
cli_exe = EXE(  # noqa: F821
    PYZ(cli.pure),  # noqa: F821
    cli.scripts,
    [],
    exclude_binaries=True,
    name="light-sync-cli",
    console=True,
    icon=ICON if IS_WIN else None,
    version=version_file,
    upx=False,
)
COLLECT(  # noqa: F821
    gui_exe,
    cli_exe,
    gui.binaries,
    gui.datas,
    cli.binaries,
    cli.datas,
    name="LightSync",
    upx=False,
)
