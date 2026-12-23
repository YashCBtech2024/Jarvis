# Models in this folder

Jarvis Setup puts them here. They are the work of others, under their own licences.

| File | Model | Licence |
|---|---|---|
| `qwen3.5-4b-instruct-q4_k_m.gguf` | [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B), Copyright 2026 Alibaba Cloud | Apache-2.0 |
| `mmproj-Qwen3.5-4B-BF16.gguf` | its vision projector, converted by [ggml-org](https://huggingface.co/ggml-org/Qwen3.5-4B-GGUF) | Apache-2.0 |

**Changes:** `qwen3.5-4b-instruct-q4_k_m.gguf` was converted from the original weights to the GGUF format and quantised to 4 bits (Q4_K_M) with llama.cpp. For the release it is split into two
parts, which joined again give the same file. It was not trained further.

The licence text is in `licences/models/Qwen3.5-LICENSE.txt` of the package and attached to the release.
