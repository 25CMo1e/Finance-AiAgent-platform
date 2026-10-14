@echo off
rem Double-click to start the OCR service (forwards to start-service.ps1).
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-service.ps1"
echo.
echo Service stopped. Press any key to close.
pause >nul
