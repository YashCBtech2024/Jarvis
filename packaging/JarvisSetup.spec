# PyInstaller spec for JarvisSetup.exe: finds out what is missing, asks, downloads, checks (installer/).
#
# Built twice by packaging/build.py: once small, for the folder of Jarvis itself, and once with the whole program inside
# (JARVIS_PAYLOAD names the ZIP), which is the installer people download.

import os

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
payload = os.environ.get("JARVIS_PAYLOAD", "")

a = Analysis(
    [os.path.join(ROOT, "packaging", "setup_entry.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "installer", "components.json"), "installer"), (os.path.join(ROOT, "packaging", "jarvis.png"), "packaging")] + ([(payload, "payload")] if payload else []),
    excludes=["readline", "gdbm", "_gdbm", "_dbm", "jarvis", "matplotlib", "numpy", "pandas", "torch", "pytest", "PIL", "webview", "clr", "rich", "prompt_toolkit", "requests", "psutil"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=os.environ.get("JARVIS_SETUP_NAME", "JarvisSetup"),
    icon=os.path.join(ROOT, "packaging", "jarvis.ico"),
    console=False,
    upx=False,
    runtime_tmpdir=None,
)
