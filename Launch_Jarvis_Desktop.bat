@echo off
REM Opens Jarvis Desktop: the same local agent as Launch_Jarvis.bat, in a window.
REM Prefers Jarvis.exe (when it was built with the desktop files); falls back to
REM Python source. Everything is relative to this file.
REM Usage: Launch_Jarvis_Desktop.bat [project folder] [--no-model] [--no-window] [--port N]
setlocal
cd /d "%~dp0"
set "JARVIS_HOME=%~dp0data"
set "JARVIS_LLAMA_SERVER=%~dp0ml\runtime\llama-server.exe"

if not exist "%~dp0ml\runtime\llama-server.exe" goto :nruntime
if not exist "%~dp0ml\models" goto :nmodels

where python >nul 2>nul
if errorlevel 1 goto :exe
python "%~dp0run_jarvis.py" --desktop %*
goto :end

:exe
if exist "%~dp0Jarvis.exe" (
    "%~dp0Jarvis.exe" --desktop %*
    goto :end
)
echo Python is not installed and Jarvis.exe is missing.
pause
goto :end

:nruntime
echo The inference runtime is missing: ml\runtime\llama-server.exe
echo Start JarvisSetup.exe in this folder. It asks before it downloads anything.
pause
goto :end

:nmodels
echo The model weights are missing: ml\models\*.gguf
echo Start JarvisSetup.exe in this folder. It asks before it downloads anything.
pause

:end
endlocal
