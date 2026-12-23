"""Where this Jarvis is installed: the folder that holds ml\\, data\\ and the programs."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def install_root() -> Path:
    """From source: the project folder. Packaged: the program unpacks itself to a temporary folder, so the code's own
    place says nothing; the launcher names the real one in JARVIS_ROOT, else it is the folder of the exe."""
    named = os.environ.get("JARVIS_ROOT")
    if named and getattr(sys, "frozen", False):
        return Path(named)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]
