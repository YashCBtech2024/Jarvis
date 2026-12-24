# Requirements

This page is for Windows. For Linux, read [LINUX.md](LINUX.md).

These come from tests on **one computer**: Windows 11 Home, Intel i5-12450H, 24 GB of memory, NVIDIA RTX 3050 Laptop with 4 GB. What was not tried is marked.

| | Needed | Notes |
|---|---|---|
| System | Windows 11, 64-bit | Windows 10 was not tried. It needs the WebView2 runtime or Microsoft Edge for the window. macOS is not supported |
| Memory | 16 GB is a sensible minimum | The engine took up to 4.3 GB with a graphics card and 5.8 GB without, both with the picture part installed. 8 GB was not tried |
| Graphics card | NVIDIA with 4 GB, strongly recommended | About 3.5 GB of its memory is used. The driver must support CUDA 12.4. AMD, Intel and larger NVIDIA cards were not tried |
| Processor | 64-bit x86 | Tested with 8 cores |
| Free disk space | 4 GB for the required parts | 8 GB with everything, and up to 2 GB more while installing |
| Internet | For Setup, and for web requests you make | Otherwise not needed: tested with the internet blocked |

Not needed: Python, Ollama, Git, an account, administrator rights (except once for the Visual C++ runtime, if it is missing).

**Useful to have**
- *Python*, if Jarvis is to run or test Python projects. Without it Jarvis still edits them and says that it could not run them.
- *Git*, for the Git functions.

## Speed

One measurement each, with version 3.0:

| | With the RTX 3050 | Processor only |
|---|---|---|
| First short answer after a start | 5 s | 3 min 27 s |
| Second question, reading one file | 5 s | 18 s |
| Engineering calculation | 24 s | not measured |
| Repairing a small bug and running its tests | 33 s | not measured |
| Looking at a picture | 28 s | not measured |
| Generating a 512 x 512 picture | 23 s | not possible |

The first answer is slow without a card because the engine must first read Jarvis's instructions, about 7,600 tokens at roughly 35 per second. It keeps them until Jarvis is closed.

## Size

| Installed | Size |
|---|---|
| Jarvis with the required parts | about 2.8 GB |
| Everything | about 7.4 GB |
