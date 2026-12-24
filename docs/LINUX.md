# Jarvis on Linux

The same Jarvis as on Windows, with three differences: it cannot operate other programs, it does not store keys for hosted assistants, and its window is a browser window.
Everything on this page was tried on GitHub's test machines, not on a personal computer. What nobody has tried yet is [marked](#what-was-tried-and-what-was-not).

## What you need

| | Needed | Notes |
|---|---|---|
| System | 64-bit x86 with glibc 2.35 or newer | Ubuntu 22.04, Debian 12, Fedora 42, a current Arch or openSUSE Tumbleweed, or anything as new. Alpine has no glibc and does not work |
| Libraries | OpenMP and OpenSSL 3 | Most systems have them. Setup says which is missing and how to install it, for example `sudo apt install libgomp1 libssl3`. If a system has only a newer OpenSSL (Fedora 45, Arch), Setup puts its own copy of version 3 beside the engine |
| Browser | Google Chrome, Chromium, Edge or Brave | For the window and for web pages that need a browser. With Firefox only, Jarvis opens a tab there |
| Memory, disk | as on [Windows](REQUIREMENTS.md) | 16 GB of memory; 4 GB of disk space, 8 GB with everything |
| Graphics card | optional | NVIDIA with 4 GB. **On Linux nobody has tried it on a real card yet** |

Python is needed only if Jarvis is to run Python projects.

## Install

1. Download `JarvisSetup-3.0.0-Linux-x64` from the [release page](https://github.com/YashCBtech2024/Jarvis/releases/tag/v3.0.0). The [README](../README.md#install-with-commands) has the same steps as commands.
2. Allow it to run and start it:

   ```bash
   chmod +x JarvisSetup-3.0.0-Linux-x64
   ./JarvisSetup-3.0.0-Linux-x64
   ```

3. Choose the folder (`~/.local/share/Jarvis` unless you change it) and the parts, then click **Install**. Nothing is downloaded before that.
4. Start *Jarvis* from the menu of your desktop, or type `jarvis` in a terminal, in the folder you want to work in. If `jarvis` is not found, sign in again: the command is in `~/.local/bin`.

Setup needs no administrator rights and writes only to that folder, one menu entry (`~/.local/share/applications/jarvis.desktop`) and the command `~/.local/bin/jarvis`.

**Without a screen,** for example over SSH, Setup asks its questions in the terminal. Without questions:

```bash
./JarvisSetup-3.0.0-Linux-x64 --yes --shortcuts --install vision,voice
```

`--shortcuts` adds the menu entry and the command, `--folder PATH` chooses another place, `--list` shows the parts and their names, `--check` looks for damaged files.

**Without an installer:** unpack `Jarvis-3.0-Linux-x64.tar.gz` where you want it and start `./JarvisSetup` in the folder `Jarvis`.

**Without internet:** also bring `Jarvis-3.0-Dependencies-Linux-x64.tar.gz` and both parts of the model:

```bash
tar xzf Jarvis-3.0-Linux-x64.tar.gz
tar xzf Jarvis-3.0-Dependencies-Linux-x64.tar.gz -C Jarvis
mkdir -p Jarvis/ml/downloads && mv qwen3.5-4b-instruct-q4_k_m.gguf.part? Jarvis/ml/downloads/
Jarvis/JarvisSetup
```

**Compare the checksums** in the folder with the downloaded files:

```bash
sha256sum -c --ignore-missing SHA256SUMS-Linux.txt
```

## What is different from Windows

| | On Linux |
|---|---|
| Operating other programs (open, read, click, type) | Not available. It is built on functions of Windows |
| Keys for hosted assistants on the *Agents* screen | Cannot be stored, so agents that need a key do not work. Jarvis says so |
| Window | A window of Chrome, Chromium, Edge or Brave with its own profile, separate from your browsing. In another browser it is a tab, and Jarvis ends three minutes after you close it |
| Microphone | Recorded with `parec` (PulseAudio, PipeWire) or `arecord` (ALSA). If both are missing: `sudo apt install pulseaudio-utils` |
| Image generation | Uses Vulkan instead of CUDA and needs Ubuntu 24.04 or something as new. Without a graphics card it works on the processor, slowly |
| Backup | `tar czf jarvis-data.tar.gz -C ~/.local/share/Jarvis data` with Jarvis closed. The backup scripts are for Windows |

## What was tried, and what was not

Tried with the released files or the builds just before them, on GitHub's machines with 2 processor cores and no graphics card:

| System | What worked there |
|---|---|
| Ubuntu 24.04 | Setup with a window and without; an interrupted download went on, a damaged file was found and replaced; the desktop window: a bug fixed after two approvals, a second question, closing, a second start, ending it by force; a folder with a space and an accent; a PDF, a picture, an engineering calculation, speech from a virtual microphone, a small picture made on the processor; Ctrl+C stops an answer and not the model. A web request searched and read three pages, but they did not contain the answer, and Jarvis said so |
| Ubuntu 22.04 | installed without internet, without Python and without administrator rights except for the libraries; one answer in the terminal |
| Fedora 45, Arch (December 2026), Debian 12 | Setup, voice files, the check of the files; an answer in the terminal on Fedora |
| Debian 13, Ubuntu 26.04, Fedora 42, openSUSE Tumbleweed | the programs and the engine start; no complete install was made |

The automated tests run on Ubuntu 24.04: 1,725 passed, none failed, and 161 were skipped, most of them for things only Windows has.

**Not tried:** an NVIDIA, AMD or Intel graphics card; a real microphone (a virtual one was used); Wayland; a normal desktop such as GNOME or KDE; ARM processors (there is no package for them).

**Speed without a graphics card:** on those small machines the first answer after a start took 12 to 17 minutes, the next one about 2. The engine uses the physical cores, and they have one.
A laptop with 8 cores needed 3.5 minutes and 18 seconds, measured on Windows. Keep Jarvis open between questions.

## When something does not work

| What you see | What to do |
|---|---|
| "Permission denied" when starting Setup | `chmod +x JarvisSetup-3.0.0-Linux-x64` |
| Setup names a missing library | Install it with the command Setup shows, then click **Install** again |
| "This system has no certificates" | Install the package `ca-certificates` |
| `GLIBC_2.35 not found` | The system is too old |
| No window opens | Read `data/logs/desktop-app.log` in the Jarvis folder. Install Chrome or Chromium |
| A browser is installed but passed over | Its sandbox does not start there. Jarvis never turns a sandbox off; it tries the next browser |
| "No NVIDIA card was found by the engine" | Update the NVIDIA driver. The processor is used until then |
| No microphone was found | `pactl list short sources` must show one that does not end in `.monitor` |

The general list is in [TROUBLESHOOTING.md](TROUBLESHOOTING.md); read `\` in paths as `/` and leave out `.exe`.

## Remove

Close Jarvis, then:

```bash
rm -r ~/.local/share/Jarvis ~/.local/share/applications/jarvis.desktop ~/.local/bin/jarvis
```

That deletes your conversations and memory in `data` too.

## Build from source

```bash
sudo apt install python3.12-venv python3-tk
git clone -b linux https://github.com/YashCBtech2024/Jarvis && cd Jarvis
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m installer          # the engine and the model
.venv/bin/python run_jarvis.py --desktop
.venv/bin/python -m pytest -q          # about 7 minutes
.venv/bin/python packaging/build.py    # the packages, in dist/release
```

The released files are built on Ubuntu 22.04 by [`.github/workflows/linux.yml`](https://github.com/YashCBtech2024/Jarvis/blob/linux/.github/workflows/linux.yml) on the branch `linux`, so that they start on that system and newer ones.
