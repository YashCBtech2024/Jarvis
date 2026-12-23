# Reading PDFs

Jarvis reads a PDF two ways at once, page by page:

- **Text path.** The selectable text comes straight from the file, in reading
  order, with page numbers, and with larger-font lines marked as headings. No
  model is involved and nothing is rendered.
- **Visual path.** The pages that have pictures, scans, handwriting, diagrams,
  charts, ruled tables or no text at all are rendered and read by a **local
  vision model**. The page's own text goes into that prompt, so a figure is
  described together with the paragraph that explains it.

The tool is `read_pdf`. `read_file` refuses PDFs and points to it, and a PDF
attached in Jarvis Desktop is handed to it.

## Why this exists

Before, a PDF was "[binary file]" to Jarvis. The model improvised a PyMuPDF
script. On a scanned or handwritten PDF that script printed nothing, and the
model then had nothing to go on. Text extraction alone cannot see a photo of
handwritten notes, a block diagram or a table drawn as lines, and zero
extracted text was easy to misread as "encrypted".

## The vision model

The coding model, **Qwen3.5-4B, is itself multimodal**: it only lacked its
vision projector. Jarvis now ships the projector next to the weights, so the
same model reads code and pictures:

| File | Size | Source |
|---|---|---|
| `ml/models/mmproj-Qwen3.5-4B-BF16.gguf` | 644 MiB | huggingface.co/ggml-org/Qwen3.5-4B-GGUF (the llama.cpp maintainers' conversion) |
| `ml/models/mmproj-Qwen3.5-4B-BF16.gguf.sha256` | | `aebc8a348f0be53d0eb7efc28fd2a42aa224c800a6c83fc9d42d5b96c7fa47c0`, matching Hugging Face |

Nothing else was downloaded: no second model, no OCR engine, no new runtime.
The bundled llama-server (build 13171) already has multimodal support.

A projector only works with the model it was trained with. It is matched to the
weights by name (`mmproj-Qwen3.5-4B-*` for `qwen3.5-4b-*`). The 1.5B coder has
none, so with it selected `read_pdf` says vision is unavailable instead of
pretending. A projector is never offered as a model.

### Memory on an RTX 3050 4 GB / 24 GB RAM

Measured with only Jarvis's server running (`--ctx-size 24576`, q8_0 KV cache):

| Setup | GPU memory, idle | One notebook page (708x1062) | Text generation |
|---|---|---|---|
| coding model, no projector | 3,394 MiB | - | 36.5 tok/s |
| projector on the GPU (`vision_on_gpu: true`) | 3,848 MiB (+454) | 19.1 s | 36.4 tok/s |
| **projector in system RAM (default)** | **3,394 MiB (+0)** | 25.3 s | 36.7 tok/s |

So the default leaves the coding model's VRAM and speed exactly as they were,
for about 6 s more per page. It costs about 650 MiB of system RAM. The
projector loads with the model, so nothing is swapped in or out between coding
and reading. With 454 MiB more on the GPU the 4 GB card is at 94 %, which is
why GPU placement is opt-in.

## How pages are chosen and read

A page goes to the vision model when it has any of these:

- no selectable text (under 25 characters) but a picture or drawing: a scan,
  photo or handwriting. It is **transcribed in full**.
- a picture covering 4 % or more of the page and at least 120 px each way: a
  photo, screenshot or figure. The visuals are **described**, and the page's
  text is given as context.
- 40 or more vector paths: a diagram, chart or ruled table. Also **described**.

A text-only page never reaches the vision model. `visual: "always"` or
`"never"` overrides the choice; `pages: "2-4"` reads part of a long PDF.

Rendering follows the content. A scanned page uses its own embedded photo at
its native resolution (upscaling adds no detail). Other pages render at about
1,600 px on the long side. A landscape page, such as a photographed two-page
notebook spread, is read as **left and right halves**, so each notebook page
reaches the model at full detail (about 790 image tokens each).

Answers are cached in `JARVIS_HOME/cache/pdf/`, keyed by the file's SHA-256,
page, half, prompt version, model and question. Asking again about the same
PDF costs nothing.

## Failures, said as they are

| Kind | How it is recognised | What Jarvis says |
|---|---|---|
| text | text on every page, no pictures | read normally |
| mixed | text plus pictures or drawings | text, plus what the pictures show |
| image-heavy | mostly pictures, little text | as mixed |
| scanned | no selectable text on any page, but pictures | transcribed by the vision model |
| password-protected | PDFium reports a password error | asks for `password`; a wrong one is reported as wrong |
| corrupted | PDFium cannot parse it | "damaged", with PDFium's error |
| not a PDF | no `%PDF` header | says so |

Zero text never means "encrypted". When no vision model is available, the
pages that only the vision model could read are listed as **not read**, and the
model is told not to guess them.

## Configuration

| Key | Default | Meaning |
|---|---|---|
| `vision_projector` | `""` | `""` finds the projector that matches the weights; `"off"` disables vision; or a path |
| `vision_on_gpu` | `false` | put the projector on the GPU: about 6 s faster per page, 454 MiB more VRAM |

PDF support needs the `pypdfium2` package (Apache-2.0/BSD; PDFium). It is
installed for the default `python` here. Elsewhere: `python -m pip install
pypdfium2`, also listed as the `pdf` extra in `pyproject.toml`.

## Desktop

A `read_pdf` result shows every page as a preview. Each preview is marked
"seen by the vision model", "text", or **NOT READ**. Clicking a page opens it
full size. "Page 3" or "p. 3" in Jarvis's answer becomes a link that opens
that page of the PDF it read. Previews come from `GET /api/pdf-page`, which only
serves PDFs inside the project or attached to the conversation.

## Measured results (2026-12-18, RTX 3050 4 GB, 24 GB RAM)

**The handwritten assignment** (3 PDF pages, each a 1,416x1,062 photo of a
two-page notebook spread; no selectable text):

| Measure | Value |
|---|---|
| classified as | scanned; every page flagged for vision |
| vision, per notebook page (half a PDF page) | 21.8-25.6 s, about 790 image tokens in, 500-700 tokens out |
| vision, whole PDF, cold | about 142 s (6 halves) |
| same PDF again, any question | 1.3 s (cache) |
| GPU memory | 3,387 MiB before, 3,393 MiB peak: unchanged |
| llama-server RAM | 3,714 -> 3,981 MiB peak |

What it read, checked against the pages:

- **All five questions** and their sub-parts (DC, induction and PMSM drives;
  fuel cell, supercapacitor and flywheel).
- **Both comparison tables**, cell for cell, including "10^3-10^4" and "50-60 %".
- **The equations**: N ∝ Va/Φ, Ns = 120f/P, N = Ns(1-s), E = ½Iω², and the
  fuel-cell half-reactions.
- **The block diagrams**, with their chains and branches.

Errors seen:

- On page 3, the battery + supercapacitor and battery + flywheel diagrams were
  written as two separate chains, but each pair shares one converter.
- The supercapacitor sketch on page 2 was not described.
- The fuel-cell sketch's "O2 out" was missed.

**Through the agent** (CLI, qwen3.5-4b, isolated home):

| Question | Answer | Time |
|---|---|---|
| list the five questions with pages; slowest response time and highest efficiency in the table; sources of the multi-source converter | all correct (fuel cell; supercapacitor > 95 %; fuel cell + battery + supercapacitor), pages 1, 1, 2, 2, 3 | 47 s with the cache. Cold: 862 s while two other llama-servers shared the GPU; vision alone 382 s there against 142 s on a free GPU |
| synchronous-speed formula and the DC drive diagram, with pages | correct, page 1 | 29 s (cache) |
| mixed.pdf: battery voltage and motor rating in Figure 1 (pixels only), speed at 75 % duty | 48 V, 1.5 kW, 1,140 rpm, pages 1 and 2 | 234 s (GPU shared) |
| text.pdf summary | correct, no vision used | 58 s |
| encrypted.pdf | "password-protected, I need the password" | 15 s |

In Jarvis Desktop the result showed the three page previews, marked as seen by
the vision model, and "Page 2" in the answer opened that page full size. In the
same run the 4B model described the page 1 component diagram when asked about
page 2's "energy storage system" diagram. The extraction of page 2 was right;
picking the wrong section was the model's mistake.

## Tests

`tests/test_pdf.py` covers:

- every kind of PDF, and that no text is not taken for a password;
- page selection, and text and figure kept together;
- scan transcription and caching;
- honest output without vision, and failure messages;
- landscape halves, projector pairing and its RAM/GPU flag;
- the desktop endpoint and the attachment hand-off;
- one test with the real vision model reading diagram labels that exist only
  as pixels.

The fixtures are built by `tests/fixtures/pdf/make_fixtures.py`.
