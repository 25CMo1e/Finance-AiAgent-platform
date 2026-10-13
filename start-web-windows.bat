@echo off
chcp 65001 >nul
rem Double-click to share the agent on the office network (Windows version).
rem Token: --token > COMPS_GUI_TOKEN in .env > auto-generated (printed below).
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if not defined PY (
  echo.
  echo [ERROR] Python 3 not found. Install Python 3.9+ from https://www.python.org/downloads/
  echo         During install, tick "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)

if not defined COMPS_GUI_PORT set "COMPS_GUI_PORT=8765"

echo Starting the comps agent web console...
echo Keep this window open. Closing it (or sleeping the laptop) stops the service.
echo Share the "同事访问" link printed below with your colleagues on the same Wi-Fi.
echo.

%PY% gui.py --lan --port %COMPS_GUI_PORT%

echo.
echo Service stopped.
pause
