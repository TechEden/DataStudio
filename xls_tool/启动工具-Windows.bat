@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

echo.
echo ================================================
echo    ExcelKit 拆分工具  一键启动 (Windows)
echo ================================================
echo.

REM 1. 检查 Python
where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.8 及以上版本：
    echo   https://www.python.org/downloads/
    echo   安装时请务必勾选 "Add Python to PATH"
    pause
    exit /b 1
)
for /f "tokens=2 delims= " %%v in ('python -V') do set PY_VER=%%v
echo [OK] Python %PY_VER% 已检测到

REM 2. 虚拟环境
if not exist ".venv" (
    echo [信息] 首次运行，正在创建虚拟环境...
    python -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败。
        pause
        exit /b 1
    )
)
call ".venv\Scripts\activate.bat"

REM 3. 依赖
python -c "import flask, openpyxl, cryptography, flask_cors" >nul 2>nul
if errorlevel 1 (
    echo [信息] 首次运行，正在安装依赖（请保持联网）...
    python -m pip install --upgrade pip -q
    python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple -q
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络后重试。
        pause
        exit /b 1
    )
)
echo [OK] 依赖已就绪

REM 4. 启动
if not defined APP_DATA_DIR set APP_DATA_DIR=%CD%
if not defined FLASK_HOST set FLASK_HOST=127.0.0.1
if not defined FLASK_PORT set FLASK_PORT=5001
if not defined FLASK_DEBUG set FLASK_DEBUG=0

echo.
echo ================================================
echo   服务已启动
echo   请在浏览器打开:  http://127.0.0.1:%FLASK_PORT%
echo   关闭工具: 在此窗口按 Ctrl+C
echo ================================================
echo.

start "" "http://127.0.0.1:%FLASK_PORT%"
python app.py
pause
