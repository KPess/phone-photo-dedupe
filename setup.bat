@echo off
REM One-time setup: creates a Python virtual environment in this folder and installs the libraries.
setlocal
cd /d "%~dp0"
set "PYEXE="
where py >nul 2>nul && (py -3.13 -c "import sys" >nul 2>nul && set "PYEXE=py -3.13")
if not defined PYEXE ( where py >nul 2>nul && (py -3 -c "import sys" >nul 2>nul && set "PYEXE=py -3") )
if not defined PYEXE ( python -c "import sys" >nul 2>nul && set "PYEXE=python" )
if not defined PYEXE (
  echo Python not found - installing Python 3.13 with winget...
  winget install -e --id Python.Python.3.13 --accept-package-agreements --accept-source-agreements || exit /b 1
  set "PYEXE=py -3.13"
)
echo Creating virtual environment with %PYEXE% ...
%PYEXE% -m venv .venv || exit /b 1
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt || exit /b 1
echo Setup complete.
exit /b 0
