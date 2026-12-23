"""Running a command that really ends: output in files, a working time limit, and the whole process tree stopped.

`subprocess.run(timeout=...)` ends only the shell. On Windows the program the shell started keeps the output pipe open,
and the call then waits for that program after all: eight runs of a script that opened a graph window, each with a limit
of 30 to 120 s, took 3,790 s, until the user closed the windows by hand.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import winjob


@dataclass
class Finished:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    seconds: float
    windows: list[str]                  # titles of windows the command had open when the time was up


def stop_tree(proc, job=None) -> None:
    """End a process and everything it started."""
    if job is not None and job.terminate():
        pass
    elif os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL)
    else:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _open_windows(pids: set[int]) -> list[str]:
    try:
        from .control import win32
        return [w.title for w in win32.windows() if w.pid in pids and w.title][:5]
    except Exception:
        return []


def run(argv: list[str], cwd: str, env: dict[str, str], timeout: float,
        progress: Callable[[float], None] | None = None) -> Finished:
    """Run to the end or to the limit. `progress(seconds)` is called about once a second; it may raise to stop the run."""
    started = time.monotonic()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        job = winjob.Group()
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                **({} if os.name == "nt" else {"start_new_session": True}))
        if not job.add(proc):
            job = None
        timed_out, titles, told = False, [], 0.0
        try:
            while True:
                try:
                    proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                spent = time.monotonic() - started
                if spent > timeout:
                    timed_out = True
                    titles = _open_windows(set(job.pids()) if job else {proc.pid})
                    stop_tree(proc, job)
                    break
                if progress is not None and spent - told >= 1:
                    told = spent
                    progress(spent)
        except BaseException:                      # cancelled: what it started must not live on
            stop_tree(proc, job)
            raise
        finally:
            if job is not None:
                job.close()
        texts = []
        for fh in (out, err):
            fh.seek(0)
            texts.append(fh.read().decode("utf-8", errors="replace").replace("\r\n", "\n"))
    return Finished(proc.returncode, texts[0], texts[1], timed_out, time.monotonic() - started, titles)


# -- `a && b` in Windows PowerShell, which does not know it ---------------------------------------------------------

def _split(text: str, seps: tuple[str, ...]) -> list[tuple[str, str]]:
    """(separator before the part, part), splitting only outside quotes and brackets."""
    out, quote, depth, start, i, last = [], "", 0, 0, 0, ""
    while i < len(text):
        c = text[i]
        if quote:
            if c == "`" and quote == '"':
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        elif depth <= 0:
            sep = next((s for s in seps if text.startswith(s, i)), "")
            if sep:
                out.append((last, text[start:i].strip()))
                last, i = sep, i + len(sep)
                start = i
                continue
        i += 1
    out.append((last, text[start:].strip()))
    return out


def powershell_chains(command: str) -> str:
    """`a && b || c` written so that Windows PowerShell 5.1 runs it with the meaning it has everywhere else."""
    if "@'" in command or '@"' in command or not re.search(r"&&|\|\|", command):
        return command
    done = []
    for sep, statement in _split(command, (";", "\n")):
        parts = _split(statement, ("&&", "||"))
        if len(parts) == 1 or not all(p for _, p in parts):
            done.append(statement)
            continue
        check = "$jarvisOk = $? -and ($null -eq $LASTEXITCODE -or $LASTEXITCODE -eq 0)"
        code = [f"$global:LASTEXITCODE = 0; {parts[0][1]}; {check}"]
        for op, part in parts[1:]:
            when = "$jarvisOk" if op == "&&" else "-not $jarvisOk"
            code.append(f"if ({when}) {{ $global:LASTEXITCODE = 0; {part}; {check} }}")
        code.append("if (-not $jarvisOk -and -not $LASTEXITCODE) { $global:LASTEXITCODE = 1 }")
        done.append("; ".join(code))
    return "; ".join(d for d in done if d)


# -- graphs without a window ----------------------------------------------------------------------------------------

_BACKEND = '''"""Matplotlib backend for programs Jarvis runs: plt.show() saves the figures instead of opening a window."""
import os, sys
from matplotlib.backend_bases import Gcf
from matplotlib.backends import backend_agg
FigureCanvas = backend_agg.FigureCanvasAgg
FigureManager = getattr(backend_agg, "FigureManager", None) or backend_agg.FigureManagerBase
_done = {}
def show(*args, **kwargs):
    script = os.path.splitext(os.path.basename(getattr(sys.modules.get("__main__"), "__file__", "") or "figure"))[0]
    for manager in Gcf.get_all_fig_managers():
        figure = manager.canvas.figure
        path = _done.get(id(figure))
        if path is None:
            n = len(_done) + 1
            path = os.path.abspath(os.path.join("figures", "%s-%d.png" % (script, n)))
            _done[id(figure)] = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        figure.savefig(path, dpi=130)
        print("[Jarvis saved the figure as %s (%d bytes); no window was opened]" % (path, os.path.getsize(path)), flush=True)
    if not kwargs.get("block") is False:
        Gcf.destroy_all()
'''


def headless_plots(env: dict[str, str]) -> dict[str, str]:
    """Let matplotlib programs started with `env` write their figures to files. A backend the user set stays."""
    if env.get("MPLBACKEND"):
        return env
    from .config import user_config_dir
    folder = Path(user_config_dir()) / "runtime" / "python"
    target = folder / "jarvis_plot_backend.py"
    try:
        if not target.is_file() or target.read_text(encoding="utf-8") != _BACKEND:
            folder.mkdir(parents=True, exist_ok=True)
            target.write_text(_BACKEND, encoding="utf-8")
    except OSError:
        env["MPLBACKEND"] = "Agg"
        return env
    env["MPLBACKEND"] = "module://jarvis_plot_backend"
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(folder), env.get("PYTHONPATH", "")) if p)
    return env
