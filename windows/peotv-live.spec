# PyInstaller spec for the Windows app. Run through windows/build.ps1.
# One-folder build (fast start-up); windows/installer.iss packs it into a setup.exe.
import os
import re

from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct,
                                                 StringTable, VarFileInfo, VarStruct,
                                                 VSVersionInfo)

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
with open(os.path.join(ROOT, "peolive_core.py"), encoding="utf-8") as f:
    VERSION = re.search(r'^__version__ = "([^"]+)"', f.read(), re.M).group(1)
NUMS = tuple(int(n) for n in (VERSION.split(".") + ["0"] * 4)[:4])

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=NUMS, prodvers=NUMS),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("FileDescription", "PEO Live TV"),
            StringStruct("ProductName", "PEO Live TV"),
            StringStruct("FileVersion", VERSION),
            StringStruct("ProductVersion", VERSION),
            StringStruct("InternalName", "PEOLiveTV"),
            StringStruct("OriginalFilename", "PEOLiveTV.exe"),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
    ],
)

a = Analysis(
    [os.path.join(ROOT, "peolive_win.py")],
    pathex=[ROOT],
    datas=[
        (os.path.join(ROOT, "ui", "app.html"), "ui"),
        (os.path.join(ROOT, "ui", "hls.min.js"), "ui"),
        (os.path.join(ROOT, "ui", "desktop.js"), "ui"),
        (os.path.join(ROOT, "icons", "peotv-live.ico"), "."),
    ],
    # pywebview picks its back end at run time, so name it explicitly.
    hiddenimports=["webview.platforms.winforms", "webview.platforms.edgechromium", "clr"],
    excludes=["tkinter", "PyQt5", "PyQt6", "PySide2", "PySide6", "qtpy", "gi",
              "webview.platforms.qt", "webview.platforms.gtk", "webview.platforms.cocoa",
              "webview.platforms.cef", "webview.platforms.android", "webview.platforms.mshtml"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PEOLiveTV",
    icon=os.path.join(ROOT, "icons", "peotv-live.ico"),
    version=version_info,
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="PEOLiveTV", upx=False)
