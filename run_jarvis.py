#!/usr/bin/env python
"""Launch Jarvis without installing it.

Runs the agent against whatever directory you are currently in, while importing
the package from wherever this file lives.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _check_dependencies() -> None:
    missing = []
    for module, package in (("rich", "rich"), ("prompt_toolkit", "prompt_toolkit"), ("requests", "requests")):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
    if missing:
        print("Jarvis needs these free packages:", ", ".join(missing))
        print(f"Install them with:\n    python -m pip install {' '.join(missing)}")
        raise SystemExit(1)


if __name__ == "__main__":
    _check_dependencies()
    from jarvis.cli import main

    raise SystemExit(main())
