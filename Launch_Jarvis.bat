@echo off
REM Fallback launcher. Prefers Jarvis.exe; falls back to Python source.
REM Everything is relative to this file, so the folder can live anywhere.
setlocal
cd /d "%~dp0"
set "JARVIS_HOME=%~dp0data"
set "JARVIS_LLAMA_SERVER=%~dp0ml\runtime\llama-server.exe"

if not exist "%~dp0ml\runtime\llama-server.exe" goto :nruntime
if not exist "%~dp0ml\models" goto :nmodels

if exist "%~dp0Jarvis.exe" (
    "%~dp0Jarvis.exe" %*
    goto :end
)

where python >nul 2>nul
if errorlevel 1 goto :nopython
python "%~dp0run_jarvis.py" %*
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
goto :end

:nopython
echo Jarvis.exe is missing and Python is not installed.
echo Restore Jarvis.exe from your backup, or install Python 3.12+.
pause

:end
endlocal
