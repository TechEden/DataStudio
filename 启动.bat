@echo off
chcp 65001 >nul
rem IT-328：强制 Python 用 utf-8 输出（避免中文/框线字符在 GBK 控制台抛 UnicodeEncodeError 把启动打断）
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
rem 数据整合分析系统 · Windows 一键启动（双击本文件）
cd /d "%~dp0"
echo ==============================================================
echo   数据整合分析系统 · 一键启动（Windows）
echo ==============================================================
echo.
set PY=
where py >nul 2>nul && set PY=py
if "%PY%"=="" (where python >nul 2>nul && set PY=python)
if "%PY%"=="" (
  echo X 没有找到 Python。请先安装 Python 3.9 或更高版本：
  echo     https://www.python.org/downloads/
  echo     安装时务必勾选 "Add python.exe to PATH"
  echo.
  pause
  exit /b 1
)
%PY% 启动.py %*
echo.
pause
