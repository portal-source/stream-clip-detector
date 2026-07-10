@echo off
title Clipper Dashboard
cd /d "%~dp0"

rem Use the Python 3.14 install that has all the packages; fall back to PATH python.
set "PY=%LOCALAPPDATA%\Python\pythoncore-3.14-64\python.exe"
if not exist "%PY%" set "PY=python"

echo ============================================
echo   CLIPPER DASHBOARD
echo   Opening http://localhost:5174 in your browser.
echo   Close this window (or Ctrl+C) to stop.
echo ============================================
echo.
"%PY%" web_dashboard.py
echo.
echo === Dashboard stopped. Press any key to close. ===
pause >nul
