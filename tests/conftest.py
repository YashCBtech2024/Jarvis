import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis.config import Config, DEFAULTS  # noqa: E402
from jarvis.tools.base import ToolContext  # noqa: E402


@pytest.fixture
def project(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        "def greet(name):\n    return f'hi {name}'\n\n\ndef farewell(name):\n    return 'bye'\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("# Demo\n\nA demo project.\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.py").write_text("should_be_ignored = 1\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def config(project, monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jarvis-home"))
    return Config(dict(DEFAULTS), project)


@pytest.fixture
def ctx(config, project):
    return ToolContext(config=config, project_root=project)
