"""Jarvis's own inference process. No Ollama, no daemon, no account.

Ollama is a wrapper around llama.cpp that happens to run as a background
service you install separately. This cuts out the middle: Jarvis starts
`llama-server.exe` itself, points it at a GGUF file it owns, and talks to it
over the loopback interface. When Jarvis exits, the server exits with it.

What that buys, concretely:

  - Nothing to install. The runtime and the weights both ship in the folder.
  - The weights are a file we own, not an entry in someone's model registry.
  - We choose the quantisation, the context length and how much of the model
    sits on the GPU, rather than accepting another tool's defaults.
  - It runs from a USB stick, which is the point of the portable build.

The wire protocol is OpenAI-compatible, so `OpenAICompatProvider` already
knows how to stream from it and how to parse tool calls. This class is
therefore mostly process lifecycle: find the binary, pick a free port, start
it, wait until it answers, and make sure it dies when we do.
"""

from __future__ import annotations

import atexit
import os
import socket
import subprocess
import time
from pathlib import Path

import requests

from ..install import SETUP, install_root
from ..winjob import tie
from .base import ProviderError, TextDelta, ToolCallRequest, TurnDone
from .openai_compat import OpenAICompatProvider
from .toolparse import looks_like_call, parse_tool_call

#: Where an install keeps its runtime and weights.
DEFAULT_RUNTIME = Path("ml/runtime")
DEFAULT_MODELS = Path("ml/models")

#: The Jarvis installation itself, derived from this file's location rather
#: than from the current directory. Jarvis is normally run from inside the
#: user's project, so the weights are almost never under cwd - looking there
#: first is how the runtime went missing the moment we left the repo.
#: Deriving it this way also survives the whole folder being copied to another
#: disk, which the portable build depends on.
INSTALL_ROOT = install_root()

SERVER_EXE = "llama-server.exe" if os.name == "nt" else "llama-server"

#: How long to wait for the server to load the weights and start answering.
#: Cold start from a spinning disk with a cold file cache is slow; 4 GB of
#: weights off a laptop SSD is usually 10-20 s.
STARTUP_TIMEOUT = 180


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_runtime(root: Path) -> Path | None:
    """Locate llama-server, preferring the copy that ships with this install."""
    env = os.environ.get("JARVIS_LLAMA_SERVER")
    candidates = [
        Path(env) if env else None,
        INSTALL_ROOT / DEFAULT_RUNTIME / SERVER_EXE,
        INSTALL_ROOT / "runtime" / SERVER_EXE,
        root / DEFAULT_RUNTIME / SERVER_EXE,
        root / "runtime" / SERVER_EXE,
    ]
    for c in candidates:
        if c and c.is_file():
            return c
    return None


def find_models(root: Path) -> list[Path]:
    """Every GGUF this install can see, largest first (usually the best one)."""
    seen: dict[str, Path] = {}
    folders = (INSTALL_ROOT / DEFAULT_MODELS, INSTALL_ROOT / "models",
               root / DEFAULT_MODELS, root / "models")
    for folder in folders:
        if folder.is_dir():
            for f in folder.glob("*.gguf"):
                if not is_projector(f):          # a vision projector is not a model
                    seen.setdefault(f.name, f)
    return sorted(seen.values(), key=lambda p: p.stat().st_size, reverse=True)


def is_projector(path: Path) -> bool:
    return path.name.lower().startswith("mmproj")


def _family(stem: str) -> str:
    """'qwen3.5-4b-instruct-q4_k_m' -> 'qwen3.5-4b': the part a projector names."""
    parts = stem.lower().replace("_", "-").split("-")
    return "-".join(parts[:2])


def find_projector(model_path: Path) -> Path | None:
    """The vision projector (mmproj) made for these weights, or None.

    A projector only works with the model it was trained with, so it is
    matched by family name ('mmproj-Qwen3.5-4B-BF16.gguf' for
    'qwen3.5-4b-instruct-q4_k_m.gguf'), never just picked because it exists.
    """
    family = _family(Path(model_path).stem)
    folders = [Path(model_path).parent]
    if (INSTALL_ROOT / DEFAULT_MODELS) not in folders:
        folders.append(INSTALL_ROOT / DEFAULT_MODELS)
    for folder in folders:          # the weights' own folder first
        if folder.is_dir():
            for f in sorted(folder.glob("*.gguf")):
                if is_projector(f) and family in f.stem.lower().replace("_", "-"):
                    return f
    return None


class LlamaCppProvider(OpenAICompatProvider):
    """Runs llama-server as a child process and speaks to it over HTTP."""

    #: llama-server's DRY sampler, which holds back long repeats; other servers may refuse the fields.
    dry_sampling = True

    def __init__(
        self,
        model_path: str | Path,
        *,
        server_path: str | Path | None = None,
        n_ctx: int = 16384,
        cache_type: str | None = None,
        n_gpu_layers: int = 99,
        project_root: Path | None = None,
        timeout: int = 600,
        log_path: Path | None = None,
        projector: str | Path | None = None,
        projector_on_gpu: bool = False,
        prompt_cache_mb: int | None = None,
    ):
        root = Path(project_root or Path.cwd())
        self.model_path = Path(model_path)
        if not self.model_path.is_file():
            raise ProviderError(
                f"No model weights at {self.model_path}.\n"
                f"Run {SETUP} in the Jarvis folder (from source: python -m installer)."
            )

        exe = Path(server_path) if server_path else find_runtime(root)
        if not exe or not exe.is_file():
            raise ProviderError(
                "The local inference runtime is missing.\n"
                f"Run {SETUP} in the Jarvis folder (from source: python -m installer)."
            )
        self.server_path = exe
        self.n_ctx = n_ctx
        self.cache_type = cache_type
        self.prompt_cache_mb = prompt_cache_mb
        self.n_gpu_layers = n_gpu_layers
        # Default the log into the install, not the user's project, and never
        # let an unwritable log stop the model from starting.
        self.log_path = Path(log_path) if log_path else INSTALL_ROOT / "ml" / "server.log"
        self.port = _free_port()
        self.process: subprocess.Popen | None = None
        # Vision. With the projector in RAM (the default) the coding model
        # keeps exactly the VRAM it had: measured on an RTX 3050 4 GB, 3,394
        # MiB with or without it, against +454 MiB on the GPU, for ~6 s more
        # per page and no change in text speed (36.5 tok/s either way).
        self.projector = Path(projector) if projector and Path(projector).is_file() else None
        self.projector_on_gpu = projector_on_gpu

        super().__init__(
            base_url=f"http://127.0.0.1:{self.port}/v1",
            default_model=self.model_path.stem,
            timeout=timeout,
        )

    # -- process lifecycle --------------------------------------------------

    def command(self) -> list[str]:
        """The llama-server command line for this configuration."""
        cmd = [
            str(self.server_path),
            "--model", str(self.model_path),
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "--ctx-size", str(self.n_ctx),
            "--n-gpu-layers", str(self.n_gpu_layers),
            # Without --jinja the server ignores the model's chat template and
            # tool calling silently stops working. Jarvis is 27 tools deep, so
            # this flag is not optional for us.
            "--jinja",
        ]
        if self.projector is not None:
            cmd += ["--mmproj", str(self.projector)]
            if not self.projector_on_gpu:
                cmd.append("--no-mmproj-offload")
        if self.cache_type:
            # Quantising the KV cache is the only route to a larger window on
            # a 4 GB card. For this model the cache costs 128 KB per token at
            # f16, so 16k tokens is 2 GB on top of 2.5 GB of weights; q8_0
            # halves that for a small loss of fidelity.
            cmd += ["--cache-type-k", self.cache_type,
                    "--cache-type-v", self.cache_type]
        return cmd

    def start(self) -> None:
        """Launch the server and block until it answers, or raise."""
        if self.process and self.process.poll() is None:
            return

        cmd = self.command()
        log = subprocess.DEVNULL
        if self.log_path:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                log = open(self.log_path, "ab")
            except OSError:
                log = subprocess.DEVNULL
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        env = dict(os.environ)
        if self.prompt_cache_mb is not None:
            # llama-server keeps earlier prompts in RAM, up to 8 GB: 8.6 GB were in use after a few tasks on a 24 GB machine.
            # As a variable, because an older runtime would refuse to start with an option it does not know.
            env.setdefault("LLAMA_ARG_CACHE_RAM", str(max(0, int(self.prompt_cache_mb))))
        self.process = subprocess.Popen(
            cmd, stdout=log, stderr=subprocess.STDOUT, creationflags=creation, env=env,
            start_new_session=os.name != "nt",      # else Ctrl+C in the terminal ends the model, too
        )
        tie(self.process)            # a crash of Jarvis must not leave 5 GB of model running
        atexit.register(self.stop)

        deadline = time.time() + STARTUP_TIMEOUT
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise ProviderError(
                    f"The inference server exited immediately (code "
                    f"{self.process.returncode}). "
                    + (f"See {self.log_path}." if self.log_path else "")
                )
            try:
                r = self._session.get(f"http://127.0.0.1:{self.port}/health", timeout=2)
                if r.status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.5)

        self.stop()
        raise ProviderError(
            f"The inference server did not become ready within {STARTUP_TIMEOUT}s."
        )

    def stop(self) -> None:
        proc, self.process = self.process, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    # -- the Provider interface --------------------------------------------

    def is_available(self) -> tuple[bool, str]:
        if not self.process or self.process.poll() is not None:
            try:
                self.start()
            except ProviderError as exc:
                return False, str(exc)
        size = self.model_path.stat().st_size / 2**30
        return True, (
            f"local inference: {self.model_path.name} ({size:.2f} GB), "
            f"{self.n_gpu_layers} layers offloaded, no Ollama"
            + (f"; vision: {self.projector.name}" if self.projector else "")
        )

    include_usage = True        # llama-server reports usage and its own timings
    template_thinking_switch = True

    @property
    def supports_vision(self) -> bool:
        return self.projector is not None

    def vision_status(self) -> str:
        if self.projector is None:
            return (f"no vision projector for {self.model_path.name} in ml/models "
                    "(see PDF.md); this model can read text only")
        where = "GPU" if self.projector_on_gpu else "system RAM"
        return f"{self.model_path.name} + {self.projector.name} ({where})"

    def look(self, images, prompt, **kwargs):
        if not self.process or self.process.poll() is not None:
            self.start()
        return super().look(images, prompt, **kwargs)

    def list_models(self) -> list[str]:
        return [p.stem for p in find_models(INSTALL_ROOT)] or [self.model_path.stem]

    def stream(self, messages, tools=None, **kwargs):
        """Stream, recovering tool calls that the model wrote as plain text.

        Small models frequently print a JSON tool call instead of emitting
        one. We hold back text that might turn out to be such a call, and at
        the end either convert it or release it unchanged, so a model that
        writes prose still streams normally.
        """
        if not self.process or self.process.poll() is not None:
            self.start()

        known = {
            t.get("function", {}).get("name")
            for t in (tools or [])
            if t.get("function", {}).get("name")
        }
        held: list[str] = []
        withholding = False
        saw_real_call = False

        for event in super().stream(messages, tools=tools, **kwargs):
            if isinstance(event, ToolCallRequest):
                saw_real_call = True
                yield event
                continue

            if isinstance(event, TextDelta) and known and not saw_real_call:
                held.append(event.text)
                if not withholding:
                    joined = "".join(held)
                    if joined.strip() and looks_like_call(joined):
                        withholding = True          # might be a call; keep quiet
                    else:
                        held.clear()                # ordinary prose; let it flow
                        yield event
                continue

            if isinstance(event, TurnDone) and withholding:
                text = "".join(held)
                parsed = parse_tool_call(text, known)
                if parsed:
                    name, args = parsed
                    yield ToolCallRequest(id=f"text-{abs(hash(text)) % 10**8}",
                                          name=name, arguments=args)
                else:
                    yield TextDelta(text=text)      # not a call after all
                held.clear()
                withholding = False

            yield event
