"""The work behind Jarvis Setup, without any window: what is there, what is missing, download, check, unpack, test.

Nothing is downloaded by looking. `install()` is called only with the components the user chose.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

RECORD = "ml/components.json"           # what Setup installed, with the checksum of every file
DOWNLOADS = "ml/downloads"
SPARE = 500_000_000                     # disk space that is left free
BLOCK = 1 << 20
TRIES = 6
QUIET = {"creationflags": 0x08000000} if os.name == "nt" else {}

Progress = Callable[[str, int, int], None]          # what, done, of


class Problem(Exception):
    """Something the user can read and act on."""


class Cancelled(Exception):
    pass


@dataclass
class Component:
    id: str
    name: str
    required: bool
    what: str
    without: str
    licence: str
    source: str
    files: list[dict[str, Any]]
    to: str = ""
    needs: list[str] = field(default_factory=list)
    unpacked: int = 0
    kind: str = "files"
    suggest: str = ""
    test: str = ""
    after: list[str] = field(default_factory=list)
    parts_of: dict[str, Any] | None = None
    system_files: list[str] = field(default_factory=list)

    @property
    def download(self) -> int:
        return sum(f["size"] for f in self.files)


def here() -> Path:
    return Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parent.parent) / "installer"


def load(path: Path | None = None) -> list[Component]:
    data = json.loads((path or here() / "components.json").read_text(encoding="utf-8"))
    return [Component(**c) for c in data["components"]]


def size(n: float) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def digest(path: Path, tell: Callable[[int], None] | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(8 * BLOCK):
            h.update(block)
            if tell:
                tell(len(block))
    return h.hexdigest()


# -- what is there ------------------------------------------------------------------------------

def absent(root: Path, c: Component) -> list[str]:
    """The files of this component that are not there or have the wrong size."""
    if c.kind == "system":
        system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        return [n for n in c.system_files if not (system / n).is_file()]
    sizes = {f["name"]: f["size"] for f in [*c.files, *([c.parts_of] if c.parts_of else [])]}
    out = []
    for name in c.needs:
        path = root / c.to / name
        if not path.is_file() or path.stat().st_size != sizes.get(path.name, path.stat().st_size) or not path.stat().st_size:
            out.append(os.path.normpath(os.path.join(c.to, name)))
    return out


def has_nvidia() -> bool:
    exe = shutil.which("nvidia-smi") or str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe")
    try:
        r = subprocess.run([exe, "--query-gpu=name", "--format=csv,noheader"], capture_output=True, text=True, timeout=20, **QUIET)
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def record(root: Path) -> dict[str, Any]:
    try:
        return json.loads((root / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def damaged(root: Path, tell: Progress = lambda *_: None) -> list[str]:
    """Installed files whose content is no longer what Setup wrote. Reads every byte, so it takes a while."""
    known = [(name, f) for c in record(root).values() for name, f in c["files"].items()]
    total, done, out = sum(f["size"] for _, f in known), 0, []
    for name, f in known:
        path = root / name
        tell(f"Checking {path.name}", done, total)
        if not path.is_file() or path.stat().st_size != f["size"] or digest(path) != f["sha256"]:
            out += [name] if name not in out else []
        done += f["size"]
    return out


def owner_of(root: Path, name: str) -> list[str]:
    return [cid for cid, c in record(root).items() if name in c["files"]]


def space_needed(root: Path, chosen: list[Component]) -> int:
    """Most that is on the disk at one time beyond what is there now: files kept, plus archives until they are unpacked."""
    kept, archives = 0, 0
    for c in chosen:
        kept += c.unpacked + sum(f["size"] for f in c.files if not f.get("unpack") and c.kind != "system")
        archives = max(archives, sum(f["size"] for f in c.files if f.get("unpack") or c.kind == "system"))
        archives = max(archives, c.files[-1]["size"] if c.parts_of else 0)
    have = sum(p.stat().st_size for p in (root / DOWNLOADS).glob("*") if p.is_file()) if (root / DOWNLOADS).is_dir() else 0
    return max(0, kept + archives - have)


def space_free(root: Path) -> int:
    d = root
    while not d.exists():
        d = d.parent
    return shutil.disk_usage(d).free


# -- download -----------------------------------------------------------------------------------

def _allowed(url: str) -> bool:
    return url.startswith("https://") or url.startswith("http://127.0.0.1:")          # the second: tests


def fetch(f: dict[str, Any], folder: Path, tell: Progress, stop: Callable[[], bool], wait: float = 2.0) -> Path:
    """One file, whole and checked. An interrupted download goes on where it stopped, also after a restart."""
    if not _allowed(f["url"]):
        raise Problem(f"{f['name']}: only https addresses are used, not {f['url']}")
    folder.mkdir(parents=True, exist_ok=True)
    target, part = folder / f["name"], folder / (f["name"] + ".partial")
    if target.is_file() and _right(target, f):
        return target
    label, why, fresh = f"Downloading {f['name']}", "", 0
    for attempt in range(TRIES):
        if stop():
            raise Cancelled
        have = part.stat().st_size if part.is_file() else 0
        if f.get("sha256") and have > f["size"]:
            part.unlink()
            have = 0
        try:
            if not f.get("sha256") or have < f["size"]:
                if not f.get("sha256"):                      # its size is not known exactly: never resumed
                    have = 0
                _stream(f, part, have, label, tell, stop)
            if _right(part, f):
                os.replace(part, target)
                return target
            why = "the file that arrived is not the expected one (wrong checksum)"
            part.unlink(missing_ok=True)
            fresh += 1
            if fresh >= 2:
                break
        except urllib.error.HTTPError as exc:
            why = f"the server answered {exc.code}"
            if exc.code == 416:
                part.unlink(missing_ok=True)
            elif exc.code in (401, 403, 404, 410):
                break
        except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError, EOFError) as exc:
            why = f"the connection failed ({getattr(exc, 'reason', None) or exc or type(exc).__name__})"
        except OSError as exc:
            raise Problem(f"{f['name']} could not be written: {exc}") from exc
        for _ in range(int(wait * 2 ** attempt * 10)):
            if stop():
                raise Cancelled
            tell(f"{label}: {why}. Trying again", have, f["size"])
            time.sleep(0.1)
    raise Problem(f"{f['name']} could not be downloaded: {why}. What has arrived is kept; start Setup again to go on.\nAddress: {f['url']}")


def _stream(f: dict[str, Any], part: Path, have: int, label: str, tell: Progress, stop: Callable[[], bool]) -> None:
    ask = urllib.request.Request(f["url"], headers={"User-Agent": "JarvisSetup", **({"Range": f"bytes={have}-"} if have else {})})
    with urllib.request.urlopen(ask, timeout=60) as r:
        if have and r.status != 206:                     # the server sends the whole file again
            have = 0
        exact = bool(f.get("sha256"))
        whole = f["size"] if exact else int(r.headers.get("Content-Length") or f["size"])
        limit = whole if exact else max(whole, f["size"]) * 4
        with open(part, "ab" if have else "wb") as out:
            while block := r.read(BLOCK):
                if stop():
                    raise Cancelled
                have += len(block)
                if have > limit:
                    raise EOFError("more data than expected")
                out.write(block)
                tell(label, have, whole)
        if have < whole:
            raise EOFError("the connection ended early")


def _right(path: Path, f: dict[str, Any]) -> bool:
    if f.get("sha256"):
        return path.stat().st_size == f["size"] and digest(path) == f["sha256"]
    return signed_by(path, f["signer"])


def signed_by(path: Path, signer: str) -> bool:
    """Whether Windows finds a valid signature of this company on the file."""
    script = "$s = Get-AuthenticodeSignature -LiteralPath $env:JARVIS_FILE; \"$($s.Status)|$($s.SignerCertificate.Subject)\""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "JARVIS_FILE": str(path)}, **QUIET)
    except (OSError, subprocess.SubprocessError):
        return False
    status, _, subject = r.stdout.strip().partition("|")
    return status == "Valid" and f"O={signer}," in subject + ","


# -- putting it in place ------------------------------------------------------------------------

def unpack(archive: Path, wanted: list[str], target: Path) -> list[Path]:
    """The wanted files, without their folders. Each is complete before it replaces an older one."""
    target.mkdir(parents=True, exist_ok=True)
    out = []
    try:
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                name = PurePosixPath(info.filename.replace("\\", "/")).name
                if info.is_dir() or not name or ":" in name or not any(fnmatch.fnmatch(name.lower(), w.lower()) for w in wanted):
                    continue
                new = target / (name + ".new")
                with z.open(info) as a, open(new, "wb") as b:
                    shutil.copyfileobj(a, b, BLOCK)
                _replace(new, target / name)
                out.append(target / name)
    except zipfile.BadZipFile as exc:
        raise Problem(f"{archive.name} is damaged: {exc}") from exc
    if not out:
        raise Problem(f"{archive.name} holds none of the expected files")
    return out


def _replace(new: Path, old: Path) -> None:
    try:
        os.replace(new, old)
    except PermissionError as exc:
        new.unlink(missing_ok=True)
        raise Problem(f"{old.name} is in use. Close Jarvis and try again.") from exc


def join(first: Path, others: list[Path], whole: dict[str, Any], target: Path, tell: Progress) -> Path:
    """One file from its parts. The first part itself grows, so that the disk never holds the file twice."""
    target.parent.mkdir(parents=True, exist_ok=True)
    growing = target.with_name(target.name + ".joining")
    os.replace(first, growing)
    with open(growing, "ab") as out:
        for p in others:
            with open(p, "rb") as fh:
                shutil.copyfileobj(fh, out, 8 * BLOCK)
    done = 0

    def more(n: int) -> None:
        nonlocal done
        done += n
        tell(f"Checking {target.name}", done, whole["size"])
    if growing.stat().st_size != whole["size"] or digest(growing, more) != whole["sha256"]:
        growing.unlink()
        raise Problem(f"{target.name} is not right after joining its parts. The parts were removed; start Setup again to download them once more.")
    _replace(growing, target)
    for p in others:
        p.unlink(missing_ok=True)
    return target


def install(root: Path, c: Component, tell: Progress = lambda *_: None, stop: Callable[[], bool] = lambda: False, wait: float = 2.0) -> None:
    folder = root / DOWNLOADS
    got = [fetch(f, folder, tell, stop, wait) for f in c.files]
    if stop():
        raise Cancelled
    if c.kind == "system":
        run_system_installer(got[0])
        if absent(root, c):
            raise Problem(f"{c.name} was not installed. Run {got[0]} yourself, then start Setup again.")
        got[0].unlink(missing_ok=True)
        return
    placed: list[Path] = []
    if c.parts_of:
        placed.append(join(got[0], got[1:], c.parts_of, root / c.to / c.parts_of["name"], tell))
    else:
        for f, path in zip(c.files, got):
            target = root / f.get("to", c.to)
            if f.get("unpack"):
                tell(f"Unpacking {path.name}", 0, 0)
                placed += unpack(path, f["unpack"], target)
                path.unlink(missing_ok=True)
            else:
                target.mkdir(parents=True, exist_ok=True)
                _replace(path, target / f["name"])
                placed.append(target / f["name"])
    known = {f["name"]: f["sha256"] for f in [*c.files, *([c.parts_of] if c.parts_of else [])] if f.get("sha256")}
    files = {p.relative_to(root).as_posix(): {"size": p.stat().st_size, "sha256": known.get(p.name) or digest(p)} for p in placed}
    all_ = record(root)
    for other in all_.values():                         # a later component may replace files of an earlier one
        for name in set(other["files"]) & set(files):
            other["files"][name] = files[name]
    all_[c.id] = {"name": c.name, "licence": c.licence, "source": c.source, "installed": time.strftime("%Y-%m-%d %H:%M:%S"), "files": files}
    new = root / (RECORD + ".new")
    new.write_text(json.dumps(all_, indent=1), encoding="utf-8")
    os.replace(new, root / RECORD)
    if absent(root, c):
        raise Problem(f"{c.name} is not complete after installing: {', '.join(absent(root, c))}")


def run_system_installer(path: Path) -> None:
    """Windows asks for administrator rights itself."""
    script = "$p = Start-Process -FilePath $env:JARVIS_FILE -ArgumentList '/install','/passive','/norestart' -Verb RunAs -Wait -PassThru; exit $p.ExitCode"
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env={**os.environ, "JARVIS_FILE": str(path)}, **QUIET)
    if r.returncode not in (0, 1638, 3010):             # done, a newer one is there, done after a restart
        raise Problem(f"The Microsoft installer ended with code {r.returncode}. Without it the inference engine cannot start.")


# -- does it work -------------------------------------------------------------------------------

def _runs(exe: Path, *args: str, find: str = "") -> str:
    """'' when the program runs and says `find`, else what is wrong."""
    try:
        r = subprocess.run([str(exe), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, cwd=exe.parent, **QUIET)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{exe.name} did not run: {exc}"
    said = r.stdout + r.stderr
    if r.returncode & 0xFFFFFFFF == 0xC0000135:
        return f"{exe.name} did not run: a Windows library is missing"
    return "" if (find.lower() in said.lower() if find else r.returncode == 0) else f"{exe.name} answered unexpectedly: {said.strip()[-300:]}"


def test(root: Path, c: Component) -> str:
    """'' when the component works."""
    run = root / "ml" / "runtime" / "llama-server.exe"
    if c.test == "engine":
        return _runs(run, "--version")
    if c.test == "gpu":
        return "" if not _runs(run, "--list-devices", find="CUDA0") else "no NVIDIA card was found by the engine; it will use the processor (a newer driver may help)"
    if c.test == "voice":
        return _runs(root / "ml" / "voice" / "runtime" / "whisper-cli.exe", "--help", find="usage")
    if c.test == "images":
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{run.parent}{os.pathsep}{old}"            # it shares the CUDA libraries of the engine
        try:
            return _runs(root / "ml" / "imagegen" / "runtime" / "sd-server.exe", "--help", find="usage")
        finally:
            os.environ["PATH"] = old
    return ""


def try_model(root: Path, tell: Progress = lambda *_: None, stop: Callable[[], bool] = lambda: False, limit: float = 300) -> str:
    """Start the engine with the model, and let it answer once. '' when it does."""
    model = next((c.parts_of["name"] for c in load() if c.id == "model"), "")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    exe = root / "ml" / "runtime" / "llama-server.exe"
    log = root / "ml" / "setup-test.log"
    with open(log, "wb") as out:
        p = subprocess.Popen([str(exe), "-m", str(root / "ml" / "models" / model), "--host", "127.0.0.1", "--port", str(port), "-c", "2048", "-ngl", "99"],
                             stdout=out, stderr=out, stdin=subprocess.DEVNULL, cwd=exe.parent, **QUIET)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base, began = f"http://127.0.0.1:{port}", time.monotonic()
    try:
        while time.monotonic() - began < limit:
            if stop():
                raise Cancelled
            if p.poll() is not None:
                return f"the engine stopped while loading the model (code {p.returncode}); see {log}"
            tell("Loading the model for a first answer", 0, 0)
            try:
                with direct.open(f"{base}/health", timeout=3) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(0.5)
        else:
            return f"the model was not ready after {limit:.0f} seconds; see {log}"
        body = {"messages": [{"role": "user", "content": "What is 2 + 3? Answer with the number only."}], "max_tokens": 16, "temperature": 0,
                "chat_template_kwargs": {"enable_thinking": False}}
        ask = urllib.request.Request(f"{base}/v1/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with direct.open(ask, timeout=limit) as r:
            said = json.load(r)["choices"][0]["message"].get("content") or ""
        return "" if "5" in said else f"the model answered unexpectedly: {said[:100]!r}"
    except (OSError, ValueError, KeyError) as exc:
        return f"the model did not answer: {exc}"
    finally:
        p.kill()
        p.wait()


# -- the program itself -------------------------------------------------------------------------

def place_program(root: Path, payload: Path) -> list[str]:
    """The files of Jarvis itself into the folder. The user's own files (data\\, settings, models) are not in the payload and stay."""
    root.mkdir(parents=True, exist_ok=True)
    out = []
    with zipfile.ZipFile(payload) as z:
        for info in z.infolist():
            rel = PurePosixPath(info.filename)
            if info.is_dir():
                continue
            if rel.is_absolute() or ".." in rel.parts or ":" in info.filename or rel.parts[0].lower() == "data":
                raise Problem(f"unexpected name in the package: {info.filename}")
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            new = target.with_name(target.name + ".new")
            with z.open(info) as a, open(new, "wb") as b:
                shutil.copyfileobj(a, b, BLOCK)
            _replace(new, target)
            out.append(rel.as_posix())
    return out


def shortcut(root: Path) -> str:
    script = root / "packaging" / "install_shortcuts.ps1"
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], capture_output=True, text=True, **QUIET)
    return "" if r.returncode == 0 else (r.stderr.strip() or "the shortcuts could not be made")[:300]
