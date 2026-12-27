@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
cd /d "%~dp0.."
if not exist ".venv\Scripts\pyinstaller.exe" (
    ".venv\Scripts\python.exe" -m pip install pyinstaller
)
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean Chirp.spec
if errorlevel 1 (
    echo [ERROR] PyInstaller build failed.
    pause
    exit /b 1
)
copy /Y ".env.example" "dist\Chirp\.env.example" >nul
copy /Y "README.md" "dist\Chirp\README.md" >nul
if exist "skills" (
    xcopy /E /I /Y "skills" "dist\Chirp\skills" >nul
)
echo [OK] Build finished: dist\Chirp\Chirp.exe
endlocal
