@echo off
REM Phone Photo Dedupe - double-click to run. Dry run first; nothing changes until you confirm.
setlocal
cd /d "%~dp0"
title Phone Photo Dedupe
if not exist ".venv\Scripts\python.exe" (
  call "%~dp0setup.bat"
  if errorlevel 1 goto :fail
)
".venv\Scripts\python.exe" photodedupe.py %*
echo.
pause
exit /b 0
:fail
echo Setup failed - see messages above.
pause
exit /b 1
