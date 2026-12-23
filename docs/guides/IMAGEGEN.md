# Image generation

Jarvis makes real pictures with a local Stable Diffusion model. Everything runs
on this machine, offline, with no account, API key or cloud service. It is
exposed to the agent as one tool, `generate_image`, and in Jarvis Desktop the
picture appears in the conversation as an image, not as a path.

## Why it exists

Before this, "generate an image of Jarvis" had no tool behind it. Jarvis said
so honestly, offered options, and the option it then carried out was a Pillow
script that drew circles and text. That was a coding task standing in for an
image task, and it looked like one. Now:

| Request | What handles it |
|---|---|
| a picture, photo, logo, icon, illustration, artwork, concept art, poster | `generate_image` (this) |
| restyle or vary an existing picture | `generate_image` with `input_image` + `strength` |
| a diagram whose structure matters (flowchart, architecture, UML) | Mermaid / Graphviz source |
| a chart of data | plotting code (matplotlib etc.) |
| a 3D part, something printable | `make_3d_model` (CAD) |
| a script whose output happens to be graphics | code, as asked |

`jarvis/brain/visual.py` classifies each request and adds a short routing
note under the user's message, so a 4B model is told which of these it is.
A short reply such as "sure, go with the 2nd option" keeps the previous
request's kind. If a picture was asked for and the model writes a
Pillow/turtle/pygame drawing script anyway, the agent refuses that call and
tells it to use `generate_image`, or to ask the user. If image generation is not
installed or is turned off, the model is told to say so plainly and offer
alternatives. It is never told to quietly draw shapes.

## Architecture

```
agent ── generate_image (jarvis/tools/image_tools.py)
            │  prompt, size, steps, seed, path, optional input_image
            ▼
         jarvis/imagegen/backend.py   ImageServer: one sd-server.exe process
            │  HTTP on 127.0.0.1 (random port), async job API, progress polling
            ▼
         ml/imagegen/runtime/sd-server.exe   stable-diffusion.cpp, CUDA 12
         ml/imagegen/models/DreamShaper_8_pruned.safetensors
```

- **Runtime:** [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp),
  release `master-1254-25168e5`, the `win-cuda12-x64` build. It is a plain C++ executable,
  in the same spirit as the llama.cpp server Jarvis already uses for its language model.
  It needs no Python, PyTorch or diffusers. It uses the CUDA runtime DLLs that
  already ship in `ml/runtime/` for llama.cpp; the separate `cudart` download is
  not needed.
- **Model:** DreamShaper 8 (an SD 1.5 fine-tune, 2.13 GB). It was picked for
  better prompt following and picture quality than base SD 1.5 at the same
  cost on a 4 GB GPU. SDXL and FLUX were not installed: they need more VRAM
  than this RTX 3050 Laptop has, or long CPU offload.
- **Server lifecycle:** started on the first image request (about 0.5 s, plus about
  1 s to load the weights). It stays up between pictures, so later ones skip loading.
  It stops after `image_idle_unload_s` idle seconds (default 600), and when Jarvis exits.
  Only one generation runs at a time.
- **Memory:** with `image_offload_to_cpu` (default on), the weights stay in system
  RAM and move to VRAM only while computing. `--vae-tiling` and flash attention
  keep the peak low. The language model's llama-server keeps running. When both
  together exceed the 4 GB of VRAM, the Windows display driver (WDDM) pages the
  idle one's memory to system RAM. The language model was measured at full speed
  again straight afterwards, so neither has to be unloaded.
- **Cancel:** Ctrl-C in the terminal, or Cancel in the desktop, cancels the job on the
  server within about 3 s. The server stays up for the next picture, and nothing is written.
- **Files:** PNGs are saved inside the project, under `images/` by default, named
  after the prompt. An existing file is never overwritten (`logo.png` becomes
  `logo-2.png`). Generation needs the same approval as writing a file:
  it is allowed in `acceptEdits` and `yolo` modes and asked for in `default`.

## Measured on this machine

i5-12450H, 24 GB RAM, RTX 3050 Laptop 4 GB (driver 610.91), DreamShaper 8,
dpm++2m karras sampler, 25 steps, CFG 7.

| Case | Time | Peak VRAM (whole GPU) | Image server RAM |
|---|---|---|---|
| 512x512, server already up | 8.4 s | 1,985 MiB | about 2.4 GB |
| 768x512, first image (server start 0.5 s + load 1.0 s + sampling 10.3 s) | 15.2 s | 2,079 MiB | 2,754 MiB |
| 512x512 while the language model (qwen3.5-4b, 3,387 MiB) is loaded | 10.8 s | 3,535 MiB | about 2.4 GB |
| cancel mid-sampling | 3.1 s to stop | | |

Sampling runs at about 3.7 it/s at 512x512.

Through the real agent (qwen3.5-4b, CLI one-shot, a fresh process each time, so
the image server cold-starts every run), for the four test requests:

| Request | Whole task | Picture (incl. server start) | Image server RAM peak | GPU memory peak (whole card, LLM loaded) |
|---|---|---|---|---|
| a professional logo for an AI assistant called Jarvis | 30.0 s | 11.9 s | 1,236 MiB | 3,831 MiB |
| a futuristic sci-fi AI interface, saved as art/interface.png | 28.2 s | 11.7 s | 1,017 MiB | 3,831 MiB |
| a detailed mechanical engineering illustration of a gearbox | 28.2 s | 11.7 s | 1,007 MiB | 3,831 MiB |
| an image of Jarvis using Python | 27.3 s | 11.4 s | 791 MiB | 3,831 MiB |

Every one went to `generate_image`, including "using Python": no drawing
script was written. The rest of each task is the model (two calls, about 12 s).

In **Jarvis Desktop** (2026-12-17, isolated project and `JARVIS_HOME`, "Ask
permissions" mode, request: a glowing blue circular logo for Jarvis, saved in
`images/`): the picture appeared in the conversation as an image card with
Open / Show in folder / Show in explorer, a progress bar showed "loading the
model" and sampling, and "Show in explorer" opened it in the file tree and the
inspector preview.

| Measure | Value |
|---|---|
| whole turn | 37.5 s: model 9.7 s (2 calls), picture 11.8 s, checks 0.5 s, approval wait 15.4 s |
| GPU memory, whole card | 3,393 MiB before (LLM loaded) -> 3,831 MiB peak, of 4,096 |
| image server RAM (working set) | 1,136 MiB while loading, about 700 MiB while sampling, 789 MiB idle |
| llama-server RAM | 3,306 -> 4,844 MiB: Windows paged part of its idle VRAM out to make room |
| free system RAM | 6.7 GB before -> 4.5 GB lowest (other programs were using the rest of the 24 GB) |

Found during this run and fixed: the session title, asked for after the
answer, let the 4B model think for about 100 s, and the desktop stayed "busy"
for all of it. The title is now asked for with thinking off and 48 tokens
(0.7 s measured).

## What it is good at, and what it is not

The three test prompts from the audit, inspected by eye:

- *A futuristic sci-fi AI interface* gave a convincing holographic control room. Good.
- *A professional logo for an AI assistant called Jarvis* gave a clean glowing emblem.
  **The model cannot spell**: it writes "Ai"-like glyphs, not "Jarvis". For a logo
  with a name, generate the emblem and add the text in an editor, or with code.
- *A detailed mechanical engineering illustration of a gearbox* gave attractive
  mechanical artwork, **not a technically correct drawing**. Teeth counts, ratios
  and dimensions are invented. For an accurate part or assembly, use CAD
  (`make_3d_model`) or a diagram.

## Configuration

All keys are in `jarvis/config.py` and can go in any config layer.

| Key | Default | Meaning |
|---|---|---|
| `image_backend` | `"local"` | `"off"` disables the tool; the model is told it is unavailable |
| `image_model` | `""` | file name in `ml/imagegen/models`; empty picks DreamShaper if present, else the first model |
| `image_width`, `image_height` | `512` | default size; multiples of 64 from 256 to 1024 |
| `image_steps` | `25` | default sampling steps (4 to 60) |
| `image_output_dir` | `"images"` | default folder inside the project |
| `image_offload_to_cpu` | `true` | keep weights in RAM, move to VRAM only while computing |
| `image_idle_unload_s` | `600` | stop the image server after this many idle seconds; 0 keeps it up |
| `visual_routing` | `true` | add the request-type note (picture, diagram, chart, CAD, code) |

Related keys added in the same audit for task speed (also in `jarvis/config.py`):

| Key | Default | Meaning |
|---|---|---|
| `probe_tests_scope` | `"related"` | verification runs only the tests for the changed files; `"all"` runs the whole suite |
| `task_time_budget_s` | `900` | after this long, the model is asked once to finish what is started; nothing is stopped; 0 off |
| `max_thinking_chars` | `12000` | cut one reply's thinking after this many characters if it has not acted, and ask for the next step; 0 off |
| `block_repeated_calls` | `true` | refuse an identical call repeated with nothing changed; four refusals in a row end the turn |

Per-turn timings are appended to `JARVIS_HOME/timings.jsonl`.

Environment overrides: `JARVIS_SD_SERVER` (path to `sd-server.exe`) and
`JARVIS_IMAGE_MODELS` (a folder of `.safetensors`/`.gguf`/`.ckpt` models).

## Install, downloads and storage

Everything lives under `ml/imagegen/`, which is gitignored:

| Path | What | Size |
|---|---|---|
| `ml/imagegen/runtime/` | stable-diffusion.cpp `sd-master-25168e5-bin-win-cuda12-x64.zip`, extracted | 572 MB on disk |
| `ml/imagegen/models/DreamShaper_8_pruned.safetensors` | the model (`Lykon/DreamShaper` on Hugging Face) | 2.13 GB |
| `ml/imagegen/downloads/` | the original zip and checksum, kept for reinstalling offline | 423 MB |
| `ml/imagegen/server.log` | the image server's log | small |

Checksums (SHA-256), as verified when installed:

- `sd-master-25168e5-bin-win-cuda12-x64.zip`: `2f53ba4f0bcbc34a213120c80aa90c0e494ea999539c88304762860c7dbe4ed3`
- `DreamShaper_8_pruned.safetensors`: `879db523c30d3b9017143d56705015e15a2cb5628762c11d086fed9538abd7fd`

After these downloads, nothing reaches the network. The image server listens on
127.0.0.1 only, and Jarvis passes it a model file from disk.

The model's licence is CreativeML OpenRAIL-M style (see the model card). It
restricts harmful uses; check it before using pictures commercially.

To reinstall on another machine, extract the zip into `ml/imagegen/runtime/`
and copy the model into `ml/imagegen/models/`. To check it from Python:

```powershell
python -c "from jarvis import imagegen; print(imagegen.status())"
```

An optional comparison model, base SD 1.5 (`v1-5-pruned-emaonly.safetensors`,
3.97 GB), can be dropped into `ml/imagegen/models/` and selected with `image_model`.

## Tests

`tests/test_imagegen.py` covers:

- routing;
- the drawing-script refusal;
- the tool against a fake backend: saving, never overwriting, staying inside
  the project, unavailable, failure, a server that dies, cancel, img2img and
  permissions;
- the desktop image endpoint and events;
- one **real** 256x256 generation on the installed model, which is skipped
  when `ml/imagegen` is absent.

```powershell
python -m pytest -q tests\test_imagegen.py
```
