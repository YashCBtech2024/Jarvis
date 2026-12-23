"""Builds everything a release consists of. Run it from the project folder with the Python that has requirements-dev.txt.

    python packaging/build.py [--model ml/models/qwen3.5-4b-instruct-q4_k_m.gguf] [--out dist/release]

    Jarvis.exe, JarvisDesktop.exe, JarvisSetup.exe
    Jarvis-3.0-Portable.zip        the programs with their documents
    JarvisSetup-3.0.0.exe          the same, as one installer
    Jarvis-3.0-Dependencies.zip    llama.cpp (processor) and whisper.cpp with its base model, for a computer that cannot download them
    <model>.part1, .part2          only with --model: GitHub takes at most 2 GiB per file
    SHA256SUMS.txt
"""
from __future__ import annotations

import argparse
import importlib.metadata as meta
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from installer import engine  # noqa: E402

VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "jarvis" / "__init__.py").read_text(encoding="utf-8"))[1]
PROGRAM = ["README.md", "LICENSE", "CHANGELOG.md", "THIRD_PARTY_NOTICES.md", "settings.example.json", "Launch_Jarvis.bat", "Launch_Jarvis_Desktop.bat",
           "Backup_Jarvis.ps1", "Restore_Jarvis.ps1", "packaging/install_shortcuts.ps1", "ml/models/LICENSE-NOTICE.md"]
FOLDERS = ["docs", ".jarvis/skills"]
#: Everything that ends up inside the programs, for the licence texts.
BUNDLED = ["rich", "markdown-it-py", "mdurl", "Pygments", "prompt_toolkit", "wcwidth", "requests", "urllib3", "certifi", "idna", "charset-normalizer", "psutil",
           "pillow", "pypdfium2", "pywebview", "bottle", "proxy_tools", "typing_extensions", "pythonnet", "clr_loader", "cffi", "pycparser", "pyinstaller", "setuptools", "packaging"]


def freeze(spec: str, to: Path, **env: str) -> None:
    subprocess.run([sys.executable, "-m", "PyInstaller", str(ROOT / "packaging" / f"{spec}.spec"), "--distpath", str(to), "--workpath",
                    str(ROOT / "build" / (env.get("JARVIS_SETUP_NAME") or spec)), "--noconfirm", "--clean", "--log-level", "WARN"],
                   check=True, cwd=ROOT, env={**os.environ, **env})


def unlisted(exe: Path) -> set[str]:
    """Libraries inside the program that BUNDLED does not name, so whose licence would be missing."""
    from PyInstaller.archive.readers import CArchiveReader
    archive, tops = CArchiveReader(str(exe)), set()
    for name, entry in archive.toc.items():
        tops |= {m.split(".")[0] for m in archive.open_embedded_archive(name).toc} if entry[-1] == "z" else set()
    owners, plain = meta.packages_distributions(), lambda s: re.sub(r"[-_.]+", "-", s).lower()
    return {plain(d) for t in tops for d in owners.get(t, [])} - {plain(b) for b in BUNDLED}


def licences(to: Path) -> None:
    """The licence text of every part that is inside the programs or the dependency package."""
    shutil.rmtree(to, ignore_errors=True)
    to.mkdir(parents=True)
    for f in (ROOT / "packaging" / "licences").iterdir():
        shutil.copy2(f, to / f.name)
    shutil.copy2(Path(sys.base_prefix) / "LICENSE.txt", to / "Python-LICENSE.txt")
    for name in BUNDLED:
        d = meta.distribution(name)
        texts = [p for p in d.files or [] if re.match(r"(licen[sc]e|copying|notice|authors)", Path(str(p)).name, re.I) or "licenses/" in str(p).replace("\\", "/")]
        texts = [p for p in texts if ".dist-info" in str(p)]
        if not texts and not (to / f"{name}-LICENSE.txt").is_file():
            raise SystemExit(f"no licence text found for {name} {d.version}: put it into packaging/licences/{name}-LICENSE.txt")
        for n, p in enumerate(texts):
            shutil.copy2(d.locate_file(p), to / f"{name}-{d.version}-{n}-{Path(str(p)).stem}.txt")


def pack(target: Path, files: list[tuple[Path, str]]) -> None:
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path, name in files:
            z.write(path, name)


def under(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def dependencies(work: Path, texts: Path) -> list[tuple[Path, str]]:
    parts = {c.id: c for c in engine.load()}
    shutil.rmtree(work / "deps", ignore_errors=True)
    for cid in ("engine", "voice"):
        c = parts[cid]
        for f in c.files:
            got = engine.fetch(f, work / "downloads", lambda *_: None, lambda: False)
            target = work / "deps" / f.get("to", c.to)
            if f.get("unpack"):
                engine.unpack(got, f["unpack"], target)
            else:
                target.mkdir(parents=True, exist_ok=True)
                shutil.copy2(got, target / f["name"])
    wanted = [texts / n for n in ("llama.cpp-whisper.cpp-LICENSE.txt", "LLVM-OpenMP-LICENSE.txt", "SDL2-LICENSE.txt")]
    return [(p, p.relative_to(work / "deps").as_posix()) for p in under(work / "deps")] + [(p, f"licences/dependencies/{p.name}") for p in wanted]


def split(model: Path, out: Path) -> None:
    c = next(c for c in engine.load() if c.id == "model")
    with open(model, "rb") as fh:
        for f in c.files:
            left = f["size"]
            with open(out / f["name"], "wb") as part:
                while left:
                    block = fh.read(min(left, 8 << 20))
                    if not block:
                        raise SystemExit("the model is smaller than installer/components.json says")
                    part.write(block)
                    left -= len(block)
            if engine.digest(out / f["name"]) != f["sha256"]:
                raise SystemExit(f"{f['name']} is not the file installer/components.json describes")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", type=Path)
    p.add_argument("--out", type=Path, default=ROOT / "dist" / "release")
    args = p.parse_args()
    out, work = args.out.resolve(), ROOT / "build"
    gaps = [str(f) for f in [ROOT / "README.md", *under(ROOT / "docs")] if f.suffix == ".md" and "@@" in f.read_text(encoding="utf-8")]
    if gaps:
        raise SystemExit(f"unfinished documents: {', '.join(gaps)}")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    exes = work / "exes"
    for spec in ("Jarvis", "JarvisDesktop", "JarvisSetup"):
        print(f"building {spec}.exe", flush=True)
        freeze(spec, exes)
        if extra := unlisted(exes / f"{spec}.exe"):
            raise SystemExit(f"{spec}.exe contains {', '.join(sorted(extra))}: exclude them in the spec, or add them to BUNDLED and THIRD_PARTY_NOTICES.md")
    licences(work / "licences")
    program = ([(exes / f"{n}.exe", f"{n}.exe") for n in ("JarvisDesktop", "Jarvis", "JarvisSetup")] + [(ROOT / n, n) for n in PROGRAM]
               + [(f, f.relative_to(ROOT).as_posix()) for d in FOLDERS for f in under(ROOT / d)]
               + [(f, f"licences/{f.name}") for f in under(work / "licences")])
    print("packing", flush=True)
    pack(work / "program.zip", program)
    pack(out / "Jarvis-3.0-Portable.zip", [(path, f"Jarvis/{name}") for path, name in program])
    freeze("JarvisSetup", out, JARVIS_PAYLOAD=str(work / "program.zip"), JARVIS_SETUP_NAME=f"JarvisSetup-{VERSION}")
    pack(out / "Jarvis-3.0-Dependencies.zip", dependencies(work, work / "licences"))
    if args.model:
        print("splitting the model", flush=True)
        split(args.model, out)
        shutil.copy2(ROOT / "packaging" / "licences" / "Qwen3.5-LICENSE.txt", out)
    lines = [f"{engine.digest(f)}  {f.name}" for f in sorted(out.iterdir())]
    (out / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    for f in sorted(out.iterdir()):
        print(f"{f.stat().st_size:>13,}  {f.name}")


if __name__ == "__main__":
    main()
