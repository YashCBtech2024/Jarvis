"""Entry point for the packaged Jarvis.exe.

The executable is only a launcher. The AI system is the whole folder: the
inference runtime in ml/runtime, the model weights in ml/models, the memory
database, the skills and the settings. Copying Jarvis.exe on its own gives
you a program with nothing to think with.

Everything is located relative to this file, so the folder can be moved to
another drive, renamed, or run from a USB stick without reconfiguration.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def app_root() -> Path:
    """The install folder, whether running frozen or from source."""
    if getattr(sys, "frozen", False):
        # PyInstaller onefile: sys.executable is Jarvis.exe at the root.
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


EXE = ".exe" if os.name == "nt" else ""


def main() -> int:
    root = app_root()
    from jarvis.install import plain_environment
    plain_environment()

    # Keep user data inside the install, never in Windows Temp, so that
    # backing up this folder really does back up everything.
    os.environ.setdefault("JARVIS_HOME", str(root / "data"))
    os.environ.setdefault("JARVIS_LLAMA_SERVER", str(root / "ml" / "runtime" / f"llama-server{EXE}"))

    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    missing = []
    if not (root / "ml" / "runtime" / f"llama-server{EXE}").is_file():
        missing.append(f"the inference runtime (ml/runtime/llama-server{EXE})")
    if not any(not f.name.lower().startswith("mmproj") for f in (root / "ml" / "models").glob("*.gguf")):
        missing.append("the model weights (ml/models/*.gguf)")
    if missing:
        print("Jarvis cannot start. This install is missing:")
        for m in missing:
            print("  -", m)
        print(f"\nJarvis{EXE} is only a launcher: the model and the runtime lie in the folder beside it.")
        print(f"Start JarvisSetup{EXE} in that folder. It says what it would download and asks first.")
        print(f"\nLooked in: {root}")
        return 1

    from jarvis.cli import main as cli_main

    return cli_main() or 0


if __name__ == "__main__":
    sys.exit(main())
