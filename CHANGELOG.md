# Changes

## 3.0.0 for Linux

The same version, built for Linux. The Windows files did not change.

- Setup with a window or in the terminal, a portable package, and a package for computers without internet.
- The window opens in Chrome, Chromium, Edge or Brave; a browser that does not start is passed over.
- The microphone is recorded through PulseAudio, PipeWire or ALSA. Pictures are generated through Vulkan or on the processor.
- If Jarvis is ended by force, the model ends with it, as on Windows.
- Not on Linux: operating other programs, and stored keys for hosted assistants. More in [docs/LINUX.md](docs/LINUX.md).

## 3.0.0

The first packaged release. Before it, Jarvis existed only on the computer it was developed on.

**New for this release**
- Jarvis Setup: shows what is missing, asks, downloads, checks, tests. Interrupted downloads go on where they stopped.
- Portable ZIP and installer; nothing else has to be installed first.
- Messages about a missing part now name Setup.
- Fixed: voice input failed when a folder name had letters outside a-z, for example in a Windows user name.
- Fixed: opening a project in the desktop could fail for a moment while another program was reading the state file.

**In this version**
- Jarvis Desktop, the terminal program, and one agent behind both.
- Long tasks go on by themselves while they make progress, and say what is not done when they stop.
- "Completed" and "verified" are decided by checks, not by the model.
- Failing tests: if the first repair does not pass, it is undone and up to two more attempts start in clean copies. On 40 test bugs this did no harm and brought no proven gain; most repairs succeed at the first attempt.
- `pip` in commands goes to the same Python as `python`.
- PDF reading with pictures, engineering calculations, 3D models, computer control, web research, voice input, image generation, and the Agents screen.

**Known**
- See *Known limitations* in the [README](README.md).
