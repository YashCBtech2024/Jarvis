"""Local image generation: stable-diffusion.cpp's `sd-server`, run by Jarvis.

The same shape as the llama.cpp provider, for the same reasons: a native
runtime and weights that ship in the folder, started on demand as a child
process on 127.0.0.1, no Python ML stack, no daemon, no account, no network
after the files are downloaded.

Measured on the target machine (RTX 3050 Laptop 4 GB, 24 GB RAM, i5-12450H)
with DreamShaper 8 (an SD 1.5 fine-tune, 2.1 GB), 512x512, 25 steps:

  - alone on the GPU: 9.7 s including the model load, 3.7 steps/s, peak
    2.2 GB VRAM, 1.1 GB RAM;
  - with the coding model (qwen3.5-4b, 3.4 GB VRAM) loaded: 10.9 s. The
    driver moves the idle coding model's memory out of VRAM while the image
    is made, and it comes back at full speed (35.5 tokens/s before and after).

So nothing is unloaded to make an image. The weights are read into RAM once
when the server starts (`--eager-load`, `--offload-to-cpu`: they live in RAM
and move to VRAM only while computing), the server stays up while images are
being made, and it exits after `image_idle_unload_s` idle seconds, which
releases its RAM for everything else.
"""

from __future__ import annotations

import atexit
import base64
import ctypes
import os
import random
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

from ..install import SETUP, install_root
from ..winjob import tie

INSTALL_ROOT = install_root()
IMAGEGEN_DIR = INSTALL_ROOT / "ml" / "imagegen"
SERVER_EXE = "sd-server.exe" if os.name == "nt" else "sd-server"
MODEL_SUFFIXES = (".safetensors", ".gguf", ".ckpt")
STARTUP_TIMEOUT = 180

#: Default settings for SD 1.5-family checkpoints such as DreamShaper 8.
DEFAULT_NEGATIVE = ("lowres, blurry, jpeg artifacts, watermark, signature, deformed, "
                    "disfigured, bad anatomy, extra limbs, cropped, worst quality")


class ImageGenError(Exception):
    """Image generation is unavailable or failed; the message says why."""


class ImageGenCancelled(ImageGenError):
    pass


def find_runtime() -> Path | None:
    env = os.environ.get("JARVIS_SD_SERVER")
    for c in (Path(env) if env else None, IMAGEGEN_DIR / "runtime" / SERVER_EXE):
        if c and c.is_file():
            return c
    return None


def find_models() -> list[Path]:
    folder = Path(os.environ.get("JARVIS_IMAGE_MODELS") or IMAGEGEN_DIR / "models")
    if not folder.is_dir():
        return []
    found = [p for p in folder.iterdir() if p.suffix.lower() in MODEL_SUFFIXES and p.is_file()]
    return sorted(found, key=lambda p: p.name.lower())


def pick_model(name: str | None = None) -> Path | None:
    models = find_models()
    if name:
        for m in models:
            if m.name.lower() == name.lower() or m.stem.lower() == name.lower():
                return m
        return None
    # DreamShaper (a tuned SD 1.5) gives clearly better pictures than the base
    # model at the same cost, so prefer it when both are present.
    for m in models:
        if "dreamshaper" in m.name.lower():
            return m
    return models[0] if models else None


def status() -> dict[str, Any]:
    """What is installed, without starting anything."""
    runtime = find_runtime()
    models = find_models()
    ok = bool(runtime and models)
    if not runtime:
        why = (f"the image runtime is missing ({IMAGEGEN_DIR / 'runtime' / SERVER_EXE}); "
               f"run {SETUP} and choose Image generation")
    elif not models:
        why = f"no image model in {IMAGEGEN_DIR / 'models'}; run {SETUP} and choose Image generation"
    else:
        why = ""
    return {"available": ok, "reason": why, "runtime": str(runtime or ""),
            "models": [m.name for m in models]}


# -- memory measurement --------------------------------------------------------

class _PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


def process_ram_mib(pid: int) -> int | None:
    """Working set of a process in MiB (Windows), or None."""
    if os.name != "nt":
        return None
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000 | 0x0010, False, pid)
        if not h:
            return None
        try:
            c = _PMC()
            c.cb = ctypes.sizeof(c)
            if not ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(c), c.cb):
                return None
            return int(c.WorkingSetSize / 2**20)
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return None


def gpu_used_mib() -> int | None:
    """Total VRAM in use on the first GPU, from nvidia-smi, or None."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0).stdout
        return int(out.strip().splitlines()[0])
    except Exception:
        return None


class _Sampler:
    """Peak RAM of the server and peak total VRAM while a job runs."""

    def __init__(self, pid: int, every: float = 1.0):
        self.pid, self.every = pid, every
        self.ram_peak = 0
        self.vram_peak = 0
        self.vram_before = gpu_used_mib()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="imagegen-sampler")

    def _run(self):
        while not self._stop.is_set():
            r = process_ram_mib(self.pid)
            g = gpu_used_mib()
            if r:
                self.ram_peak = max(self.ram_peak, r)
            if g is not None:
                self.vram_peak = max(self.vram_peak, g)
            self._stop.wait(self.every)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=3)
        return False


# -- the server ----------------------------------------------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class GenRequest:
    prompt: str
    negative_prompt: str = DEFAULT_NEGATIVE
    width: int = 512
    height: int = 512
    steps: int = 25
    cfg_scale: float = 7.0
    seed: int = -1
    sampler: str = "dpm++2m"
    scheduler: str = "karras"
    #: img2img: the picture to start from, and how much of it to repaint (0-1).
    init_image: bytes | None = None
    strength: float = 0.6
    #: With an init image and no explicit size, keep the input's size.
    size_from_input: bool = False


@dataclass
class GenResult:
    png: bytes
    seed: int
    width: int
    height: int
    model: str
    generate_s: float            # sd-server's own start->completed time
    total_s: float               # including queueing, start-up and download of the result
    startup_s: float = 0.0       # 0 when the server was already running
    ram_peak_mib: int = 0        # the image server process
    vram_peak_mib: int = 0       # whole GPU, all processes
    vram_before_mib: int | None = None
    stages: dict[str, float] = field(default_factory=dict)


ProgressFn = Callable[[str, float | None], None]


class ImageServer:
    def __init__(self, model: Path, *, offload_to_cpu: bool = True,
                 idle_unload_s: float = 600, work_dir: Path | None = None,
                 log_path: Path | None = None):
        runtime = find_runtime()
        if runtime is None:
            raise ImageGenError(status()["reason"])
        if not Path(model).is_file():
            raise ImageGenError(f"image model not found: {model}")
        self.runtime = runtime
        self.model = Path(model)
        self.offload_to_cpu = offload_to_cpu
        self.idle_unload_s = idle_unload_s
        self.work_dir = Path(work_dir or IMAGEGEN_DIR / "work")
        self.log_path = Path(log_path or IMAGEGEN_DIR / "server.log")
        self.port = 0
        self.process: subprocess.Popen | None = None
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._http = requests.Session()
        self._http.trust_env = False      # loopback only; never through a proxy

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def running(self) -> bool:
        return bool(self.process and self.process.poll() is None)

    def start(self) -> float:
        """Start the server and wait until it answers. Returns seconds spent (0 if running)."""
        with self._lock:
            if self.running():
                return 0.0
            t0 = time.perf_counter()
            self.port = _free_port()
            self.work_dir.mkdir(parents=True, exist_ok=True)
            cmd = [str(self.runtime), "--listen-ip", "127.0.0.1", "--listen-port", str(self.port),
                   "-m", str(self.model), "--output-dir", str(self.work_dir / "output"),
                   "--dgl-dir", str(self.work_dir / "dgl"), "--no-media-view",
                   "--max-pending-jobs", "4", "--eager-load",
                   "--attn-type", "off,diffusion=flash", "--vae-tiling"]
            if self.offload_to_cpu:
                cmd.append("--offload-to-cpu")
            env = dict(os.environ)
            # The CUDA runtime DLLs ship once, with llama.cpp; share them.
            dll_dirs = [str(self.runtime.parent), str(INSTALL_ROOT / "ml" / "runtime")]
            env["PATH"] = os.pathsep.join(dll_dirs + [env.get("PATH", "")])
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                if self.log_path.exists() and self.log_path.stat().st_size > 5 * 1024 * 1024:
                    self.log_path.replace(self.log_path.with_suffix(".old.log"))  # keep one old log
                log = open(self.log_path, "ab")
            except OSError:
                log = subprocess.DEVNULL
            creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self.process = subprocess.Popen(cmd, cwd=str(self.work_dir), env=env, stdout=log,
                                            stderr=subprocess.STDOUT, creationflags=creation, start_new_session=os.name != "nt")
            tie(self.process)
            atexit.register(self.stop)
            deadline = time.time() + STARTUP_TIMEOUT
            while time.time() < deadline:
                if self.process.poll() is not None:
                    code = self.process.returncode
                    self.process = None
                    raise ImageGenError(
                        f"the image server exited while starting (code {code}); see {self.log_path}")
                try:
                    r = self._http.get(f"{self.base}/sdcpp/v1/capabilities", timeout=2)
                    if r.status_code == 200:
                        return time.perf_counter() - t0
                except requests.RequestException:
                    pass
                time.sleep(0.3)
            self.stop()
            raise ImageGenError(f"the image server did not start within {STARTUP_TIMEOUT}s")

    def stop(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            proc, self.process = self.process, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _arm_idle_timer(self) -> None:
        if self._timer:
            self._timer.cancel()
        if self.idle_unload_s and self.idle_unload_s > 0:
            self._timer = threading.Timer(self.idle_unload_s, self.stop)
            self._timer.daemon = True
            self._timer.start()

    def generate(self, req: GenRequest, *, progress: ProgressFn | None = None,
                 cancelled: Callable[[], bool] | None = None) -> GenResult:
        t0 = time.perf_counter()
        with self._lock:
            if self._timer:
                self._timer.cancel()
            if progress:
                progress("starting the image model" if not self.running() else "queued", None)
            startup = self.start()
            if req.seed is None or int(req.seed) < 0:
                # Chosen here so the seed can be reported and reused.
                req.seed = random.randint(0, 2**31 - 1)
            body = {
                "prompt": req.prompt, "negative_prompt": req.negative_prompt,
                "width": int(req.width), "height": int(req.height), "seed": int(req.seed),
                "batch_count": 1, "embed_image_metadata": True, "output_format": "png",
                "sample_params": {"sample_method": req.sampler, "scheduler": req.scheduler,
                                  "sample_steps": int(req.steps),
                                  "guidance": {"txt_cfg": float(req.cfg_scale)}},
            }
            if req.init_image:
                body["init_image"] = base64.b64encode(req.init_image).decode("ascii")
                body["strength"] = max(0.05, min(1.0, float(req.strength)))
                if req.size_from_input:
                    body.pop("width")
                    body.pop("height")
            r = self._http.post(f"{self.base}/sdcpp/v1/img_gen", json=body, timeout=30)
            if r.status_code != 202:
                raise ImageGenError(f"the image server refused the request ({r.status_code}): {r.text[:300]}")
            job_id = r.json()["id"]
            stages: dict[str, float] = {}
            last_stage, stage_t = None, time.perf_counter()
            job: dict[str, Any] = {}
            try:
                with _Sampler(self.process.pid) as sampler:
                    while True:
                        if cancelled and cancelled():
                            raise KeyboardInterrupt
                        job = self._http.get(f"{self.base}/sdcpp/v1/jobs/{job_id}", timeout=30).json()
                        st = job.get("status")
                        prog = job.get("progress") or {}
                        stage = prog.get("stage") or st
                        if stage != last_stage:
                            now = time.perf_counter()
                            if last_stage:
                                stages[last_stage] = stages.get(last_stage, 0) + now - stage_t
                            last_stage, stage_t = stage, now
                        if progress and st in ("queued", "generating"):
                            done, total = prog.get("completed"), prog.get("total")
                            frac = (done / total) if (done is not None and total) else None
                            label = {"sampling": f"sampling step {done}/{total}" if total else "sampling",
                                     "vae_decode": "decoding the image", "tiling": "decoding the image",
                                     "conditioning": "reading the prompt", "loading": "loading the model",
                                     "preparing": "preparing", "executing": "starting",
                                     "queued": "waiting in the queue", "encoding": "saving"
                                     }.get(stage, stage or st)
                            progress(label, frac)
                        if st in ("completed", "failed", "cancelled"):
                            break
                        time.sleep(0.25)
            except KeyboardInterrupt:
                try:
                    self._http.post(f"{self.base}/sdcpp/v1/jobs/{job_id}/cancel", timeout=10)
                except requests.RequestException:
                    pass
                self._arm_idle_timer()
                raise ImageGenCancelled("image generation was cancelled") from None
            if last_stage:
                stages[last_stage] = stages.get(last_stage, 0) + time.perf_counter() - stage_t
            self._arm_idle_timer()
            if job.get("status") != "completed":
                err = job.get("error") or {}
                raise ImageGenError(f"image generation {job.get('status')}: "
                                    f"{err.get('message') or err or 'no detail'}")
            images = (job.get("result") or {}).get("images") or []
            if not images:
                raise ImageGenError("the image server returned no image")
            png = base64.b64decode(images[0]["b64_json"])
            width, height = req.width, req.height
            if png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) >= 24:
                width = int.from_bytes(png[16:20], "big")
                height = int.from_bytes(png[20:24], "big")
            seed = req.seed
            gen_s = ((job.get("completed") or 0) - (job.get("started") or 0)) / 1000 if job.get("started") else 0
            return GenResult(
                png=png, seed=seed, width=width, height=height, model=self.model.name,
                generate_s=round(gen_s, 2), total_s=round(time.perf_counter() - t0, 2),
                startup_s=round(startup, 2), ram_peak_mib=sampler.ram_peak,
                vram_peak_mib=sampler.vram_peak, vram_before_mib=sampler.vram_before,
                stages={k: round(v, 2) for k, v in stages.items()})


# -- one server per Jarvis process ---------------------------------------------

_SERVER: ImageServer | None = None
_SERVER_LOCK = threading.Lock()


def get_server(config: Any = None) -> ImageServer:
    """The shared server for this process, created (not started) on first use."""
    global _SERVER
    get = (lambda k, d: config.get(k, d)) if config is not None else (lambda k, d: d)
    model = pick_model(get("image_model", "") or None)
    if model is None:
        wanted = get("image_model", "")
        raise ImageGenError(f"image model {wanted!r} not found in {IMAGEGEN_DIR / 'models'}"
                            if wanted else status()["reason"] or "no image model installed")
    with _SERVER_LOCK:
        if _SERVER is not None and _SERVER.model != model:
            _SERVER.stop()
            _SERVER = None
        if _SERVER is None:
            _SERVER = ImageServer(model, offload_to_cpu=bool(get("image_offload_to_cpu", True)),
                                  idle_unload_s=float(get("image_idle_unload_s", 600) or 0))
        return _SERVER


def shutdown() -> None:
    global _SERVER
    with _SERVER_LOCK:
        if _SERVER is not None:
            _SERVER.stop()
            _SERVER = None
