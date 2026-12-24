# Installation

This page is for Windows. For Linux, read [LINUX.md](LINUX.md).

You need Windows 11 (or 10, untested), 64-bit, and about 4 GB of free disk space for the required parts. No Python, Ollama or other tools.
[REQUIREMENTS.md](REQUIREMENTS.md) has the details.

## With the installer

1. Open the [latest release](https://github.com/YashCBtech2024/Jarvis/releases/latest) and download `JarvisSetup-3.0.0.exe`.
2. Start it. If Windows warns about an unknown publisher, read [below](#windows-warns-about-an-unknown-publisher).
3. Choose the folder. The default is `%LOCALAPPDATA%\Programs\Jarvis`, which needs no administrator rights.
4. Choose the parts. **Required** ones are ticked and stay so; without them Jarvis cannot start. Each optional part says what does not work without it.

   ![Jarvis Setup](images/setup.png)

5. Click **Install**. Setup shows the size of every download and asks once more before it begins.
6. Setup checks each file against its SHA-256, tests the engine and lets the model answer a question. It also makes a *Jarvis* shortcut on the desktop
   and in the Start menu.
7. Click **Start Jarvis**.

You can stop at any time. What has arrived is kept, and **Install** goes on from there, also after a restart.

If the Microsoft Visual C++ runtime is missing, Setup downloads it from Microsoft and Windows asks for administrator rights for that one step.

## With the ZIP

1. Download `Jarvis-3.0-Portable.zip`, right-click it, choose **Extract All**, and pick a folder you may write to (not `C:\Program Files`).
2. Start `JarvisSetup.exe` in that folder and continue with step 4 above.
3. From then on start `JarvisDesktop.exe`, or `Jarvis.exe` for the terminal.

The folder can be moved or copied to another computer. Your data is in `data\` inside it. After moving it, run **JarvisSetup.exe** once more to renew the shortcuts.

## The parts

| Part | Download | Needed for |
|---|---|---|
| Microsoft Visual C++ runtime (required) | about 25 MB, usually already there | starting the engine |
| Inference engine, llama.cpp (required) | 26 MB | running the model |
| Language model, Qwen3.5-4B (required) | 2.65 GB | everything |
| NVIDIA graphics acceleration | 769 MB | answers in seconds instead of minutes, with an NVIDIA card |
| Pictures and scanned pages | 676 MB | questions about pictures, scanned PDF pages |
| Voice input | 70 MB | the microphone button |
| Voice input, more accurate model | 190 MB | fewer mistakes, slower |
| Image generation | 2.58 GB | making pictures; needs an NVIDIA card and the acceleration above |

To add a part later, start `JarvisSetup.exe` in the Jarvis folder again. **Check files** there finds damaged files, and **Install** then gets those again.

## Without internet

On a computer with internet, download from the release page: `Jarvis-3.0-Portable.zip`, `Jarvis-3.0-Dependencies.zip` and both parts of the model. Then, on the other computer:

1. Extract the portable ZIP to the folder you want.
2. Extract `Jarvis-3.0-Dependencies.zip` **into the same folder**. It fills `ml\runtime` and `ml\voice\runtime`.
3. Make the folder `ml\downloads` in it and put both model parts there.
4. Start `JarvisSetup.exe` and click **Install**. It finds the parts, checks and joins them, and downloads nothing (the list still names their full size).

The Visual C++ runtime must be on that computer; if Setup lists it as missing, bring Microsoft's
[vc_redist.x64.exe](https://aka.ms/vs/17/release/vc_redist.x64.exe) along and run it.

## Without a window

```powershell
.\JarvisSetup.exe --list --log setup.txt
```

```powershell
.\JarvisSetup.exe --yes --install vision,voice --log setup.txt
```

`--yes` downloads the required parts and those you name. The names are in the first command's output: `gpu`, `vision`, `voice`, `voice-small`, `images`.

## Windows warns about an unknown publisher

The programs are not signed, because a certificate costs money. SmartScreen therefore says it does not know them. Compare the checksum with the one on the release page first:

```powershell
Get-FileHash .\JarvisSetup-3.0.0.exe -Algorithm SHA256
```

If it is the same, choose **More info**, then **Run anyway**. If it is not, delete the file.

## Updating and removing

**Update:** start the newer `JarvisSetup-….exe` and choose the same folder. Programs are replaced; your `data\`, settings and models stay.

**Remove:** close Jarvis and delete its folder and the two *Jarvis* shortcuts. That also deletes your conversations and memory in `data\`, so copy that folder first if you want to keep
them (`Backup_Jarvis.ps1` does it for you). Jarvis writes nothing else, except files you ask for and a `.jarvis` folder in projects you open.
