@echo off
setlocal EnableExtensions
chcp 65001 >nul
title AI 平台 Demo - Windows 网页版
rem 双击启动：引导器会在缺少 Python / Node.js 时自动下载，随后安装依赖并启动网页。
rem Token 优先级：.env 的 COMPS_GUI_TOKEN > 自动生成并写回 .env。
cd /d "%~dp0"

set "PYTHONUTF8=1"
if not defined COMPS_GUI_PORT set "COMPS_GUI_PORT=8765"

echo ============================================================
echo AI 平台 Demo - Windows 一键启动
echo 首次运行会自动下载缺失的运行环境，可能需要几分钟。
echo 请保持窗口打开；下载和使用说明见 README.md。
echo ============================================================
echo.

if not exist "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" goto no_powershell

"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap-windows.ps1"
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:no_powershell
echo [ERROR] 找不到 Windows PowerShell，无法自动准备运行环境。
set "EXIT_CODE=1"
goto finish

:finish
echo.
echo 服务已停止（退出码 %EXIT_CODE%）。
if not "%EXIT_CODE%"=="0" echo 启动失败，请查看上方错误信息；修复后重新双击本文件。
echo.
pause
exit /b %EXIT_CODE%
