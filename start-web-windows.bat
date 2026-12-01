@echo off
setlocal EnableExtensions
chcp 65001 >nul
title AI 平台 Demo - Windows 网页版
rem 双击启动：首次会自动创建 .venv、安装依赖、生成 .env，并检查服务器1 网关。
rem Token 优先级：.env 的 COMPS_GUI_TOKEN > 自动生成并写回 .env。
cd /d "%~dp0"

set "PYTHONUTF8=1"
if not defined COMPS_GUI_PORT set "COMPS_GUI_PORT=8765"

echo ============================================================
echo AI 平台 Demo - Windows 一键启动
echo 首次运行会安装依赖，可能需要几分钟，请保持窗口打开。
echo ============================================================
echo.

rem 已完成首次安装时，直接使用项目虚拟环境，不再依赖系统 Python。
if exist ".venv\Scripts\python.exe" goto run_venv

where py >nul 2>nul
if errorlevel 1 goto try_python
py -3 -c "import sys" >nul 2>nul
if errorlevel 1 goto try_python
goto run_py

:try_python
where python >nul 2>nul
if errorlevel 1 goto python_missing
python -c "import sys" >nul 2>nul
if errorlevel 1 goto python_missing
goto run_python

:run_venv
".venv\Scripts\python.exe" -m comps_agent.windows_launcher
goto finish

:run_py
py -3 -m comps_agent.windows_launcher
goto finish

:run_python
python -m comps_agent.windows_launcher
goto finish

:python_missing
echo.
echo [ERROR] 没有找到可用的 Python 3。
echo 请安装 Python 3.12：https://www.python.org/downloads/
echo 安装时务必勾选 "Add python.exe to PATH"，装完重新双击本文件。
echo.
pause
exit /b 1

:finish
set "EXIT_CODE=%ERRORLEVEL%"
echo.
echo 服务已停止（退出码 %EXIT_CODE%）。
if not "%EXIT_CODE%"=="0" echo 请查看上方错误信息；修复后重新双击本文件。
echo.
pause
exit /b %EXIT_CODE%
