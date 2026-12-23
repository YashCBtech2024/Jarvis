# Jarvis Desktop

A Windows desktop window onto the same local Jarvis agent the terminal runs. It has
two views of one project:

- **Coding workspace** (the first screen): conversation with streaming answers, tool
  activity, approvals, diffs, a file explorer, file preview, sessions, and an
  integrated terminal.
- **Project map**: the project drawn as a graph, in three modes (Hierarchy,
  Dependencies, Changes). You can move, rename, create and delete files directly on
  it, with undo, and repair the imports a move would break.

Everything runs on this machine. There is no cloud service, API key or extra paid
dependency. The backend is the standard library. `JarvisDesktop.exe` brings its own window
(pywebview on the WebView2 runtime that Windows 11 includes). Started from source without
pywebview, the window is Microsoft Edge in app mode.

## Starting it

| What | Command |
|---|---|
| **The app (recommended)** | double-click `JarvisDesktop.exe`, or its shortcut ([The app](#the-app)) |
| Portable folder, with Python installed | `Launch_Jarvis_Desktop.bat` |
| Portable folder, a given project | `Launch_Jarvis_Desktop.bat D:\code\myproject` |
| From source | `python run_jarvis.py --desktop [project]` |
| As a module | `python -m jarvis.desktop [project]` |
| Packaged exe built with `packaging/Jarvis.spec` | `Jarvis.exe --desktop [project]` |

Desktop options (after `--desktop`, or for `python -m jarvis.desktop`):

| Option | Meaning |
|---|---|
| `project` | Folder to open. Default: the last one opened, else the current folder. |
| `--no-model` | Do not start the model. Files, the project map and the terminal still work. **Start the model** in the window starts it later. |
| `--no-window` | Run the backend only and print its address (for a browser, or for testing). |
| `--port N` | Listen on `127.0.0.1:N` instead of a free port. |

The terminal is unchanged: `Launch_Jarvis.bat`, `jarvis`, and `Jarvis.exe` work as before.

## The app

`JarvisDesktop.exe` is Jarvis Desktop as an ordinary Windows program: no terminal, no Python, no
browser window. It must stay in the Jarvis folder, because the runtime, the model and your data
are in `ml\` and `data\` beside it.

- **Start:** double-click it. It starts the backend and the local model by itself. It opens the
  last project, or the Jarvis folder the first time.
- **Shortcuts:** this puts *Jarvis* on the desktop and in the Start menu for the current user
  (`-Remove` takes them away again):

  ```powershell
  powershell -ExecutionPolicy Bypass -File packaging\install_shortcuts.ps1
  ```

- **Once only:** starting it a second time brings the open window to the front. If another Jarvis
  (a terminal, for example) already has the model loaded, it says so and asks first, because two
  models do not fit on a 4 GB card.
- **Closing the window ends everything it started**, the model server included. If the program
  crashes or is ended in the Task Manager, Windows ends the model server with it (a job object).
  Applications Jarvis opened for you stay open.
- **If something is missing** (runtime, weights) or goes wrong, a dialog says what and where it
  looked. Its output is in `data\logs\desktop-app.log`; the access token is never written there.

## Writing while Jarvis works

The input stays open. Each message gets a time and goes to one of these places, decided by plain rules at
once (`jarvis/desktop/inbox.py`), so sending never waits for the model:

| You write | What happens |
|---|---|
| "pause", "continue", "stop" | done immediately |
| "How far are you?" | answered from the recorded state; the task is not disturbed |
| a correction, an instruction, a question | given to the running task between two steps, never during one |
| "New task: ..." | runs on its own afterwards, with its own request |
| "When you are done, ..." | runs afterwards, in the same conversation |

Waiting messages are listed above the input with where they will go. Until it is delivered, a message can
be moved (*Add to this task* / *Run separately*) or taken back. The rules know common English wording; an
unrecognised message is given to the running task as an instruction.

## History and times

- Every message, tool call and result is stored with its time (UTC on disk, your local time in the window,
  the full date when you point at it). Older chats have no stored times for single messages, so none are shown.
- Reopening a chat also restores the activity: which tools ran, what came back, what failed, also for the
  part of a long chat that was summarised for the model. The model's private reasoning is not stored.
- After an interrupted shutdown a chat opens up to its last complete record; a damaged line is skipped. An
  action that was running when Jarvis ended is shown as *result unknown* and is never repeated by itself.

## Deleting conversations

The **⋮** button on a conversation in the sidebar has *Delete chat*. Settings has *Delete all
chats*, for the open project only. Both ask first, with *Cancel* preselected, and neither can be
undone. They are refused while Jarvis is working.

Deleted: the conversation's file in `sessions/` and the pointer to it. Not deleted: project files,
memory, other conversations, models, datasets, and the copies of files you attached. *Delete all
chats* also leaves old conversations that do not record which project they belong to.

## Pictures you attach

An attached picture is looked at by the local vision model before Jarvis answers, and what it saw
is shown as an *inspect_image* step. Jarvis keeps apart what is visible, what it found online and
what it concludes. It looks online only if you allow it in the message. PNG, JPEG, WebP, BMP, GIF
and TIFF work; HEIC and SVG do not.

Measured on 2026-12-19 with the local 4B model (`bench/repair_acceptance.py images`; Claude
read every answer against the picture, not only the script's checks):

| Picture | Right | Wrong or missing | Time |
|---|---|---|---|
| Photo of a watch, 1200x1600 | watch, brand, AUTOMATIC, blue skeleton dial, gold markers, steel bracelet; says the model cannot be told | it does not see that AUTOMATIC is on a sticker; it once spelled the brand "FOSIL" | 75 s |
| Drawn ball bearing | bearing, 8 balls, marking 6204 | it calls the dark gap a cage | 32 s |
| Drawn shaft with dimensions | all six dimensions, C45, Ra 1.6 | nothing | 47 s |

- Most of the time is spent preparing the picture on the processor; a large photo takes about 45 s
  of it. A smaller version was 20 s faster and misread the brand, so the size stays.
- **Numbers on dials and scales are not reliable.** The model reads the first ones and counts on.
  Jarvis marks such a list as uncertain, but the answer can still repeat numbers that are not there.
- Pages found online count only if they are about that kind of object and that brand. For products
  there is usually none.

## Architecture

```
 Edge (app mode) or a browser          Python process (jarvis.desktop)
 ─────────────────────────────         ──────────────────────────────────────────────────
 web/index.html  app.css               server.py   ThreadingHTTPServer on 127.0.0.1 only;
 web/app.js      workspace               │         token, Host check, JSON only, SSE events
 web/map.js      project map (canvas)    │
 web/sysmap.js   whole computer          │
 web/ops.js      file ops + repair UI    ▼
 web/core.js     api, events, widgets  host.py     one open project:
        ▲   GET /api/…  POST /api/…      ├── jarvis.runtime.build_runtime()  ← same as the CLI:
        └── EventSource /api/events      │     provider, Agent, tools, permissions, memory,
                                         │     sessions, hooks, MCP
                                         ├── console.py  DesktopConsole (a JarvisConsole) → events
                                         ├── changes.py  what each task / user op / outside edit changed
                                         ├── fsops.py    safe move/rename/mkdir/delete, undo/redo, trash
                                         ├── repair.py   proposed import fixes after a move
                                         ├── projectmap.py  graph, dependencies, impact (repo index)
                                         ├── watcher.py  incremental filesystem polling
                                         ├── terminal.py integrated terminal jobs
                                         ├── inbox.py    messages written while Jarvis works
                                         ├── activity.py what happened in a chat, rebuilt from its file
                                         └── sysmap.py   the whole computer on the map (read only)
```

- **One agent.** The desktop never decides anything. A prompt goes to `Agent.run_turn`, and a
  slash command goes to `commands.dispatch`, exactly as in the terminal. `jarvis/runtime.py`
  holds the wiring both use: the provider, agent, tools, permissions, sessions, hooks and MCP.
- **Console seam.** `DesktopConsole` subclasses the terminal's `JarvisConsole`. Each thing the
  agent shows (text, thinking, a tool start/result, a table, a diff, an approval) becomes an event.
- **Pause and cancel.** Pause holds at the next token or tool boundary. Cancel works the way
  Ctrl-C does in the terminal: while text streams, the console raises `KeyboardInterrupt`; while
  a tool runs, the worker thread gets one, and any command the tool started is ended. The agent
  records it on its normal "interrupted" path.
- **State.** `JARVIS_HOME/desktop/` holds `state.json` (recent projects, window layout, the last
  session per project) and `projects/<name>-<hash>/`:
  - `history.jsonl`: change records;
  - `blobs/`: file contents before and after each change, for diffs;
  - `fsops.json`: the undo journal;
  - `layout.json`: manual map positions.

  Deleted files go to `<project>/.jarvis/trash/<id>/`. Sessions are the agent's normal session
  files, so a session started in the desktop can be resumed in the terminal (`--resume`), and the
  reverse.
- **Repository intelligence.** The map, the dependency view, impact analysis and import repair
  all read the same SQLite index the agent's `repo_*` tools use (`JARVIS_HOME/repo-index`).

## Security

- The server binds to `127.0.0.1` only, on a random port unless `--port` is given.
- Every API call needs a per-run random token (`X-Jarvis-Token`). The token reaches the page in
  the URL fragment, which is never sent to a server, and is then removed from the address bar.
- Requests whose `Host` is not `127.0.0.1:<port>` or `localhost:<port>` are refused with 421. This
  blocks DNS-rebinding.
- POST bodies must be JSON (415 otherwise), so a plain cross-site form cannot reach the API. There
  is no CORS (OPTIONS returns 405).
- Static files are confined to `jarvis/desktop/web`. A Content-Security-Policy allows only the
  page's own scripts.
- File operations accept only project-relative paths:
  - `..`, absolute paths, drive letters, UNC paths, and links or junctions that lead outside
    the project are rejected;
  - `.git` and `.jarvis` cannot be changed;
  - nothing is ever overwritten;
  - deletes go to the project trash and can be undone.
- The agent's permission engine is unchanged. In "Ask permissions" mode every change waits for
  **Allow / Always allow / Deny / Never allow** in the window.
- Uploaded attachments are stored under `JARVIS_HOME/desktop/attachments`, and the client's
  folder part of the file name is dropped.

## The project map

| Mode | What it shows |
|---|---|
| Hierarchy | Files as boxes, layered top-down by imports: a file sits above the files it imports. Files no import connects are grouped by folder below. Border colour is the file kind (module, test, entry point, package, config, docs). |
| Dependencies | The whole import graph as a force layout. Nodes are clustered and coloured by folder and sized by number of connections. Optional call and inheritance edges. Pointing at a folder outlines its cluster. |
| Changes | What the chosen change sets created, modified, moved or deleted. Also shows files that may be affected, related tests, and imports that no longer resolve. |

Status colours are used everywhere: green = created, blue = modified, red = deleted (kept as a
crossed-out ghost), amber = may be affected, grey = unchanged. Import edges are solid when the
index verified them and dashed when it could not. Edges out of the selected file are amber;
edges into it are blue.

**Controls:**

- Folder panel: **Only** to show one folder, drag and drop to move.
- Search: `/`; Enter jumps to the next match.
- Zoom: −, +, and **Fit** (`F`).
- **Focus** on a file, with **Depth** 1–3. Double-click a file to focus on it.
- **Dim** to fade files not connected to the selection.
- **Labels**.
- **History**: choose which tasks' changes to show; **since** compares the project with before a
  change.
- **Undo / Redo** (Ctrl+Z / Ctrl+Y), **Reset**.
- The minimap: click or drag to move the view.
- Right click for a file's actions. `Delete` and `F2` work on the selection.
- `M` toggles the map from the workspace. Esc goes back.

Finishing a task never switches views. The map button shows a badge with the number of
changed files.

### The whole computer

**This project / Whole computer** at the top left of the map switches between the open project and all drives.
This part only looks: it has no way to move, change or delete anything.

- **Hierarchy:** drives, folders and files. A click opens a folder; it is read at that moment, so browsing
  works without preparation. Project folders are marked with their kind (Git, Python, JavaScript, ...).
- **Dependencies:** for a selected file, what it imports and which files import it.
- **Changes:** the files changed most recently.
- **Search** over all drives needs an index of names. It is built only when you choose *Build index*, in the
  background at low priority, and can be stopped, continued and deleted. It holds names, sizes and dates,
  never contents. A later update reads only folders that changed.
- Folders Windows protects are shown as protected and left alone. Links are shown and not followed. Large
  generated folders (`node_modules`, `.git`, `WinSxS`, ...) can be opened but are not indexed.
- *Open as project* turns a folder into the open project, after asking.

Measured on 2026-12-20 on this machine (C: and D:): first index 466 s (118 s of processor time), 1,057,307
files, 117 MB, 198 protected folders; the longest delay it caused another thread was 81 ms. Second run 131 s.
A search takes 0.5 to 1.0 s, the dependencies of a file 2.6 to 2.9 s.

**Moving a file on disk:** drag it (from the map or the panel) onto a folder in the folder
panel, or onto a folder in the workspace explorer. The path comes from the node's data, never
from where it is drawn. If the move would break imports, a preview lists each proposed edit with
its before and after. Nothing is rewritten until you choose **Apply selected fixes**. The fixes
are then applied, the index is updated, the changed files are import-checked, related tests run if
you asked, and **Undo these fixes** restores the files.

## Configuration

New settings. All are optional; set them in Settings, with `/config key value`, or in
`settings.json`:

| Key | Default | Meaning |
|---|---|---|
| `desktop_show_thinking` | `true` | Show the model's thinking in the conversation (the terminal uses `show_thinking`). |
| `desktop_mcp` | `true` | Connect configured MCP servers when the desktop starts the agent. |
| `desktop_repair_preview` | `true` | After a move or rename, work out which imports break and propose fixes. |
| `max_steps` | `40` | Steps per segment. A task that is getting somewhere goes on by itself ([ARCHITECTURE.md](../ARCHITECTURE.md#a-request)). |
| `auto_continue` | `true` | `false`: stop after `max_steps` and wait. |
| `max_total_steps` | `400` | Steps for one task over all segments. `0`: no limit. |
| `max_task_hours` | `4` | Working time for one task. `0`: no limit. |
| `short_tool_descriptions` | `true` | Describe tools the request has no use for in one line. `false`: always in full. |
| `prompt_cache_mb` | `2048` | RAM the model server may keep earlier prompts in (its own default is 8 GB). |
| `desktop_allow_fileops_while_busy` | `false` | Allow moving, renaming or deleting files while Jarvis is working on the project. Off by default so the agent and the user do not change the same files at once. |

The Settings dialog edits `provider`, `model`, `permission_mode`, `thinking`, `temperature`,
`max_steps`, `command_timeout`, `probe_tests`, `memory_enabled` and the four keys above. Every
other key works through `/config` in the conversation, exactly as in the terminal.

## Terminal feature parity

Classification:

- **A**: fully available in the desktop.
- **T**: available through the integrated terminal.
- **U**: has dedicated desktop UI as well.
- **N**: not yet implemented (the reason is given).

"Evidence" names the test that exercises it. `test_read_only_commands_produce_output` and
`test_state_commands` are in `tests/test_desktop_server.py`.

### Slash commands

All 29 go through the terminal's own `commands.dispatch`. The `/` key in the composer lists
them, and `test_every_command_is_offered_to_the_window` checks that the list matches the registry.

| Command | Class | Desktop | Evidence |
|---|---|---|---|
| `/help` `/context` `/cost` `/tools` `/tasks` `/jobs` `/models` `/sessions` `/skills` `/mcp` `/memory` `/permissions` `/config` `/diff` `/dataset` | A | Output rendered as tables and text in the conversation | read-only command test, one case each |
| `/mode` | A, U | Also the permissions dropdown | `test_state_commands`, `test_mode_and_model_switches` |
| `/model` | A, U | Also the model dropdown | `test_mode_and_model_switches` |
| `/clear` | A, U | Also **New session** | `test_state_commands` (this found and fixed a bug: `/clear` did not start a new session in the desktop) |
| `/resume` | A, U | Also the session list in the sidebar | `test_state_commands`, `test_sessions_new_and_reopen` |
| `/plan` `/compact` `/init` `/skill` `/stop` `/undo` `/thinking` | A | Same dispatcher. Their output appears in the conversation. | registry test. Behaviour is covered by the terminal's command tests. |
| `/exit` `/quit` | A | Explains that the desktop closes with its window | `test_state_commands` |
| Custom markdown commands of the project | A | Listed in the `/` list (`/api/commands` calls the same `discover_custom`) and run by the same dispatcher | — |

### Tools

The agent's tool registry is used as is; each tool is wrapped only so cancel can reach it.
Tool calls appear as activity cards with their result. Edits show a diff link. Approvals use
the permission engine.

| Tools | Class | Notes |
|---|---|---|
| `read_file` `write_file` `edit_file` `multi_edit` `delete_path` `move_path` `list_dir` `glob_files` `search_code` | A, U | Changes are tracked per task, shown in the explorer and on the map, with diffs |
| `run_command` `check_background` `stop_background` | A, T | Output in the activity card. Cancel ends the running command (`test_cancel_stops_a_running_command`) |
| `git_status` `git_diff` `git_log` `git_show` `git_branch` `git_commit` | A, T | No dedicated git panel. The integrated terminal runs git directly. |
| `repo_search` `repo_symbol` `repo_deps` `repo_trace` `repo_index` | A, U | The map's Dependencies mode and the details panel use the same index |
| `make_plan` `update_plan_step` `update_tasks` `verify_feature` | A, U | Plan and task list in the **Task** tab |
| `remember` `recall` | A | |
| `run_subagent` | A | Sub-agent activity is shown nested |
| `inspect_image` | A, U | Looks at an attached or project picture with the local vision model |
| `make_3d_model` `inspect_3d_model` | A, **N** for preview | Results and output paths are shown. There is no 3D viewer in the window: drawing STL/GLB needs a WebGL viewer, which is not bundled (no CDN dependency). Open the file in a 3D viewer. |

### Command-line options

| Option | Class | Desktop equivalent |
|---|---|---|
| `prompt`, `-p/--print` | A | Type the prompt. A one-shot, scriptable run stays a terminal feature (`test_one_shot_prompt_runs_tools_and_saves_the_session`). |
| `-m/--model`, `--provider`, `--base-url` | A, U | Settings dialog, or the model dropdown |
| `-C/--cwd` | A, U | `project` argument, or the project picker |
| `--mode`, `--plan`, `--yes` | A, U | Permissions dropdown |
| `--continue` | A | The last session per project reopens automatically (`test_restart_reopens_the_last_session`) |
| `--resume ID`, `--sessions` | A, U | Sessions sidebar |
| `--thinking` | A | `desktop_show_thinking` |
| `--no-mcp` | A | `desktop_mcp = false` |
| `--doctor` | T | The model menu's **Check the setup** runs `jarvis --doctor` in the integrated terminal |
| `--version` | T | |
| `--desktop` | (new) | Opens the desktop (`test_desktop_flag_hands_over_with_the_other_arguments`) |

### Providers and configuration

- **Providers** (`local` llama.cpp, `ollama`, `openai-compatible` for a local server): A. The
  desktop calls the same `runtime.connect_provider`. **Restart the model** stops the old process
  before starting a new one, so two llama-servers never compete for the GPU.
- **All configuration keys**: A. They are read by the same `Config.load`, so project and user
  `settings.json`, environment overrides, hooks and MCP servers apply unchanged.
- **Interactive REPL features:**
  - multiline input (Shift+Enter): A;
  - command completion: U (the `/` list);
  - `@file` mentions: A, U (`@` list; the same `expand_file_mentions`);
  - Ctrl-C: U (Cancel);
  - the status line: U (top bar, context meter);
  - **pause**: desktop only.

## Tests

| File | What it covers | Tests |
|---|---|---|
| `tests/test_desktop_fsops.py` | move/rename/mkdir/delete, collisions, traversal (`..`, absolute, UNC, junction), protected folders, case-only rename, undo/redo, stale undo, journal, a real locked file | 25 |
| `tests/test_desktop_project.py` | change tracking and diffs, rename detection, watcher, external vs own changes, whole-project graph, dependency roles, impact, repair (preview, apply, chosen edits only, stale edits skipped, CRLF kept, undo, related tests really run), busy guard, no-model state, the integrated terminal | 23 |
| `tests/test_desktop_server.py` | token/Host/415/405, static confinement, loopback only, SSE replay, a full prompt with tools, approvals, pause/resume, cancel while streaming and while a command runs, attachments, sessions, restart restores the session, mode/model, busy refusal, file ops and repair over HTTP, concurrent state writes, command parity, deleting one or all conversations, old messages shown as typed | 43 |
| `tests/test_desktop_live.py` | messages while Jarvis works, their order and states, history and times after a restart | 18 |
| `tests/test_desktop_sysmap.py` | the read-only map of the whole computer | 18 |
| `tests/test_desktop_app.py` | the app's launcher: missing parts, log, no console windows, one window per home, the model server ending with a killed parent, shortcuts | 9 |
| `tests/test_vision.py` | opening and sizing pictures, looking before the answer, failures said as failures, what counts as a matching page | see file |
| `tests/test_cli.py` | the terminal after the shared-runtime refactor: one-shot, approvals, `--sessions`, `--continue`, `--resume`, backend errors, `--doctor`, `--version`, `--desktop` | 11 |

All of them build a temporary project and point `JARVIS_HOME` at a temporary folder. The model
is a scripted provider, so no model process starts.

Full suite on 2026-12-20, final code: **1,690 passed, 0 failed, 11 skipped**. The 11 skipped tests move the real mouse and
keyboard (`JARVIS_DESKTOP_TESTS=1`). Two earlier runs that day each had one live web test fail because a connection to Wikipedia
hung; Jarvis now asks again in that case (see WEB.md, "Connections that hang").

## Measured results

The measurements below were taken on 2026-12-17, on this machine: Windows 11, an RTX 3050
Laptop GPU with 4 GB, and the local `qwen3.5-4b-instruct-q4_k_m` model.

### Reliability upgrade, real model (2026-12-20)

`bench/upgrade_acceptance.py`: the desktop server driven over HTTP, an isolated home in `.pytest-tmp/upgrade`, the model alone
on the graphics card. Times are wall-clock times for the whole request; answers were also read by hand.

| Case | Result |
|---|---|
| Shaft, 15 kW at 300 rpm, 40 MPa | 39 s: 39.3 mm and 477 N·m, both formulas checked |
| Beam and pump | Beam 58.6 MPa and 2.44 mm (827 s, measured beside a game, so not a speed figure); pump 0.755 kW in 184 s |
| 46 files, a message and a question sent while it works | 86 s, 47 tool calls, past 40 steps without being asked, 46 of 46 readings right, both messages handled |
| Simulation with a graph | 99 s, graph and results.md saved, the program run once |
| Code tracing, prompt to window | 85 s, 12 steps, 39 of 39 line references real, the right provider (llama.cpp) |
| LEAP-1A figures | 42 s, all six figures right with sources; two variant thrust figures marked unverified by Jarvis itself |
| Regenerative braking at highway speed | 46 s, both sides with measured figures and sources; 5 of 11 statements marked unverified by Jarvis |
| Expense tracker repair (25 tests) | **Not reliable.** One run reached 25 of 25 in 13 min, but it deleted the test copy's data file through `cd … && del …` without approval (fixed since). With that closed, a later run still had 3 failing after 23 min, when it was stopped. |
| Packaged test app with the model | Window after 7.5 s, model server under it, a second start opened no second Jarvis, all processes ended 4.7 s after closing |

### Live check with the real model

The desktop was started as a separate process (`python -m jarvis.desktop <project>
--no-window`) and driven only through its HTTP API and event stream, as the window drives it.
The project and `JARVIS_HOME` were new, isolated folders: `.pytest-tmp\e2e-desktop-20261217b`
and `…-home`.

| Step | Result |
|---|---|
| Start | llama-server started, and the agent reported "ready" 3.7 s after the desktop process was launched. |
| Task: "add `subtract(a, b)` to calc.py, add `test_subtract`, run the tests with pytest" (mode: Accept edits) | Finished in 73.7 s with status "completed". |
| Tools used | 8: `read_file` x2, `edit_file` x2, `run_command` x3 (each approved through `/api/approve`), `list_dir` x1. |
| How the tests went | The first `pytest tests/test_calc.py` exited with 2: the test folder sits inside this repository, so pytest used the repository as its root. The model then ran `pytest calc.py tests/test_calc.py` (exit 0), and then ran the same command again. |
| Result checked independently | `python -m pytest`, run by the check script and not by Jarvis: **2 passed**. |
| `/api/diff` | Returned before/after diffs for both files. The change record lists both as modified, and the impact shows `tests/test_calc.py` as the related test. |
| Pause | No new text events for 5 s while paused (16 → 16). After resume, streaming continued (16 → 328 in 3 s). |
| Cancel while streaming | The turn ended **0.20 s** after cancel, marked interrupted. No text arrived afterwards. |
| Shutdown | After the desktop process was hard-killed by the check script, llama-server had to be stopped separately (see the limitations). |

What the run showed, beyond the desktop itself:

- **Most of the 73.7 s went into the model's final reply.** The tools were done at about 30 s.
  The last model call then took about 43 s and returned an empty answer, so the conversation
  showed no closing message.
- **A one-line edit converts the whole file to LF line endings.** The agent's own `edit_file`
  writes LF line endings (`jarvis/tools/files.py`). A CRLF file therefore comes back as LF in
  full, and its diff shows every line changed. The desktop's import repair keeps line endings;
  the agent's tools do not.
- **Token counts are missing.** `stats` reported zero prompt and completion tokens for this
  provider.

### Speed of the desktop backend and the map

Measured with `JARVIS_HOME` in a scratch folder. The Jarvis repository was only read.

| | 3,000-module Python project (generated) | This repository (284 files) |
|---|---|---|
| Walk the file tree | 132 ms (81 ms again) | 94 ms |
| Build the repository index for the first time | 19.3 s, **86 s** on files never opened before* | 1.8–2.9 s |
| Update the index when nothing changed | 588 ms | 32 ms |
| Whole-project graph (`/api/graph`) | 3,060 nodes, 5,966 edges: 28–60 ms | 231 nodes, 778 edges: 6–9 ms |
| Dependency view of one file | 116 nodes: 44 ms | 37 nodes: 2 ms |
| Open the map in the window | 345 ms until all 3,060 files are drawn | — |
| Hierarchy redraw | 2.3 ms per frame (worst 5.9 ms) | — |
| Dependencies force layout | 18 ms per simulation frame (95th percentile 20.5 ms, worst 37.5 ms) | — |

\* Profiling shows 70% of the first build is the first `open()` of each file (about 6.5 ms
each). That pattern matches antivirus scanning newly created files. Index building itself is
linear, at about 6–8 ms per file.

The browser times are the work done inside each animation frame, measured in the page. The
browser pane was hidden during the test, so whole-frame rates could not be measured.

### Packaged exe

A test build was made with `packaging/Jarvis.spec`, outside the portable folder:

- The build took 64 s and produced a 58,880,194-byte `Jarvis.exe`.
- `Jarvis.exe --desktop <project> --no-window --no-model` was ready in 3.3 s.
- The agent was "off".
- The tree, graph and static files were served.
- `jarvis --version` and `jarvis --help`, typed in the integrated terminal, ran the frozen
  exe's own CLI (exit 0).
- The production `Jarvis.exe` in the portable folder was not replaced.

## Packaging

### JarvisDesktop.exe

```
python -m pip install pywebview pyinstaller pillow pypdfium2
```

```
python -m PyInstaller packaging\JarvisDesktop.spec --distpath dist --workpath build\desktop --noconfirm
```

The program is about 30 MB and starts from `desktop_launcher.py`. Check the result, then copy it
into the Jarvis folder:

```
python bench\desktop_app_check.py dist\JarvisDesktop.exe --model
```

The check starts it without Python or developer tools on the `PATH`, and looks at its window, its
processes, a second start and its shutdown. `--kill` ends it by force instead.

Checked on 2026-12-19, started through both shortcuts: the window opened after 4 s (21 s the very
first time), the model server ran after about 11 s, and nothing was left running after closing. In
the window itself a desktop question, an attached picture and a web page were answered, and a
conversation was still there after a restart and gone after deleting it.

### Jarvis.exe

`packaging/Jarvis.spec` builds one `Jarvis.exe` that contains the terminal and the desktop.
The desktop's web files are bundled; the model runtime, weights and data stay beside the exe:

```
python -m PyInstaller packaging\Jarvis.spec --distpath dist --workpath build\pyinstaller --noconfirm
```

The build takes about a minute; see Measured results for a checked build. Check
`dist\Jarvis.exe --desktop --no-window --no-model` before replacing the `Jarvis.exe` in
the portable folder. The `Jarvis.exe` currently in the folder predates the desktop, so
`Launch_Jarvis_Desktop.bat` uses Python when it is installed.

## Known limitations

- **Window:** the app needs the WebView2 runtime (part of Windows 11, and of Windows 10 with
  updates). Without it, and from source without pywebview, an Edge window in app mode opens, or
  the default browser. There is no custom title bar or tray icon.
- **The app is not signed**, so Windows SmartScreen may ask the first time it is started on
  another computer.
- **Playwright is not inside the app.** It drives the browser through Jarvis's own driver.
- **Files changed outside Jarvis:** the watcher polls; it is not an OS change journal. In a very
  large tree a change appears after a few seconds (the poll interval stretches with walk time). A
  change made outside Jarvis while a task runs is attributed to that task.
- **Import repair covers Python** (`import`, `from … import`, relative imports, `import a.b as c`).
  - JavaScript, TypeScript and other languages are listed as unresolved for you to fix; they are
    never rewritten.
  - String references (paths in configs, `importlib` calls) are not rewritten.
  - When a module is moved out of its package, `from pkg import moved_module` resolves to the
    package `__init__`. The index marks it "unverified", not "missing", because the package could
    still provide that name.
- **Map scale:**
  - Hierarchy and Dependencies draw every indexed file, culled to the screen.
  - The force layout uses a Barnes-Hut approximation above 300 nodes. It was measured with a
    3,000-module project; see Measured results.
  - On a project whose imports cross folders at random, the Dependencies view becomes one dense
    ball rather than separate folder clusters. Use **Only**, **Focus** or **Depth** there.
  - Folders larger than the index limits, or ignored by `.gitignore`, appear in the folder panel
    as "not indexed" and have no dependency data.
- **Opening a large project for the first time** builds the repository index before the window
  shows the project: about 19 s for 3,000 files, and longer while antivirus scans files nobody
  has opened yet. Later opens only update the index.
- **Stopping a process by force:**
  - Closing the window shuts the model down cleanly.
  - Killing Jarvis by force (Task Manager, `taskkill /F`) ends llama-server too, through a
    Windows job object.
  - With the packaged exe, killing the outer `Jarvis.exe` by force leaves its inner process
    running. PyInstaller one-file executables always do this.
- **The packaged exe checks for `ml\runtime` and `ml\models` beside it** and refuses to start
  without them, even with `--no-model`. In the portable folder they are always present.
- **No 3D preview** for `make_3d_model` output (see above).
- **Integrated terminal:**
  - It runs one command at a time per line you type, with no keyboard input (stdin is closed).
    A program that waits for input ends rather than hangs, and full-screen programs (editors,
    `htop`, an interactive `python`) are not supported. Use a real terminal for those.
  - `jarvis …` typed there runs this installation's own CLI.
  - The integrated terminal is you typing, so it does not go through the agent's approvals.
- **Concurrent terminal and desktop sessions:**
  - Both can run on the same project. Each uses its own session file and both write the same
    repository index (SQLite, with locking).
  - The desktop does not see edits the terminal agent makes until its watcher picks them up;
    they show as changes made outside Jarvis.
