# Third-party software

Jarvis itself is under the MIT licence ([LICENSE](LICENSE)). The licence texts of everything below that is **inside a package** are in its `licences` folder.

## Inside Jarvis.exe, JarvisDesktop.exe and JarvisSetup.exe

| Component | Licence |
|---|---|
| Python 3.12 with OpenSSL, SQLite, libffi, Tcl/Tk and others | PSF-2.0 and those named in its licence file |
| PyInstaller (start-up code) | GPL-2.0 with an exception that allows programs under any licence |
| rich, markdown-it-py, mdurl, urllib3, charset-normalizer, pythonnet, clr_loader, cffi, bottle, setuptools | MIT (cffi: MIT-0) |
| Pygments, psutil, proxy_tools, pywebview, prompt_toolkit, idna, pycparser | BSD |
| requests | Apache-2.0 |
| packaging | Apache-2.0 or BSD-2-Clause |
| certifi | MPL-2.0; unchanged, source: https://github.com/certifi/python-certifi |
| typing_extensions | PSF-2.0 |
| wcwidth | MIT |
| Pillow and its image libraries | MIT-CMU and those named in its licence file |
| pypdfium2 with PDFium | Apache-2.0 / BSD-3-Clause and those named in its licence files |
| Microsoft WebView2 loader | BSD-style, Microsoft |

## Only inside the programs for Linux

They contain neither pywebview, pythonnet, clr_loader, cffi, pycparser, bottle, proxy_tools, typing_extensions nor the WebView2 loader, but these libraries of Ubuntu 22.04. The notice of each is in `licences`, in the file `system-…`:

| Component | Licence |
|---|---|
| libgcc, libstdc++ | GPL-3.0 with the GCC Runtime Library Exception, which allows programs under any licence |
| X11 libraries (libX11, Xau, Xdmcp, Xext, Xft, Xrender, Xss), fontconfig, expat, libffi, Brotli | MIT or similar |
| FreeType | FreeType Licence. Portions of this software are copyright The FreeType Project (www.freetype.org). All rights reserved |
| OpenSSL 3 | Apache-2.0 |
| libpng, zlib, bzip2 | their own permissive licences |
| libbsd, libmd, libuuid | BSD |
| liblzma, SQLite | public domain |
| Tcl/Tk 8.6 | Tcl/Tk licence (BSD-style) |

## In Jarvis-3.0-Dependencies.zip and Jarvis-3.0-Dependencies-Linux-x64.tar.gz

| Component | Licence |
|---|---|
| [llama.cpp](https://github.com/ggml-org/llama.cpp) b13171, unchanged | MIT |
| LLVM OpenMP library (part of the llama.cpp package for Windows) | Apache-2.0 with LLVM exception |
| [whisper.cpp](https://github.com/ggml-org/whisper.cpp) b5907, unchanged | MIT |
| SDL2 (part of the whisper.cpp package for Windows) | zlib |
| Whisper base speech model (OpenAI, converted by ggml), Silero voice detection | MIT |

## Attached to the release

| Component | Licence |
|---|---|
| Qwen3.5-4B, Copyright 2026 Alibaba Cloud; converted to GGUF, quantised to 4 bits and split into two parts, not trained further | Apache-2.0, text attached as `Qwen3.5-LICENSE.txt` |

## Downloaded by Setup from their own publishers, not distributed here

| Component | Licence |
|---|---|
| Microsoft Visual C++ runtime | Microsoft software licence terms |
| NVIDIA CUDA libraries, in the llama.cpp release | NVIDIA CUDA Toolkit End User License Agreement |
| stable-diffusion.cpp | MIT |
| [DreamShaper 8](https://huggingface.co/Lykon/DreamShaper) | CreativeML OpenRAIL-M. **It restricts some uses; read it before you use the pictures.** |
| Qwen3.5-4B vision projector | Apache-2.0 |
| Whisper small speech model | MIT |

Names of products and companies belong to their owners. Jarvis is not connected with or endorsed by any of them.
