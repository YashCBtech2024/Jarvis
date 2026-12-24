# Troubleshooting

Written for Windows; [LINUX.md](LINUX.md#when-something-does-not-work) has what is special on Linux.

| What you see | What to do |
|---|---|
| "Jarvis cannot start. This install is missing: …" | Choose **Yes** to open Setup, or start `JarvisSetup.exe` in the Jarvis folder, and install the required parts |
| Windows protected your PC | [Unknown publisher](INSTALLATION.md#windows-warns-about-an-unknown-publisher) |
| The virus scanner removes a file | One-file Python programs are sometimes mistaken for malware. Compare the SHA-256 with the release page before you allow it |
| Setup: "the connection failed" | It tries six times. Start it again later: it goes on where it stopped |
| Setup: "wrong checksum" | A proxy or virus scanner changed the file, or it was damaged on the way. Setup has deleted it; try another network |
| Setup: "… is in use" | Close Jarvis. If it still says so, end `llama-server.exe` in the Task Manager |
| Setup: "no NVIDIA card was found by the engine" | Update the NVIDIA driver. Jarvis works on the processor until then |
| Setup: "not enough disk space" | Free some, or choose fewer parts. Setup needs room for an archive and its content at the same time |
| "the engine stopped while loading the model" | Not enough memory is the usual reason: close other programs. Details are in `ml\setup-test.log`. **Check files** in Setup finds a damaged model |
| Answers are very slow | Without an NVIDIA card this is normal, above all for the first answer after a start (over 3 minutes on a laptop). Keep Jarvis open between questions. With a card: install the graphics acceleration and close games and other programs that use the card |
| Jarvis goes round in circles | A small model sometimes keeps trying variations of something simple. Press **Cancel** (Ctrl+C in the terminal) and ask again; the second try is usually fine |
| Out of video memory | Set `"num_ctx": 16384` in `data\settings.json`, or `"n_gpu_layers": 20` to keep part of the model in ordinary memory |
| No window appears | Read `data\logs\desktop-app.log`. The window needs Microsoft's WebView2 (part of Windows 11) or Microsoft Edge |
| The microphone button says it is not installed | Install *Voice input* with Setup |
| Jarvis cannot run my Python project | Jarvis uses the project's `.venv` or a Python installed on the computer. Install Python from python.org if there is none |
| Something behaved oddly after an update | Click **Check files** in Setup |

Start from a clean state without losing anything: close Jarvis, rename `data` to `data-old`, start again.

When you report a problem, say what you did, what happened, your Windows version and graphics card, and attach the last lines of `data\logs\desktop-app.log`. Look through them first: they can contain
names of your files.
