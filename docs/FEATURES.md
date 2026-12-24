# Features

Everything here exists in version 3.0 and has tests. *How checked* says what stands behind it: **tests** = automated tests with scripted answers; **model** = also tried with the real local
model on the development computer (Windows 11, NVIDIA card with 4 GB). For Linux, see [LINUX.md](LINUX.md). A 4B model does not succeed every time; the linked guides give the measured results.

## Working on code

| Feature | How checked |
|---|---|
| Read, search, write and edit files in a project; run commands and background jobs; Git status, diff and history | tests, model |
| Index of a project: definitions, callers, imports, related tests (Python, JavaScript and TypeScript best) | tests, model |
| Plans for larger tasks; long tasks go on by themselves while they get somewhere, and save their state | tests, model |
| Checks after changes: syntax, imports, web routes, the related tests | tests, model |
| Repair of failing tests with up to three separate attempts; only a repair that passes the original tests is kept | tests, model: 29 of 40 test bugs right; further attempts were needed for 2 and right for 1 |
| `/undo` and backups of changed files | tests |
| Approval for writing, deleting and running; modes *plan*, *acceptEdits*, *yolo*; own rules | tests, model |
| Hooks, skills, project instructions (`JARVIS.md`), MCP servers | tests |

## Documents, pictures, engineering

| Feature | How checked |
|---|---|
| [PDF](guides/PDF.md): text, tables, scans, handwriting, diagrams, with page numbers (scans and pictures need the *Pictures* part) | tests, model |
| Questions about attached pictures (*Pictures* part) | tests, model |
| [Engineering calculations](guides/ENGINEERING.md): 132 formulas with units, assumptions and limits; the arithmetic in answers is recomputed | tests, model |
| [3D models](guides/DESKTOP.md) as STL from a description, with checks of geometry and design | tests, model |
| [Image generation](guides/IMAGEGEN.md) (*Image generation* part, NVIDIA card) | tests, model |

An engineering result is no substitute for a qualified engineer where safety depends on it.

## Computer and internet

| Feature | How checked |
|---|---|
| [Computer control](guides/CONTROL.md): open programs, read windows, click, type; checks the effect; asks before consequential actions | tests, model; one monitor |
| [Web research](guides/WEB.md), only on request: search, read, cite; marks statements its sources do not support | tests, model |
| [Voice input](guides/VOICE.md), offline (*Voice input* part) | tests, model |

## Jarvis Desktop

| Feature | How checked |
|---|---|
| Conversations, files, changes, approvals, pause and cancel, attachments, integrated command line | tests, model |
| Map of a project's files and dependencies; search of the whole computer by file name (after an index you start) | tests |
| Memory of facts you tell it: look at, change, delete | tests, model |
| [Agents](guides/AGENT_WORKSPACE.md): ask hosted assistants with your own key, compare answers, share chosen memories | tests against stand-in servers. **Not tried with every provider's real service** |

## Not in this version

- Speech output and a wake word.
- macOS.
- On Linux: operating other programs, and stored keys for hosted assistants. The [Linux page](LINUX.md) says what was tried there.
- Automatic updates.
- AMD and Intel graphics acceleration for the language model. It runs on the processor there.
