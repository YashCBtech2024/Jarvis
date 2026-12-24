# PyInstaller spec for JarvisDesktop.exe: Jarvis in its own window, without a terminal (desktop_launcher.py, DESKTOP.md).
#
# Build from the project folder, with pywebview installed, into dist\ (never over Jarvis.exe, which has another name):
#   python -m PyInstaller packaging\JarvisDesktop.spec --distpath dist --workpath build\desktop --noconfirm
#
# Only the launcher, the backend and the interface are inside. The model runtime, the weights and the user's data stay in
# ml\ and data\ beside the exe.

import os

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

datas, binaries, hidden = [], [], []
for pkg in ("pypdfium2", "pypdfium2_raw", "pypdfium2_cfg", "webview"):
    try:
        d, b, h = collect_all(pkg)
    except Exception:
        continue
    datas += d
    binaries += b
    hidden += h

a = Analysis(
    [os.path.join(ROOT, "desktop_launcher.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "jarvis", "desktop", "web"), os.path.join("jarvis", "desktop", "web"))] + datas,
    binaries=binaries,
    hiddenimports=collect_submodules("jarvis") + hidden + (["clr"] if os.name == "nt" else []) + ["PIL.Image", "PIL.ImageOps", "PIL.PngImagePlugin",
                                                         "PIL.JpegImagePlugin", "PIL.WebPImagePlugin", "PIL.BmpImagePlugin",
                                                         "PIL.GifImagePlugin", "PIL.TiffImagePlugin"],
    excludes=["readline", "gdbm", "_gdbm", "_dbm", "tkinter", "matplotlib", "numpy", "pandas", "torch", "pytest", "jinja2", "markupsafe", "flask", "werkzeug", "PyInstaller", "pefile", "altgraph", "win32ctypes", "PyQt5", "PyQt6", "PySide2", "PySide6", "gi", "cefpython3"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="JarvisDesktop",
    icon=os.path.join(ROOT, "packaging", "jarvis.ico"),
    console=False,
    upx=False,
    runtime_tmpdir=None,
)
