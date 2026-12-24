# Voice input

The microphone in the message box turns speech into text on this computer. The words land in the box, where you can
change them before you send anything. Nothing is sent to a cloud service. No recording is kept: while it becomes text it
is in a temporary file of your Windows user, which is deleted as soon as the text is there. (If a folder name has letters outside a-z, such as é, the file is in `ml\voice` instead, because the
speech program cannot open such names.)

## Using it

- Click the microphone, speak, then click **Stop** (or press Enter). The text appears where the cursor was.
- **Cancel** (or Esc) throws the recording away. It also stops a recognition that is still running.
- Right-click the microphone, or open Settings, for the language, the microphone and the speech model. The default is
  the fast model (base); "High accuracy" (small) is there when the fast one mishears you. Choosing the language is
  quicker and safer than detecting it, above all for short sentences.
- One recording lasts at most five minutes (`voice_max_seconds`). At the limit it stops and becomes text.

The same microphone is in the message boxes of the Agents screen.

## Installing the speech files

(On Linux recording goes through `parec` or `arecord`; the rest of this page is the same. See [LINUX.md](../LINUX.md).)

Jarvis does not contain them. Start `JarvisSetup.exe` in the Jarvis folder (from source: `python -m installer`) and choose **Voice input**, and the more
accurate model if you want it. Setup puts them into `ml\voice` and checks each against a fixed SHA-256.

| File | Size | From |
|---|---|---|
| whisper.cpp 1.9.6 for Windows (build b5907, processor only) | 9 MB | github.com/ggml-org/whisper.cpp |
| `ggml-base-q5_1.bin`, the default: fast | 60 MB | huggingface.co/ggerganov/whisper.cpp |
| `ggml-small-q5_1.bin`, "High accuracy": better with accents and other languages, about three times slower | 190 MB | huggingface.co/ggerganov/whisper.cpp |
| `ggml-silero-v6.2.0.bin`, finds the parts with speech | 1 MB | huggingface.co/ggml-org/whisper-vad |

After that no internet is needed. To remove voice input, delete `ml\voice`.

## How it works

| Part | File |
|---|---|
| Recording: Windows' own wave functions, 16 kHz, in memory until it is turned into text | `jarvis/voice/recorder.py` |
| Recognition: one whisper.cpp process per recording, then it ends. The sound reaches it as a temporary file, because version 1.9.6 writes no text for sound it reads from its input | `jarvis/voice/engine.py` |
| The flow: idle, recording, transcribing, and every way it can go wrong | `jarvis/voice/service.py` |
| Button and recording strip, for any message box | `jarvis/desktop/web/voice.js` |

- **Separate from the language model.** Recognition runs on the processor (`-ng`), at lower priority, with at most four
  threads. It needs no graphics memory and does not touch the model server. Between recordings nothing stays loaded.
- **The backend records, not the page.** The window has a new address at every start, so a browser engine would ask for
  the microphone each time.
- **An abandoned recording ends by itself.** Without a sign from the window for 75 seconds, the microphone is closed and
  the sound is discarded.
- **Made to grow.** The service returns text and knows nothing of the agent. Text to speech, or a spoken conversation,
  can be added beside `Transcription` without changing this flow.

## When it does not work

| Message | Meaning |
|---|---|
| No microphone was found | None is connected or enabled in Windows sound settings |
| Windows does not allow desktop apps to use the microphone | Settings > Privacy & security > Microphone |
| The microphone is being used by another program | A program has taken it for itself alone |
| The microphone recorded only silence | It is muted, or another one is the right one; choose it in the voice settings |
| Speech recognition is not installed yet | Run the setup above |

## Measured (2026-12-22, this computer, processor only, four threads)

Twelve sentences read by two Windows voices, 152 words, 5.1 s of speech each on average:

| Model | Wrong words, language detected | Wrong words, English chosen | Time per sentence, detected / chosen | Memory |
|---|---|---|---|---|
| small | 0 | 0 | 12.5 s / 7.4 s | 490 MiB |
| base | 1 ("sum" heard as "some") | 1 | 3.6 s / 2.3 s | 222 MiB |

No network connection, no graphics memory, and three seconds of silence gave no text. Most of each time is loading the
model, which happens for every recording. Computer voices are clear; people speaking in a room, with accents, will see
more mistakes, which is where the small model is worth its time. These numbers do not measure accuracy on real speech.
Because of the time, base is the default; choosing the language makes either model quicker still.

With a real person and the real microphone (`python bench\voice_mic_check.py --read`, 3 sentences, 33 words, read
into a headset microphone, English chosen): base got 2 words wrong ("this server", "2 meters" for "two metres") in
2.3 s per sentence, small got 1 wrong (the same "2 meters") in 6.0 s. That is one speaker and three sentences, so it
shows that the whole path works and how long it takes, not how accurate either model is in general.

## Checking it

`python bench/voice_check.py` lets the voices of Windows read known sentences and reports the word error rate, time,
memory, graphics memory and network connections of each installed model. `tests/test_voice.py` covers the flow with a
stand-in microphone and engine.
