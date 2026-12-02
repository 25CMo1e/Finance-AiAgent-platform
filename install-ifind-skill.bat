@echo off
setlocal EnableExtensions
chcp 65001 >nul
title 安装 iFinD Finance Data Skill
cd /d "%~dp0"
set "PYTHONUTF8=1"

echo ============================================================
echo 安装项目内置的 iFinD Finance Data Skill
echo 安装位置：%USERPROFILE%\.codex\skills\ifind-finance-data
echo 已有的 API Key 不会被覆盖。
echo ============================================================
echo.

if exist ".venv\Scripts\python.exe" goto run_venv
where py >nul 2>nul
if not errorlevel 1 goto run_py
where python >nul 2>nul
if not errorlevel 1 goto run_python
echo [ERROR] 没有找到 Python 3。请先运行 start-web-windows.bat 完成首次安装。
goto finish

:run_venv
".venv\Scripts\python.exe" -m comps_agent.ifind_installer
goto finish

:run_py
py -3 -m comps_agent.ifind_installer
goto finish

:run_python
python -m comps_agent.ifind_installer
goto finish

:finish
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if not "%EXIT_CODE%"=="0" echo 安装未完成，请查看上方错误信息。
pause
exit /b %EXIT_CODE%