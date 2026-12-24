# Jarvis 3.0

An assistant for coding, documents, engineering questions and everyday computer work that runs **on your own computer**, with Windows or Linux.
The language model, the speech recognition and the image generator are local programs. There is no account, no API key and no
subscription, and after the setup Jarvis works without the internet.

![Jarvis Desktop](docs/images/desktop.png)

## Download

Get it from the **[latest release](https://github.com/YashCBtech2024/Jarvis/releases/latest)**.

| File | For whom |
|---|---|
| `JarvisSetup-3.0.0.exe` | **Most people.** Installs Jarvis, shows what else is needed and downloads it after you agree |
| `Jarvis-3.0-Portable.zip` | The same without an installer: extract it anywhere, also to a USB drive |
| `Jarvis-3.0-Dependencies.zip` | The inference engine and the speech program for a computer that cannot download them itself |
| `qwen3.5-4b-…gguf.part1`, `.part2` | The language model in two parts. Setup fetches and joins them; you only need them for an [offline install](docs/INSTALLATION.md#without-internet) |

**Linux** ([instructions](docs/LINUX.md)):

| File | For whom |
|---|---|
| `JarvisSetup-3.0.0-Linux-x64` | **Most people.** The installer, with a window or in the terminal |
| `Jarvis-3.0-Linux-x64.tar.gz` | The same without an installer |
| `Jarvis-3.0-Dependencies-Linux-x64.tar.gz` | The engine and the speech program for a computer without internet; the two parts of the model are the same as for Windows |

The programs are not signed with a paid certificate, so Windows SmartScreen may warn at the first start. The release page lists the
SHA-256 of every file, and [INSTALLATION.md](docs/INSTALLATION.md#windows-warns-about-an-unknown-publisher) says how to compare it.

## Install in four steps (Windows)

1. Download and start `JarvisSetup-3.0.0.exe`.
2. Look at the list. Required parts are ticked: about 2.7 GB to download. Optional parts (graphics acceleration, pictures,
   voice, image generation) are yours to choose.
3. Click **Install** and confirm. Setup checks every file, tests the engine and lets the model answer once.
4. Click **Start Jarvis**, open the folder you want to work in, and type a request.

[Full instructions](docs/INSTALLATION.md) · [Linux](docs/LINUX.md) · [Requirements](docs/REQUIREMENTS.md) · [Something does not work](docs/TROUBLESHOOTING.md)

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
