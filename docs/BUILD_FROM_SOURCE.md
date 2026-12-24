# Build from source

For Linux, read [LINUX.md](LINUX.md#build-from-source). On Windows you need [Python 3.12](https://www.python.org/downloads/) and Git.

```powershell
git clone https://github.com/YashCBtech2024/Jarvis
cd Jarvis
```

```powershell
py -3.12 -m venv .venv; .venv\Scripts\python -m pip install -r requirements.txt
```

## Run

```powershell
.venv\Scripts\python -m installer
```

This is Jarvis Setup; it installs the engine and the model into `ml\` of this folder. Then:

```powershell
.venv\Scripts\python run_jarvis.py --desktop
```

Without `--desktop` it runs in the terminal, in the current folder. From source, your data is in `%USERPROFILE%\.jarvis` unless `JARVIS_HOME` says otherwise.

## Test

```powershell
.venv\Scripts\python -m pip install -r requirements-dev.txt; .venv\Scripts\python -m pytest -q
```

It takes about half an hour. The tests need neither the model nor the internet. Tests for parts that are not there (Playwright, the real desktop, live web pages) are skipped. The benchmarks in `bench/` do need the model.

## Build the programs and packages

```powershell
.venv\Scripts\python packaging\build.py --model ml\models\qwen3.5-4b-instruct-q4_k_m.gguf
```

The result is in `dist\release`: the ZIP packages, `JarvisSetup-3.0.0.exe`, the parts of the model and `SHA256SUMS.txt`.
The programs are not bit-for-bit reproducible, because PyInstaller writes times into them.

## Change the parts Setup installs

Setup fetches the language model from this repository's release. For a fork, change those two addresses too.

Edit `installer/components.json`: address (a fixed version, never "latest"), exact size and SHA-256. `tests/test_installer.py` checks the list and the behaviour against a local server that fails on purpose.
