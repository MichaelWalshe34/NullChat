@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set PYTHON=".venv\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" goto build
py -3.12 -c "import sys" >nul 2>&1
if errorlevel 1 goto fallback
set "PYTHON=py -3.12"
goto build

:fallback
python -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))" >nul 2>&1
if errorlevel 1 (
    echo Python 3.12 is required to build NullChat.
    exit /b 1
)
set "PYTHON=python"

:build
%PYTHON% -m PyInstaller --clean --noconfirm build.spec
if errorlevel 1 exit /b 1
if not exist "dist\NullChat.exe" exit /b 1
for %%I in ("dist\NullChat.exe") do echo Built "%%~fI" [%%~zI bytes]
