"""Where this Jarvis is installed: the folder that holds ml\\, data\\ and the programs."""
from __future__ import annotations

import os
import sys
from pathlib import Path


#: The names of Jarvis' own programs differ only in the ending.
EXE = ".exe" if os.name == "nt" else ""
SETUP = "JarvisSetup.exe" if os.name == "nt" else "./JarvisSetup"


def plain_environment() -> None:
    """Packaged for Linux, the loader sets LD_LIBRARY_PATH to the libraries inside the program. Git, Python, a browser or the
    engine started from here would then load those instead of the system's. Jarvis itself has loaded its own by now."""
    if os.name != "nt" and getattr(sys, "frozen", False):
        before = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        os.environ.pop("LD_LIBRARY_PATH", None)
        if before:
            os.environ["LD_LIBRARY_PATH"] = before


def install_root() -> Path:
    """From source: the project folder. Packaged: the program unpacks itself to a temporary folder, so the code's own
    place says nothing; the launcher names the real one in JARVIS_ROOT, else it is the folder of the exe."""
    named = os.environ.get("JARVIS_ROOT")
    if named and getattr(sys, "frozen", False):
        return Path(named)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]
