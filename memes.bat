@echo off
REM Copy the phone's memes folder to the PC and rename the copies by what's in them.
setlocal
cd /d "%~dp0"
title Memes renamer
if not exist ".venv\Scripts\python.exe" call "%~dp0setup.bat"
".venv\Scripts\python.exe" memes.py %*
echo.
pause
