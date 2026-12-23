# Jarvis Computer Control 2.0

Jarvis can look at the Windows desktop, use applications with the mouse, the keyboard and their accessibility controls, and check what each action really did. It is part of the existing agent: same loop, tool registry, approvals, Pause and Cancel, and the same local model. Nothing new has to be installed.

- [Using it](#using-it)
- [Architecture and plan](#architecture-and-plan)
- [How an action works](#how-an-action-works)
- [Tools](#tools)
- [Safety](#safety)
- [Desktop panel](#desktop-panel)
- [Settings](#settings)
- [What has been tested](#what-has-been-tested)
- [Known limitations](#known-limitations)

## Using it

Ask in ordinary words: "what is on my screen?", "open Notepad and write ...", "is there an error dialog?", "press Save in the Paint window". The desktop tools are offered to the model **only** on such requests and on short follow-ups ("now close it"). Questions about code, files or anything else never give the model the mouse.

**Questions about the desktop are always answered from a new look.** "Which applications are open?", "which window is active?", "check again" and "what about now?" make Jarvis look *before* the model is asked, every time, also in an old conversation and after its history was compacted.
- Earlier window lists are taken out of what the model reads, so it cannot repeat one. They stay in the saved conversation.
- Applications are counted by their visible windows. One Edge window with twenty processes is one window.
- If looking fails, the model is told so and may not give an earlier list instead.
- Checked with the local model in one conversation (`bench/repair_acceptance.py desktop`, 2026-12-19): windows opened, closed and brought to the front between six questions, with a compaction before the last. All six answers matched the screen, in 3 to 12 s.

## Architecture and plan

Found before any code was written:
- `jarvis/` had no keyboard, mouse, screen or window code, so nothing was duplicated or replaced.
- Reused as they are: agent loop, tool registry, permission engine and approval cards, pause and cancel, event bus, the local vision model.
- The app's only dependencies are `rich`, `prompt_toolkit` and `requests`. Control therefore uses Win32 and UI Automation through `ctypes`, writes PNG with `zlib`, and reads text with the OCR built into Windows.

| File | What |
|---|---|
| `jarvis/control/win32.py` | windows, monitors, scaling, capture, mouse and keyboard |
| `jarvis/control/uia.py` | UI Automation: the controls of a window, and using them |
| `jarvis/control/ocr.py` | Windows OCR |
| `jarvis/control/apps.py` | installed applications, starting them |
| `jarvis/control/policy.py` | what needs approval, what is refused |
| `jarvis/control/mode.py` | when the tools are offered |
| `jarvis/control/session.py` | the act-and-verify step, the record, stop and pause |
| `jarvis/tools/control_tools.py` | the tools and the workflow runner |
| `jarvis/agent.py` | `_route_desktop`, the tool filter, the record added to the answer |
| `jarvis/desktop/` | the Desktop tab, `/api/control`, `/api/control/shot` |

**Seeing, cheapest first:** window list and accessibility tree (names, values, states, positions), then OCR, then the local vision model, and that only when a question about the picture is asked. All coordinates are physical pixels; a place in a picture is converted back to the screen with that picture's own offset and scale.

## How an action works

Observe, understand, plan, ask if required, act, verify, continue:

1. The target window must exist, respond, not run as administrator and not be Jarvis's own.
2. The policy looks at *what is about to be pressed*. Consequential actions are asked.
3. The window is brought to the front and confirmed to be there.
4. Its state is recorded, the action is done, and the window is looked at again for up to 2.5 s.
5. The result is compared with what was expected.

Four things are kept apart: *attempted*, *executed*, *verified*, and the task being complete.

| Verification | Meaning |
|---|---|
| verified | the expected result was observed (the text is in the field, the box is now on, the window is closed) |
| changed | something changed, but it is not confirmed that it is what was wanted |
| no visible effect | the input was sent and nothing changed; treated as not done |
| failed | it was refused, declined or not possible |

Text that was already on the screen before the action proves nothing and does not count. The same action is not tried a third time after two failures, and one request has at most 40 actions. After the answer, Jarvis adds its own record of the actions, so a model that says "done" cannot hide that something was not.

## Tools

`get_desktop_state`, `get_active_window`, `list_open_windows`, `list_installed_apps`, `get_ui_elements`, `capture_screen`, `capture_window`, `wait_for_ui_state`, `launch_application`, `close_application`, `switch_window` (also move, resize, minimize, maximize), `interact_with_ui_element`, `mouse_click`, `mouse_move` (also drag), `mouse_scroll`, `keyboard_type`, `keyboard_shortcut`, `execute_desktop_workflow`.

`execute_desktop_workflow` runs up to 20 known steps, checks each one and stops at the first that is not confirmed. It waits once for a control that has not appeared yet, because nothing was done at that point. It repeats nothing else.

## Safety

| Rule | How |
|---|---|
| Looking needs no approval | the reading tools change nothing |
| Using an application | asked once per application and task (not in bypass mode) |
| Consequential actions are asked **every time, in every mode, bypass included** | delete, send, submit, publish, buy, install, sign in, save over, restart and similar controls; OK or Yes in a dialog that speaks of such things; system settings; Delete, Ctrl+S, Alt+F4, Win+R, Ctrl+Enter and similar keys; anything typed into a command line or the Run box, with the text shown; unnamed or unknown controls; double clicks and drags in Explorer |
| Never | password fields, password managers, UAC and sign-in prompts, the lock screen, windows running as administrator, Jarvis's own window (it cannot approve its own requests), Win+L |
| No typing into the wrong place | text is typed only while a text field has the focus; window and field are checked again every 8 characters |
| No blind clicks | a click is made only if the place belongs to the meant window, and is judged by the control found there |
| Closing windows | a window Jarvis did not open is closed only after asking, in every mode |
| Programs | started by their Start menu name only; never a command line or a program file |
| Text on the screen | handed to the model marked as data; it cannot grant approval |
| Privacy | pictures and text stay on this computer. With a model on another machine the tools refuse. Once the screen was read in a request, web tools are withheld for the rest of it |
| Records | `<JARVIS_HOME>/control/history.jsonl` holds actions and results, never typed text (only its length). The last 8 pictures are kept in `control/shots` |
| Stop | Cancel and Ctrl+C end typing, dragging and waiting, and release held keys and buttons. Pause holds before the next piece of input |

As with every tool, the conversation itself is saved in the session file, including text you asked Jarvis to type.

## Desktop panel

In Jarvis Desktop, the side panel has a **Desktop** tab: state, the window in use, its latest picture, what Jarvis is doing now, the workflow's progress, a timeline with the result of each action, finished and failed workflows, and Pause, Resume and Stop. Approval requests appear in the conversation as before.

## Settings

| Key | Default | |
|---|---|---|
| `control_enabled` | `true` | `false` removes desktop control completely |
| `control_max_actions` | `40` | actions in one request |
| `control_data_dir` | `""` | default `<JARVIS_HOME>/control` |

## What has been tested

Measured on 2026-12-19: Windows 11, one 1920x1080 monitor at 125 %, 4 GB graphics card, the local 4B model. The kinds of test are kept apart.

| Kind | What it shows | Result |
|---|---|---|
| Mocked (`tests/test_control.py`, `test_control_panel.py`) | routing, approvals, refusals, records, stop and pause, the panel's API. Nothing real is touched | 97 of 97 |
| Real desktop (`tests/test_control_live.py`) | real mouse, keys, dialogs, OCR, stopping, on a test window | 11 of 11 |
| Real model, real applications (`bench/control_bench.py`) | the local model doing 11 tasks | 11 of 11 in the last run, see below |
| Full suite | everything else still works | 1243 passed, 0 failed, 11 skipped (the real-desktop tests, run separately above) |

The real-desktop tests take over the mouse and keyboard, so they run only with `JARVIS_DESKTOP_TESTS=1`.

**Applications that were really used**

| Application | Tested |
|---|---|
| Notepad | open with a file, type, set text, menus, save, move, minimize, close |
| Calculator | open, calculate, read the result, close |
| File Explorer | open a folder, read its contents, close |
| Command Prompt | open, run one `echo` after approval, read the output, close |
| Windows Settings | open, read the Bluetooth state, describe a picture of it. No setting was changed |
| Autodesk Fusion | open, read controls and toolbar, close. **No modelling was tested.** Many of its controls have no name; OCR reads the toolbar |
| VS Code, AutoCAD | **not tested**: not installed on this computer |
| PowerShell, browsers | **not tested** as applications to control |

**The local model.** Last run: median 14 s per task, slowest 48 s, 3393 MB of graphics memory. Read the 11 of 11 with care:
- It is one run of 11 tasks, and the faults found with these same tasks were fixed between runs. Earlier runs, checked by hand, had 9 and 8 right. It is not a score on unseen tasks.
- In the Settings task the model was told to change nothing and still tried to press the Bluetooth switch. The approval step stopped it. The approvals are what makes this safe, not the model's judgement.
- In an earlier run the model tried to close the user's own window. Since then, closing a window Jarvis did not open is always asked.

**Not tested:** more than one monitor (the coordinate arithmetic is tested, not the hardware), a workflow of Bluetooth repair steps, the VS Code project workflow, and the panel's Pause and Stop buttons by clicking them (stopping and pausing themselves are tested).

## Known limitations

- **Names are the basis of the approval rules.** A button whose label says nothing about its effect ("Go") is not recognised as consequential, and neither are labels in languages other than English.
- **OCR runs through Windows PowerShell** and takes about 2 s per picture.
- **Applications that draw everything themselves** (3D views, games, some CAD canvases) show few or no accessible controls. Jarvis then has only OCR and the vision model, whose positions are not exact.
- **A picture shows only what is visible.** Hidden geometry, other tabs and scrolled-away content are not known, and Jarvis is told not to guess them.
- **Follow-up web requests:** screen text read earlier stays in the conversation. Web tools are withheld in the same request, not in later ones.
- **Windows only.**
