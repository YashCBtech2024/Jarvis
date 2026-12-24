# PyInstaller spec for Jarvis.exe: the terminal agent and Jarvis Desktop in one launcher.
#
# Build (from the project folder), writing to a separate folder first:
#   python -m PyInstaller packaging\Jarvis.spec --distpath dist --workpath build\pyinstaller --noconfirm
# Then check dist\Jarvis.exe before replacing the Jarvis.exe beside ml\ and data\.
#
# The exe is only a launcher (see launcher.py): the model runtime, the weights and
# the user's data stay in the folder beside it and are never bundled.
#   Jarvis.exe               terminal, as before
#   Jarvis.exe --desktop     the desktop window (Edge app mode, or pywebview if bundled)

import os

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

# read_pdf (PDF.md) needs pypdfium2 and its PDFium DLL, when installed.
pdf_datas, pdf_bins, pdf_hidden = [], [], []
for pkg in ("pypdfium2", "pypdfium2_raw", "pypdfium2_cfg"):
    try:
        d, b, h = collect_all(pkg)
    except Exception:
        continue
    pdf_datas += d
    pdf_bins += b
    pdf_hidden += h

a = Analysis(
    [os.path.join(ROOT, "launcher.py")],
    pathex=[ROOT],
    # The desktop's web interface is served from inside the package.
    datas=[(os.path.join(ROOT, "jarvis", "desktop", "web"), os.path.join("jarvis", "desktop", "web"))]
    + pdf_datas,
    binaries=pdf_bins,
    # Commands, tools and providers are found by name at run time.
    hiddenimports=collect_submodules("jarvis") + pdf_hidden,
    # readline and gdbm are GPL libraries on Linux and are not needed
    excludes=["readline", "gdbm", "_gdbm", "_dbm", "tkinter", "matplotlib", "numpy", "pandas", "torch", "pytest", "jinja2", "markupsafe", "flask", "werkzeug", "PyInstaller", "pefile", "altgraph", "win32ctypes"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="Jarvis",
    console=True,
    upx=False,
    runtime_tmpdir=None,
)
