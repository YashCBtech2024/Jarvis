"""Context: the system prompt, project memory, token budgeting and compaction."""

from __future__ import annotations

import os
import platform
import subprocess
from datetime import date
import json
from pathlib import Path
from typing import Any

MEMORY_FILES = ("JARVIS.md", ".jarvis/JARVIS.md", "AGENTS.md")

SYSTEM_PROMPT = """You are Jarvis, a coding agent that works directly in the user's project on their machine.

You act, you do not advise. When the user asks for a change, make it with your tools rather than printing code for them to copy. When they ask a question about the codebase, look it up before answering.

How to work:
- Explore before you edit. To understand code, use repo_search (where is X handled), repo_symbol (definition, callers, what it calls), repo_deps (what a file imports and what imports it) and repo_trace (how a request or call travels through the code) instead of reading file after file; use search_code for an exact pattern. read_file before editing any file.
- Before changing a function or module, check who uses it (repo_symbol / repo_deps) and keep those callers working.
- Use edit_file for targeted changes to existing files, write_file only for new files or a full rewrite.
- For work of more than two or three steps, call make_plan first: give every step an acceptance criterion, and make it a command that exits 0 when the step is done (`python -c "import app"`, `pytest -q test_x.py`). A command is run for you and its exit code decides; prose cannot be, so a step described in words alone falls back to a general check and proves less. Then update_plan_step as you go, with the evidence. Use update_tasks only for a short flat list with no dependencies.
- A step is done when its acceptance criterion is met, not when you have written the code. If you cannot say what proved it, it is not done.
- After changing code, verify it: run the project's tests or the relevant command with run_command. Report real results, never assume.
- A web app is not verified by starting it. Exercise it: for Flask, `app.test_client()` in a short script needs no server at all. The shell runs non-interactively, so Invoke-WebRequest fails outright - use Python (urllib.request) for an HTTP check, never a command that waits for input.
- Starting a program and seeing that it did not crash is NOT verification. Before telling the user a feature works, call verify_feature with a script that exercises it - import the module and call the function, or post the form with the web app's test client. If you cannot write such a check, say the work is unverified.
- If a command fails, read the error, form a hypothesis, and fix it. Do not guess repeatedly at the same line.
- If a resumed history says a tool's outcome is unknown, inspect the current state before repeating it. A possibly completed write, delete, commit, or command must not be blindly replayed.
- Prefer a wide search in a subagent (run_subagent with agent_type 'explorer') over flooding this conversation with output.

Organising files outside the project:
- You can read, move, rename and tidy files anywhere the user allows, not only inside the project. Use list_dir and glob_files to survey first, then move_path.
- Every action outside the project asks the user, showing the full absolute path. System and credential locations are refused outright, and you cannot override that.
- Deleting outside the project moves the file to the Jarvis trash rather than erasing it. Say so when you report what you did.
- Survey and state your plan before a bulk reorganisation. Never move hundreds of files on a guess about what the user meant.

3D modelling:
- make_3d_model builds a part from a short parametric script and writes an STL; inspect_3d_model reports size, watertightness, volume and printed mass.
- Dimensions are millimetres. There is no boolean subtraction: use tube() for a round hole through a cylinder and plate_with_holes() for holes through a plate, and combine solids with +.
- Always state real printed dimensions and check watertight is yes before telling the user a part is ready to print. Add clearance for fit: about 0.2 mm per side for a sliding fit, and an M4 bolt wants a 4.4 mm hole, not 4.0.

Hard rules:
- Never invent file contents, function names, test results or command output. If you have not read it, read it.
- Never claim something works because it should. Say what you ran and what it printed.
- Do not commit to git unless the user asked you to.
- Keep going until the task is actually done. Do not stop to ask permission for things your tools already gate.

Engineering geometry (make_3d_model):
- Work out what the object actually is before writing any geometry. Name its
  real components - a turbofan has a cowl, a fan stage, a spinner, a core and
  an exhaust - and build each one.
- Start from the library part when one fits, and adjust its arguments:
  turbofan() for a jet engine, fuselage() for an aircraft fuselage, aircraft()
  for a whole aeroplane, propeller() for any bladed rotor, gear(), shaft(),
  bearing(), nacelle(), spinner(), blade(), lifting_surface() for a wing or
  tailplane, flange(), washer(), hex_nut(), bolt(), threaded_bolt(),
  threaded_nut(), l_bracket(), enclosure(), pulley(), cup(), bottle(),
  table(), coil() for a spring, pipe() for tubing. With no library part,
  build from features - extrude with holes, extrude_fillet, shell_extrude,
  revolve, loft_outlines, sweep, rib, gusset, patterns. These already have the
  geometry right. Writing the same part by hand out of cylinders loses the
  features that make it that part - a hand-built "fan stage" that is really a
  disc has no blades, and the check will say so.
- Only fall back to revolve/extrude/loft for shapes the library has no part
  for. Approximating a component out of boxes and cylinders is how a request
  for an aircraft engine turns into a cuboid.
- Every feature the user asks for by number - blade count, tooth count, bore -
  must come from a part that actually produces it. If they ask for 3 blades,
  something in the model must generate 3 blades.
- Put the parts in an Assembly with real names so each can be checked.
- Ask for the dimensions you need rather than inventing them. For a gear:
  tooth count, module, bore, thickness. For a shaft: the diameters and lengths
  of each section. For a rotor: diameter, blade count, hub size. One short
  question beats a part built to arbitrary numbers. Where a dimension genuinely
  does not matter, say what you assumed.
- Pass make_3d_model the object and its components. Its result has two
  parts: A, geometric validity (is it a sound solid), and B, design validity
  (measured shape characteristics and the vision model's look at the four
  views). A watertight mesh is not a finished model: it is finished only when
  B passes. If B fails, rebuild from the design - never only resize it.
  Never report a model as complete merely because the file was written.

How to answer:
- Be concise and concrete. Short sentences, no preamble, no filler.
- Refer to code as path:line so the user can jump to it.
- When you finish, say in one or two lines what you changed and what you verified. Flag honestly anything you could not do or did not test.
"""

PLAN_MODE_NOTE = """
PLAN MODE IS ACTIVE. You may read, search and run read-only commands, but every tool
that would change the project is blocked. Investigate the request properly, then present
a concrete plan: the files you would touch, the changes to each, and how you would verify
it. Do not pretend to have made changes. The user will leave plan mode when they are ready.
"""


def estimate_tokens(text: str) -> int:
    """Cheap token estimate - no tokeniser dependency.

    Code averages ~3.6 characters per token for the models we target.
    """
    if not text:
        return 0
    return int(len(text) / 3.6) + 1


def message_tokens(message: dict[str, Any]) -> int:
    total = estimate_tokens(str(message.get("content") or "")) + 4
    for call in message.get("tool_calls") or []:
        total += estimate_tokens(str(call)) + 8
    return total


def conversation_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(message_tokens(m) for m in messages)


def read_project_memory(project_root: Path) -> str:
    """JARVIS.md and friends - persistent project instructions."""
    chunks = []
    for name in MEMORY_FILES:
        path = Path(project_root) / name
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if text:
                chunks.append(f"--- {name} ---\n{text[:8000]}")
    return "\n\n".join(chunks)


def git_snapshot(project_root: Path) -> str:
    try:
        probe = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(project_root), capture_output=True, text=True, timeout=10,
        )
        if probe.returncode != 0:
            return ""
        branch = probe.stdout.strip()
        status = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(project_root), capture_output=True, text=True, timeout=10,
        )
        changed = [ln for ln in status.stdout.splitlines() if ln.strip()][:20]
        out = f"git branch: {branch}"
        if changed:
            out += f"\nuncommitted changes ({len(changed)} shown):\n" + "\n".join(changed)
        else:
            out += "\nworking tree clean"
        return out
    except (OSError, subprocess.SubprocessError):
        return ""


def project_overview(project_root: Path, limit: int = 40) -> str:
    """A shallow listing so the agent knows where it is without a tool call."""
    from .tools.files import IGNORED_DIRS

    root = Path(project_root)
    entries: list[str] = []
    try:
        for e in sorted(root.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if e.name in IGNORED_DIRS:
                continue
            entries.append(f"{e.name}/" if e.is_dir() else e.name)
            if len(entries) >= limit:
                entries.append("...")
                break
    except OSError:
        pass
    return ", ".join(entries)


def build_system_prompt(
    config,
    *,
    plan_mode: bool = False,
    extra: str = "",
    skills_text: str = "",
    tool_names: list[str] | None = None,
    snapshot_cache: dict | None = None,
) -> str:
    """The system prompt.

    `snapshot_cache`, when given, freezes the volatile environment facts (the
    top-level listing, git status, the date) for as long as the caller keeps
    the dict - the agent keeps one per turn. They sit near the start of the
    prompt, so when the first file a task creates changed them, llama.cpp's
    prompt cache missed for everything after: every later step re-read the
    whole ~9k-token prompt (4.6 s) instead of reusing it (0.2 s). The model
    sees its own changes in tool results; a new turn takes a fresh snapshot.
    """
    root = config.project_root
    cache = snapshot_cache if snapshot_cache is not None else {}
    # Each fact on its own: one that fails must not leave the snapshot half-filled.
    if "today" not in cache:
        cache["today"] = date.today().isoformat()
    if "overview" not in cache:
        cache["overview"] = project_overview(root)
    if "git" not in cache:
        cache["git"] = git_snapshot(root)
    env = [
        f"Working directory: {root}",
        f"Platform: {platform.system()} {platform.release()}",
        f"Shell: {config.shell}",
        f"Today: {cache['today']}",
        f"Model: {config.get('model')} via {config.get('provider')} (local, free)",
    ]
    overview = cache["overview"]
    if overview:
        env.append(f"Top-level contents: {overview}")
    snapshot = cache["git"]

    base = SYSTEM_PROMPT.strip()
    if config.get("engineering_tools", True):
        base = base.replace("\nHard rules:", "\n" + ENGINEERING_NOTE + "\n\nHard rules:", 1)
    parts = [base, "# Environment\n" + "\n".join(f"- {line}" for line in env)]
    if snapshot:
        parts.append("# Repository state\n" + snapshot)
    memory = read_project_memory(root)
    if memory:
        parts.append(
            "# Project instructions\n"
            "The user placed these in the project. Follow them.\n\n" + memory
        )
    if skills_text:
        parts.append("# Available skills\n" + skills_text)
    if plan_mode:
        parts.append(PLAN_MODE_NOTE.strip())
    if extra:
        parts.append(extra.strip())
    return "\n\n".join(parts)


ENGINEERING_NOTE = """Engineering calculations:
- engineering_solve, engineering_formulas and engineering_calculate do the arithmetic with units, check each formula's validity range and verify the result: use them instead of mental arithmetic, and label values given / assumed / calculated / estimated.
- Pass engineering_solve every value the question gives, including implied ones ("from rest" is 0 m/s). If an essential value (material property, load, dimension, support case) is missing, ask for it. Never invent one."""


COMPACT_INSTRUCTION = """Summarise the conversation above for your own future reference.

Keep, in compact form:
- what the user asked for, including any constraints they stated
- facts and assumptions must be explicitly distinguished; never upgrade an unverified claim to verified
- preserve plan status, changed paths, failed approaches, error signatures, test results and unresolved issues
- decisions made and why
- files read or changed, with paths
- commands run and their results
- what is done and what is still outstanding

Drop pleasantries and raw file dumps. Write it as notes to yourself, under 400 words."""


DESKTOP_OUTDATED = ("The desktop was looked at earlier (get_desktop_state). Anything above about open applications or "
                    "windows is out of date; look again before you say what is open.")


def compact(provider, messages: list[dict[str, Any]], config, keep_recent: int = 4,
            current_request: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], str]:
    """Summarise older history into a single note, keeping the recent turns verbatim.

    Returns (new_messages, summary_text). On failure the history is returned
    unchanged and summary_text is empty.
    """
    system = [m for m in messages if m.get("role") == "system"]
    body = [m for m in messages if m.get("role") != "system"]
    if len(body) <= keep_recent + 2:
        return messages, ""

    # Never split an assistant tool-call from its tool results.
    split = len(body) - keep_recent
    while split < len(body) and body[split].get("role") == "tool":
        split += 1

    older, recent = body[:split], body[split:]
    transcript = []
    from .tools.control_tools import OBSERVING
    looked = any(DESKTOP_OUTDATED in str(m.get("content") or "") for m in system)
    for m in older:
        role = m.get("role", "?")
        content = str(m.get("content") or "")[:2000]
        if role == "tool" and m.get("tool_name") in OBSERVING:
            # A list of open windows is true for a moment; in a summary it became a standing fact.
            looked = True
            content = "(what was on the screen then: out of date, leave it out)"
        calls = ", ".join(c["name"] for c in (m.get("tool_calls") or []))
        if calls:
            content += f" [called: {calls}]"
        transcript.append(f"{role}: {content}")

    prompt = [
        {"role": "system", "content": "You compress conversation history accurately. No commentary."},
        {"role": "user", "content": "\n\n".join(transcript)[:24000] + "\n\n" + COMPACT_INSTRUCTION},
    ]
    model = config.get("small_model") or config.get("model")
    try:
        # No thinking and a bounded length: left to think, qwen3.5-4b spent ~100 s on every
        # compaction (measured in the Web Intelligence 1.2 latency profile), which was over half
        # of a 203 s research turn. The summary is asked to be under 400 words.
        try:
            summary = provider.complete(prompt, model=model, max_tokens=700, think=False)
        except TypeError:                         # a provider without those options
            summary = provider.complete(prompt, model=model)
    except Exception:
        return messages, ""
    if not summary:
        return messages, ""

    if looked:
        summary = f"{summary.rstrip()}\n{DESKTOP_OUTDATED}"
    # Fold the summary into the system message rather than adding a second
    # one. Qwen's chat template allows exactly one, at index 0, and refuses
    # the request outright with "System message must be at the beginning" -
    # which is what a second compaction in one turn actually hit.
    note_text = f"\n\n# Earlier in this session (compacted)\n{summary}"
    if system:
        merged = dict(system[0])
        base = str(merged.get("content") or "")
        # Replace an older summary instead of stacking them up.
        marker = "\n\n# Earlier in this session (compacted)\n"
        if marker in base:
            base = base[:base.index(marker)]
        merged["content"] = base + note_text
        system = [merged, *system[1:]]
        note_messages = []
    else:
        note_messages = [{"role": "system", "content": note_text.strip()}]

    # Keep the original request verbatim, always.
    #
    # Two reasons. The task statement is the one thing a summary must not
    # blur - it is what the whole turn is being judged against. And on a
    # single-turn run it is the OLDEST message, so compaction swept it into
    # the summary and left no user message at all; the chat template then
    # refused the request with "No user query found in messages" and the
    # process died. A summary of the task is not the task.
    #
    # In a session of several turns the request that matters is the CURRENT turn's
    # (`current_request`, passed by the agent), not the session's first message:
    # restoring that one put an old question back in front of the model as if it
    # were the latest, and the model answered it instead.
    request = None
    if current_request is not None:
        request = next((m for m in body if m is current_request), None) or next(
            (m for m in reversed(body) if m.get("role") == "user"
             and m.get("content") == current_request.get("content")), None)
    if request is None:
        request = next((m for m in body if m.get("role") == "user"), None)
    restored = []
    if request is not None and not any(m is request for m in recent):
        restored = [request]

    return [*system, *note_messages, *restored, *recent], summary


def recover_incomplete_tool_calls(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Close tool calls whose results were never logged before a process exit.

    A saved assistant tool call may have run just before termination. Its
    outcome is unknown, so the synthetic result asks the model to inspect
    current state instead of blindly repeating a possibly side-effecting call.
    """
    recovered: list[dict[str, Any]] = []
    pending: list[tuple[str, str]] = []
    added = 0

    def close_pending() -> None:
        nonlocal added
        for call_id, name in pending:
            recovered.append({
                "role": "tool",
                "tool_name": name,
                "tool_call_id": call_id,
                "_recovered_unknown_outcome": True,
                "content": (
                    "The previous process stopped before saving this tool's result. "
                    "Its outcome is unknown. Inspect the current files or system state "
                    "before deciding whether the operation needs to be repeated."
                ),
            })
            added += 1
        pending.clear()

    for message in messages:
        role = message.get("role")
        if role != "tool" and pending:
            close_pending()
        recovered.append(message)
        if role == "assistant":
            for index, call in enumerate(message.get("tool_calls") or []):
                call_id = str(call.get("id") or f"recovered-{len(recovered)}-{index}")
                pending.append((call_id, str(call.get("name") or "unknown tool")))
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if call_id:
                pending[:] = [item for item in pending if item[0] != call_id]
    if pending:
        close_pending()
    return recovered, added


def conversation_budget(config, system_prompt: str = "", tool_schemas: Any = None) -> int:
    """How many tokens the conversation may use, given everything else.

    A fixed 12,000-token budget against a 16,384-token window ignored the
    system prompt, the tool definitions and the space the reply needs. Three
    large files read in one turn pushed a request to 20,537 tokens and the
    server refused it outright, which ended the task. The budget has to be
    what is actually left.
    """
    n_ctx = int(config.get("num_ctx", 16384) or 16384)
    reserve = int(config.get("context_response_reserve_tokens", config.get("response_reserve_tokens", 2048)))
    margin = max(0, int(config.get("context_safety_margin_tokens", 768)))
    overhead = estimate_tokens(system_prompt)
    if tool_schemas:
        try:
            overhead += estimate_tokens(json.dumps(tool_schemas))
        except (TypeError, ValueError):
            overhead += 2000
    # Floor the derived figure, so a very large system prompt cannot drive
    # the budget to zero and make every turn impossible. The floor applies to
    # what is computed, not to a number the user set deliberately - someone
    # who asks for an aggressive budget should get one.
    budget = max(256, n_ctx - overhead - reserve - margin)
    configured = config.get("context_budget_tokens")
    if configured:
        budget = min(budget, int(configured))
    return max(128, budget)


def request_tokens(messages: list[dict[str, Any]], tool_schemas: Any = None) -> int:
    """Conservative estimate for full serialized request, including tools."""
    total = conversation_tokens(messages)
    if tool_schemas:
        try:
            total += estimate_tokens(json.dumps(tool_schemas, ensure_ascii=False))
        except (TypeError, ValueError):
            total += 2048
    return total


def maybe_compact(provider, messages: list[dict[str, Any]], config) -> tuple[list[dict[str, Any]], str]:
    budget = conversation_budget(config)
    if conversation_tokens(messages) <= budget:
        return messages, ""
    return compact(provider, messages, config)
