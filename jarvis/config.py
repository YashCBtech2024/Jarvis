"""Layered configuration.

Precedence (lowest to highest):
    built-in defaults -> ~/.jarvis/settings.json -> <project>/.jarvis/settings.json -> CLI overrides
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    # --- provider ---
    "provider": "local",   # our own llama.cpp process; Ollama no longer required
    "model": None,  # None => auto-pick the best model in ml/models
    "small_model": None,  # used for compaction/titles; falls back to `model`
    "base_url": "http://localhost:11434",  # only used by the ollama provider
    "temperature": 0.2,
    # 2026-12-13: raised from 16384 after measuring both on this machine.
    # Counter-intuitively the larger window costs LESS video memory, because
    # a q8_0 KV cache halves the per-token cost and 1.5x the tokens at half
    # the price is 0.75x: measured peak 3666 MiB against 3753 MiB at 16384,
    # on a 4094 MiB card. Roll back with config/rollback-16k.json or
    # JARVIS_NUM_CTX=16384 with JARVIS_KV_CACHE_TYPE unset.
    "num_ctx": 24576,
    "short_tool_descriptions": True,   # tools the request has no use for are described to the model in one line (tools/focus.py)
    "prompt_cache_mb": 2048,   # RAM the model server may keep earlier prompts in (its own default is 8 GB); 0 = none
    "kv_cache_type": "q8_0",  # None | "q8_0" | "q4_0" - quantise the KV cache
    # How many failures one turn may absorb before recovery stops
    # offering guidance and tells the model to report the blocker,
    # and how many identical attempts count as going in circles.
    # Stop re-running an operation that has already failed its repeat limit.
    # Set False to restore the old behaviour of letting it run every time.
    # Require make_plan once a turn proves itself complex. False restores
    # the old behaviour, where the system prompt asked and nothing enforced.
    # Diagnose-change-recheck around a failed verification. False restores
    # the old behaviour, where findings went back with no memory between
    # attempts. repair_attempts bounds it: there is no unlimited loop.
    "repair_loop": True,
    "repair_attempts": 3,
    # When the request is to repair failing tests and they still fail at the end, that work is undone and the repair is
    # started afresh in a clean copy of the project. Only a repair that passes the original tests is taken over
    # (brain/attempts.py). The number counts the first attempt: 1 turns this off. No new attempt begins after the seconds below.
    # The first attempt has no time limit as long as it gets somewhere. It ends when it has taken `fresh_first_s` and this many
    # test runs in a row, each after a change, had no fewer failures than before.
    "fresh_attempts": 3,
    "fresh_first_s": 240,
    "fresh_first_stale": 3,
    "fresh_attempts_s": 600,
    "fresh_attempt_s": 240,          # one attempt; after it no tool answers any more
    "fresh_attempt_steps": 15,
    "require_plan": True,
    "plan_required_after_steps": 6,
    "block_spent_calls": True,
    "recovery_budget": 6,
    "recovery_repeat_limit": 3,
    # Ask for the interpretation and the assumptions before acting on a
    # request that does not say enough to have one right answer.
    "scoping_check": True,
    # Contradict a success claim that no independent check supports.
    "completion_gate": True,
    # Run the project's own tests as part of verification. Costs real
    # seconds on a large suite; turn it off there rather than losing
    # the other probes.
    "probe_tests": True,
    # "related": after a known change, run only the tests that import the
    # changed files (up to three import levels); unknown changes and changes
    # to conftest.py / pytest.ini / pyproject.toml still run every test.
    # "all": run the whole suite after every change (the old behaviour).
    "probe_tests_scope": "related",
    # --- agent ---
    # Steps per segment. At the end of a segment the state is saved and, if the
    # task is getting somewhere, the next one begins by itself (brain/supervisor.py).
    "max_steps": 40,
    "auto_continue": True,        # False: stop after max_steps, as before
    "max_total_steps": 400,       # for one task, over all segments; 0 = no limit
    "max_task_hours": 4,          # working time for one task; 0 = no limit
    "idle_steps": 12,             # steps without progress before the approach must change
    "track_deliverables": True,   # check that the files a project request asks for exist
    # Soft wall-clock budget per task, in seconds. Past it the model gets one
    # note to finish what is started and report what is not done; nothing is
    # stopped. 0 turns it off. Per-turn timings go to JARVIS_HOME/timings.jsonl.
    "task_time_budget_s": 900,
    # Stop one response's thinking after this many characters (~4 per token)
    # if it has produced no answer and no tool call yet, and ask for the next
    # action. A real call thought for 232 s (35k chars) and then did nothing;
    # ordinary steps think for under 1k. 0 turns it off.
    "max_thinking_chars": 12000,
    # Refuse an identical tool call repeated with nothing changed in between
    # (3rd for edits/commands, 4th for reads); searches that differ only in
    # how much context they show count as identical.
    "block_repeated_calls": True,
    # Tell the model which capability a request needs: a picture
    # (generate_image), a diagram, a chart, a 3D part, or code. See IMAGEGEN.md.
    "visual_routing": True,
    # PDF vision (PDF.md). The coding model's vision projector (mmproj-*.gguf in
    # ml/models, matched to the weights by name) lets read_pdf look at scans,
    # handwriting, pictures and diagrams. "" finds it, "off" disables it, or a
    # path. It stays in system RAM unless vision_on_gpu: on a 4 GB card that
    # keeps the coding model's VRAM unchanged, for ~6 s more per page.
    "vision_projector": "",
    "vision_on_gpu": False,
    # make_3d_model shows the four rendered views to the vision model and asks
    # what the object is, without saying what it should be (cad_design.py).
    # About 30 s a model. Off: only the measured design checks run.
    "cad_visual_review": True,
    # Engineering Intelligence (ENGINEERING.md). An engineering calculation gets a
    # note with the problem-solving workflow and the engineering_* tools; the
    # arithmetic in the final answer is recomputed and wrong links sent back once.
    "engineering_assist": True,
    "engineering_verify_answers": True,
    # Off removes the engineering_* tools and their prompt note entirely.
    "engineering_tools": True,
    # None means "work it out from num_ctx, the prompt and the tools".
    # A number here caps it instead.
    "context_budget_tokens": None,
    "context_safety_margin_tokens": 768,
    "context_response_reserve_tokens": 2048,
    "tool_output_limit": 12000,
    "command_output_limit": 8000,
    "thinking": True,
    # --- permissions ---
    "permission_mode": "default",  # default | plan | acceptEdits | yolo
    "rules": {},  # e.g. {"Bash(git status*)": "allow", "Bash(rm *)": "deny"}
    "shell": None,  # None => powershell on Windows, bash elsewhere
    "command_timeout": 120,
    # --- memory and self-evaluation ---
    "memory_enabled": True,
    "memory_recall": True,         # inject relevant notes at the start of a turn
    "memory_learns": True,         # record corrections and verified solutions
    "memory_recall_limit": 6,
    "memory_token_budget": 600,
    "shared_memory_recall": True,  # also use the shared memory of the Agents workspace: approved, allowed, relevant only
    "shared_memory_limit": 6,
    "shared_memory_token_budget": 500,
    "self_check": True,
    "probe_changes": True,   # import/route probes on changed files before finishing            # structural review before claiming completion
    # --- file access outside the project ---
    # Folders Jarvis may organise once you approve each action. System and
    # credential locations are refused regardless of what is listed here.
    "file_access.allowed_roots": [
        "~/Desktop",
        "~/Documents",
        "~/Downloads",
        "~/Pictures",
        "~/Music",
        "~/Videos",
    ],
    # --- ui ---
    "show_thinking": False,
    "theme": "dark",
    # --- desktop app (python -m jarvis.desktop; see DESKTOP.md) ---
    "desktop_show_thinking": True,          # show model reasoning in the conversation
    "desktop_mcp": True,                    # connect mcp_servers in the desktop as the CLI does
    "desktop_repair_preview": True,         # after a move/rename, propose reference fixes
    "desktop_allow_fileops_while_busy": False,  # map/explorer file operations during a task
    # --- voice input (offline speech recognition; see VOICE.md) ---
    "voice_enabled": True,          # show the microphone in the message box
    "voice_language": "auto",       # a language code such as "en" or "hi", or "auto" to detect it
    "voice_model": "",              # file name in ml/voice/models; "" picks the fast base model, or what is present
    "voice_device": "",             # microphone name; "" is the Windows default
    "voice_max_seconds": 300,       # one recording at most
    "voice_threads": 0,             # processor threads for recognition; 0 picks up to 4
    # --- image generation (generate_image; see IMAGEGEN.md) ---
    "image_backend": "local",       # "local" (stable-diffusion.cpp, offline) | "off"
    "image_model": "",              # file name in ml/imagegen/models; "" picks DreamShaper if present
    "image_width": 512,
    "image_height": 512,
    "image_steps": 25,
    "image_output_dir": "images",   # default folder inside the project
    "image_offload_to_cpu": True,   # weights live in RAM, move to VRAM only while computing
    "image_idle_unload_s": 600,     # stop the image server after this many idle seconds (0 = never)
    # --- Web Intelligence (WEB.md) ---
    # "on_request": the internet is used only when the user explicitly asks to
    # search, browse, research or open a website. "offline": never ("Jarvis,
    # work offline" sets this; "go online" clears it).
    "web_mode": "on_request",
    "web_browser_enabled": True,
    "web_browser_backend": "auto",     # auto (Playwright if installed, else CDP) | playwright | cdp
    "web_browser_channel": "msedge",   # the installed browser Playwright drives; no download
    "web_browser_path": "",            # or an explicit msedge.exe / chrome.exe
    "web_browser_images": False,       # images off: less memory and bandwidth
    "web_browser_idle_s": 300,         # close the browser after this many idle seconds
    "web_browser_max_mb": 1000,        # restart the browser above this much private RAM
    "web_timeout_s": 20,
    "web_min_interval_s": 1.0,         # per-host politeness interval (robots Crawl-delay can raise it)
    "web_max_page_mb": 8,
    "web_max_download_mb": 50,
    "web_download_dirs": [],           # approved download folders besides <JARVIS_HOME>/web/downloads
    "web_allow_executable_downloads": False,
    "web_allow_private_hosts": False,  # never let a page reach localhost / the LAN
    # "marginalia" (a free general web index) is supported but off: its public API
    # did not answer within 25 s in testing (2026-12-18). Add it back here to try it.
    "web_search_sources": ["wikipedia", "openalex", "arxiv", "stackexchange", "ntrs", "crossref", "doaj",
                           "hackernews"],
    "web_search_deadline_s": 8,        # a search source slower than this is skipped
    "web_searxng_url": "",             # a SearXNG instance you run yourself, e.g. http://localhost:8888
    "web_data_dir": "",                # default <JARVIS_HOME>/web
    "web_research_deadline_s": 150,    # one research run stops opening sources after this
    "web_research_pdf_pages": 15,      # pages of each downloaded paper read by web_research
    "web_source_bases": {},            # {source: base URL} - point a search source elsewhere (tests)
    "web_preresearch": True,           # an explicit search/research request is researched before the model answers
    "web_research_thinking": False,    # let the model deliberate before answering from gathered evidence (slower)
    "web_evidence_check": True,        # append the claim-by-claim evidence check and the source list
    "web_research_profiles": {},       # override quick/standard/deep, e.g. {"quick": {"budget_s": 10}}
    "web_research_cache_max_age_h": 72,  # reuse pages read this recently, labelled cached (0 = never)
    "control_enabled": True,           # desktop control tools, on turns that ask for the desktop (CONTROL.md)
    "control_max_actions": 40,         # desktop actions in one request
    "control_data_dir": "",            # default: <JARVIS_HOME>/control
    "web_research_browser_fallback": True,  # re-read up to 2 JavaScript-built pages per research run in the browser
    # --- extensions ---
    "mcp_servers": {},
    "hooks": {},
}

# Preference order when auto-selecting a model: bigger/tool-capable first.
_MODEL_PREFERENCE = ["qwen3", "qwen2.5-coder", "qwen", "llama3", "mistral", "granite", "gemma"]


def user_config_dir() -> Path:
    override = os.environ.get("JARVIS_HOME")
    if override:
        return Path(override)
    return Path.home() / ".jarvis"


def project_config_dir(project_root: Path) -> Path:
    return Path(project_root) / ".jarvis"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    """Resolved settings for one run."""

    def __init__(self, values: dict[str, Any], project_root: Path):
        self._values = values
        self.project_root = Path(project_root).resolve()

    # -- access ---------------------------------------------------------
    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._values[key] = value

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self._values)

    # -- derived paths ---------------------------------------------------
    @property
    def sessions_dir(self) -> Path:
        d = user_config_dir() / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def shell(self) -> str:
        configured = self.get("shell")
        if configured:
            return configured
        return "powershell" if os.name == "nt" else "bash"

    # -- persistence -----------------------------------------------------
    def save_user_setting(self, key: str, value: Any) -> Path:
        """Persist one setting to the user-level settings file."""
        path = user_config_dir() / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = _read_json(path)
        data[key] = value
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self._values[key] = value
        return path

    @classmethod
    def load(cls, project_root: Path | None = None, overrides: dict[str, Any] | None = None) -> "Config":
        root = Path(project_root or Path.cwd()).resolve()
        values = _deep_merge(DEFAULTS, _read_json(user_config_dir() / "settings.json"))
        values = _deep_merge(values, _read_json(project_config_dir(root) / "settings.json"))
        values = _deep_merge(values, _env_overrides())
        if overrides:
            values = _deep_merge(values, {k: v for k, v in overrides.items() if v is not None})
        return cls(values, root)


#: Environment overrides, so one run can be pointed at a different model or
#: backend without editing any settings file. The benchmark harness uses these
#: to compare two models under identical conditions.
_ENV_KEYS = {
    "JARVIS_PROVIDER": "provider",
    "JARVIS_MODEL": "model",
    "JARVIS_MODEL_PATH": "model_path",
    "JARVIS_BASE_URL": "base_url",
    "JARVIS_NUM_CTX": "num_ctx",
    "JARVIS_KV_CACHE_TYPE": "kv_cache_type",
    "JARVIS_N_GPU_LAYERS": "n_gpu_layers",
}


def _env_overrides() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for env_name, key in _ENV_KEYS.items():
        raw = os.environ.get(env_name)
        if raw:
            out[key] = int(raw) if key in ("num_ctx", "n_gpu_layers") else raw
    return out


def _param_billions(name: str) -> float:
    """Pull the parameter count out of a tag like 'qwen3.5:4b-8k' -> 4.0."""
    import re

    match = re.search(r"[:\-](\d+(?:\.\d+)?)b\b", name.lower())
    return float(match.group(1)) if match else 0.0


def pick_default_model(available: list[str], vram_gb: float = 4.0) -> str | None:
    """Choose the most capable installed model that still fits comfortably.

    Ranking, in order: a known-good family, then the largest parameter count
    that fits the GPU budget, then the plainest tag (fewest suffixes).
    """
    if not available:
        return None

    # Roughly: a Q4-quantised model needs ~0.6 GB per billion parameters, and we
    # leave room for the KV cache. 4 GB of VRAM therefore tops out near 6B.
    ceiling = max(3.0, vram_gb * 1.6)

    def score(name: str) -> tuple:
        lowered = name.lower()
        family = next(
            (len(_MODEL_PREFERENCE) - i for i, t in enumerate(_MODEL_PREFERENCE) if t in lowered),
            0,
        )
        size = _param_billions(name)
        fits = size <= ceiling
        # Larger is better while it fits; once over the ceiling, smaller is better.
        size_rank = size if fits else -size
        plainness = -name.count("-")
        return (family, fits, size_rank, plainness, -len(name))

    return max(available, key=score)
