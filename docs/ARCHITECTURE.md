# Architecture

```mermaid
flowchart LR
  user([You]) --> desk[JarvisDesktop.exe<br/>window] & term[Jarvis.exe<br/>terminal]
  desk --> agent[Agent<br/>jarvis/agent.py]
  term --> agent
  agent <-->|127.0.0.1| llm[llama-server.exe<br/>Qwen3.5-4B]
  agent --> gate{Permissions<br/>and safety}
  gate --> tools[Tools: files, shell, git, search,<br/>PDF, engineering, CAD, web, desktop control]
  tools --> img[sd-server.exe<br/>images, optional]
  desk --> voice[whisper-cli.exe<br/>speech, optional]
  setup[JarvisSetup.exe] -.installs.-> llm & img & voice
```

## The folder

```
JarvisDesktop.exe  Jarvis.exe  JarvisSetup.exe      Python and Jarvis inside, made with PyInstaller
ml\runtime         llama.cpp                        installed by Setup
ml\models          language model, vision projector
ml\voice           whisper.cpp and speech models    optional
ml\imagegen        stable-diffusion.cpp and model   optional
ml\components.json what Setup installed, with checksums
data\              conversations, memory, settings, logs
```

The programs find everything relative to their own place, so the folder can be moved. On Linux the folder is the same, without `.exe`.

## The source

| Path | What |
|---|---|
| `jarvis/agent.py` | the loop: request, model, tool calls, results, checks |
| `jarvis/providers/` | the model server and its protocol; `llamacpp.py` starts and ends `llama-server` |
| `jarvis/tools/` | one module per family of tools |
| `jarvis/permissions.py`, `safety.py` | what is asked, what is refused |
| `jarvis/brain/` | planning, long tasks (`supervisor.py`), checking (`verify.py`, `completion.py`), repairs (`repair.py`, `attempts.py`), memory |
| `jarvis/repo/` | index of a project and tracing calls through it |
| `jarvis/desktop/` | the backend on the standard library, and the page in `web/` |
| `jarvis/web/`, `control/`, `engineering/`, `pdf/`, `imagegen/`, `voice/`, `agents/` | one feature each, described in `docs/guides/` |
| `installer/` | Jarvis Setup: `components.json` lists the parts, `engine.py` does the work, `window.py` shows it |
| `packaging/` | how the programs and packages are built |

## A request

1. The request, the project's instructions and matching memory go to the model with the tools that fit.
2. A tool call is classed as safe, cautious or dangerous. Rules, the chosen mode and you decide. The folder check comes before all of them.
3. Results go back to the model until it is done. After 40 steps the state is saved, and `supervisor.py` decides from what the tools returned whether there is progress.
4. Before "done", changed code is checked and matching tests run.

**Repairing failing tests.** The result is judged in a fresh copy with the original tests. If it fails, or the first attempt goes in circles, the work is undone and up to two more attempts begin in clean copies that know nothing of each other.
Only a repair that passes the original tests, and breaks none that passed, is written into the project. All attempts are kept in `.jarvis\repairs`.

## Limits of the design

The context is 24,576 tokens, chosen by measurement for a 4 GB card. Tokens are estimated. A 4B model plans less well than a large one, and the checks catch only what can be checked.
