@echo off
title Clipper Bot
cd /d "%~dp0"

rem Use the Python 3.14 install that has all the packages; fall back to PATH python.
set "PY=%LOCALAPPDATA%\Python\pythoncore-3.14-64\python.exe"
if not exist "%PY%" set "PY=python"

echo ============================================
echo   CLIPPER BOT - watching and clipping
echo   Close this window (or Ctrl+C) to stop.
echo ============================================
echo.
"%PY%" watchlist_daemon.py
echo.
echo === Bot stopped. Press any key to close. ===
pause >nul
