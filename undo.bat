@echo off
REM Undo a dedupe (puts duplicates back) or a rename (restores original names).
REM Usage: double-click (uses the default work folder) or drag a photo folder onto this file.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" call "%~dp0setup.bat"
if "%~1"=="" (
  ".venv\Scripts\python.exe" photodedupe.py undo
) else (
  ".venv\Scripts\python.exe" photodedupe.py undo "%~1"
)
echo.
pause
