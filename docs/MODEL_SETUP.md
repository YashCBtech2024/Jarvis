# Models

Setup installs the models. This page is for doing it by hand, or for using another model.

| Model | Place | Size | SHA-256 | Licence |
|---|---|---|---|---|
| Qwen3.5-4B, 4-bit (Q4_K_M) | `ml\models\qwen3.5-4b-instruct-q4_k_m.gguf` | 2,648,593,216 | `a9d0a3e1d8c91732a3812becd31f8d4a8ff57414903f226306069f0437e2ac50` | Apache-2.0 |
| its vision projector | `ml\models\mmproj-Qwen3.5-4B-BF16.gguf` | 675,569,120 | `aebc8a348f0be53d0eb7efc28fd2a42aa224c800a6c83fc9d42d5b96c7fa47c0` | Apache-2.0 |
| Whisper base | `ml\voice\models\ggml-base-q5_1.bin` | 59,707,625 | `422f1ae452ade6f30a004d7e5c6a43195e4433bc370bf23fac9cc591f01a8898` | MIT |
| Whisper small | `ml\voice\models\ggml-small-q5_1.bin` | 190,085,487 | `ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb` | MIT |
| Silero voice detection | `ml\voice\models\ggml-silero-v6.2.0.bin` | 885,098 | `2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987` | MIT |
| DreamShaper 8 | `ml\imagegen\models\DreamShaper_8_pruned.safetensors` | 2,132,625,894 | `879db523c30d3b9017143d56705015e15a2cb5628762c11d086fed9538abd7fd` | CreativeML OpenRAIL-M |

Every address Setup uses is in [`installer/components.json`](../installer/components.json).

## The language model in two parts

GitHub limits one release file to 2 GB, so the model is attached in two parts. Setup joins them. By hand, in the folder with both parts:

```powershell
cmd /c copy /b qwen3.5-4b-instruct-q4_k_m.gguf.part1+qwen3.5-4b-instruct-q4_k_m.gguf.part2 qwen3.5-4b-instruct-q4_k_m.gguf
```

Compare the checksum with the table (`Get-FileHash`), then move the file to `ml\models`.

It was converted with llama.cpp from the original weights by Alibaba Cloud ([Qwen/Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B)): format and precision were changed, nothing was trained.
Public conversions of the same model exist, but this exact file is the one Jarvis was tested with.

## Another model

Any GGUF chat model that llama.cpp build b13171 runs can be used: put it into `ml\models` and choose it with `/model` in the terminal or in the desktop settings. Jarvis was tested only with the model above.
Models that call tools badly will work badly, and one larger than the video memory runs slowly. A vision projector is used only with the model it belongs to, matched by name.
