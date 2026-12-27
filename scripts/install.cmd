@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
cd /d "%~dp0.."
echo [Chirp] Checking Python environment...
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.10+ not found in PATH. Please install Python first.
    pause
    exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
    echo [Chirp] Creating virtual environment (.venv)...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        pause
        exit /b 1
    )
)
echo [Chirp] Installing dependencies...
".venv\Scripts\python.exe" -m pip install -e .
if errorlevel 1 (
    echo [ERROR] Dependency installation failed.
    pause
    exit /b 1
)
if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [Chirp] Created .env from .env.example. Please fill in your GEMINI_API_KEY and Feishu credentials.
)
echo.
echo [OK] 小鸡 · CHIRP is ready!
echo   - Silent Tray Mode : double-click scripts\start_tray.vbs
echo   - Console Mode     : double-click scripts\start.cmd
pause
endlocal
