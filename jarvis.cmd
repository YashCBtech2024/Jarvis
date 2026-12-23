@echo off
REM Jarvis launcher for Windows. Put this folder on your PATH, or copy this file
REM somewhere already on it and edit JARVIS_DIR below.
setlocal
set "JARVIS_DIR=%~dp0"
python "%JARVIS_DIR%run_jarvis.py" %*
endlocal
