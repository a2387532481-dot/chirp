@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (
    set "PY_BIN=.venv\Scripts\python.exe"
) else (
    set "PY_BIN=python"
)
"%PY_BIN%" -m chirp run
if errorlevel 1 (
    echo.
    pause
)
endlocal
