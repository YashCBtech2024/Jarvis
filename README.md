# Jarvis 3.0

An assistant for coding, documents, engineering questions and everyday computer work that runs **on your own computer**, with Windows or Linux.
The language model, the speech recognition and the image generator are local programs. There is no account, no API key and no
subscription, and after the setup Jarvis works without the internet.

![Jarvis Desktop](docs/images/desktop.png)

## Download

GitHub holds the programs; everything large is downloaded by Setup, after you agree.

| | Windows 11 | Linux (Ubuntu 22.04 or as new) |
|---|---|---|
| **Installer: most people need only this** | [`JarvisSetup-3.0.0.exe`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/JarvisSetup-3.0.0.exe) | [`JarvisSetup-3.0.0-Linux-x64`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/JarvisSetup-3.0.0-Linux-x64) |
| The same without an installer | [`Jarvis-3.0-Portable.zip`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/Jarvis-3.0-Portable.zip) | [`Jarvis-3.0-Linux-x64.tar.gz`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/Jarvis-3.0-Linux-x64.tar.gz) |
| Engine and speech, for a computer without internet | [`Jarvis-3.0-Dependencies.zip`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/Jarvis-3.0-Dependencies.zip) | [`Jarvis-3.0-Dependencies-Linux-x64.tar.gz`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/Jarvis-3.0-Dependencies-Linux-x64.tar.gz) |
| Language model, for a computer without internet | [`part 1`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/qwen3.5-4b-instruct-q4_k_m.gguf.part1), [`part 2`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/qwen3.5-4b-instruct-q4_k_m.gguf.part2) | the same two files |
| Checksums | [`SHA256SUMS.txt`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/SHA256SUMS.txt) | [`SHA256SUMS-Linux.txt`](https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/SHA256SUMS-Linux.txt) |

All files are on the [release page](https://github.com/YashCBtech2024/Jarvis/releases/tag/v3.0.0). The programs are not signed with a paid certificate, so Windows SmartScreen may warn at the
first start: [how to compare the checksum](docs/INSTALLATION.md#windows-warns-about-an-unknown-publisher).

> **While this repository is private,** these links work only in a browser signed in to GitHub, and Setup cannot fetch the language model. Download its two parts yourself
> and put them into `ml/downloads` in the Jarvis folder; Setup then finds them there.

## Install with a window

1. Start the installer. On Linux, allow it first: `chmod +x JarvisSetup-3.0.0-Linux-x64`.
2. Look at the list. Required parts are ticked: about 2.7 GB to download. Optional parts are yours to choose.
3. Click **Install** and confirm. Setup checks every file, tests the engine and lets the model answer once.
4. Click **Start Jarvis**, open the folder you want to work in, and type a request.

## Install with commands

These download the required parts, about 2.7 GB, without asking again.

**Windows** (PowerShell):

```powershell
curl.exe -fLO https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/JarvisSetup-3.0.0.exe
Start-Process -Wait .\JarvisSetup-3.0.0.exe '--yes --log setup.txt'
Get-Content setup.txt -Tail 5
& "$env:LOCALAPPDATA\Programs\Jarvis\JarvisDesktop.exe"
```

**Linux:**

```bash
curl -fLO https://github.com/YashCBtech2024/Jarvis/releases/download/v3.0.0/JarvisSetup-3.0.0-Linux-x64
chmod +x JarvisSetup-3.0.0-Linux-x64
./JarvisSetup-3.0.0-Linux-x64 --yes --shortcuts
~/.local/share/Jarvis/JarvisDesktop
```

If a system library is missing on Linux, Setup names the command that installs it.

### Add more later

Name the parts you want after `--install`, separated by commas:

| Name | What it adds | Windows | Linux |
|---|---|---|---|
| `gpu` | answers in seconds instead of minutes, with an NVIDIA card | 769 MB | 825 MB, not yet tried on a real card |
| `vision` | questions about pictures and scanned pages | 676 MB | 676 MB |
| `voice` | the microphone button | 70 MB | 71 MB |
| `voice-small` | fewer mistakes when listening | 190 MB | 190 MB |
| `images` | making pictures | 2.58 GB, needs an NVIDIA card | 2.18 GB, needs Ubuntu 24.04 or as new |

**Windows:**

```powershell
Start-Process -Wait "$env:LOCALAPPDATA\Programs\Jarvis\JarvisSetup.exe" '--yes --install vision,voice --log setup.txt'
Get-Content setup.txt -Tail 5
```

**Linux:**

```bash
~/.local/share/Jarvis/JarvisSetup --yes --install vision,voice
```

`--list` instead of `--yes` shows what is there and what is missing. Everything about installing: [Windows](docs/INSTALLATION.md) · [Linux](docs/LINUX.md) · [Requirements](docs/REQUIREMENTS.md) ·
[Something does not work](docs/TROUBLESHOOTING.md)

## What it does

- **Works on code**: reads a project, changes files, runs commands and tests, and checks its work before it calls it done. When asked to repair
  failing tests and the first attempt fails, it undoes it and starts again from a clean copy.
- **Asks first**: writing, deleting and running commands need your approval unless you choose otherwise. Every change can be undone.
- **Reads PDFs and pictures**, including scans and drawings (optional part).
- **Engineering calculations** with tracked units, from 132 checked formulas, instead of arithmetic guessed by a language model.
- **3D models** as STL files from a description, with geometric and design checks.
- **Uses the computer** (Windows only): opens programs, reads windows and clicks, and verifies what each action did.
- **Researches online, only when you ask**, and names its sources.
- **Voice input and image generation**, offline (optional parts).

The complete list, with what is experimental: [FEATURES.md](docs/FEATURES.md).

## What makes it different

- **Local by construction.** The model server listens only on your computer. The internet is used only for requests that ask for it.
- **It checks rather than claims.** Tests are run again in a clean copy, answers that cite a page never opened are sent back, and "not verified" is said when
  something could not be checked.
- **Small hardware.** It was developed on a laptop with a 4 GB graphics card.

## Known limitations

- The model has 4 billion parameters. It is good for its size and clearly weaker than large hosted models. **Review what it writes.** Now and then it goes round in circles on a simple request; cancel and ask again.
- A repair can pass your tests and still be wrong where the tests do not look.
- Tested on Windows 11; see [REQUIREMENTS.md](docs/REQUIREMENTS.md) for what that means for Windows 10.
- The Linux version is new. It was tested on GitHub's test machines, never with a graphics card, and it cannot operate other programs: see [LINUX.md](docs/LINUX.md).
- Running Python projects needs Python on your computer; Jarvis itself does not.
- **Without an NVIDIA card it is slow.** On a laptop processor the first answer after a start took 3.5 minutes, the next one 18 seconds; with a 4 GB card, 5 seconds each.

## Documentation

[Installation](docs/INSTALLATION.md) · [Linux](docs/LINUX.md) · [Features](docs/FEATURES.md) · [Requirements](docs/REQUIREMENTS.md) · [Models](docs/MODEL_SETUP.md) ·
[Troubleshooting](docs/TROUBLESHOOTING.md) · [Security](docs/SECURITY.md) · [Architecture](docs/ARCHITECTURE.md) · [Build from source](docs/BUILD_FROM_SOURCE.md) ·
[Changes](CHANGELOG.md) · in depth: [desktop](docs/guides/DESKTOP.md), [web](docs/guides/WEB.md), [computer control](docs/guides/CONTROL.md), [PDF](docs/guides/PDF.md),
[engineering](docs/guides/ENGINEERING.md), [images](docs/guides/IMAGEGEN.md), [voice](docs/guides/VOICE.md), [agents](docs/guides/AGENT_WORKSPACE.md)

## Licence

Jarvis is under the [MIT licence](LICENSE). The components it downloads have their own licences; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
