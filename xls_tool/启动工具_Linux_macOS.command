#!/usr/bin/env bash
# ExcelKit 拆分工具 - 一键启动（macOS / Linux）
# 双击或在终端运行即可，首次会自动安装依赖

set -e

# 定位到脚本所在目录（根目录即项目根）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo ""
echo "================================================"
echo "   ExcelKit 拆分工具  一键启动"
echo "================================================"
echo ""

# 1. 检查 Python3
if ! command -v python3 >/dev/null 2>&1; then
    echo "[错误] 未检测到 python3，请先安装 Python 3.8 及以上版本："
    echo "  macOS:  https://www.python.org/downloads/  或  brew install python"
    echo "  Linux:  sudo apt install python3 python3-venv python3-pip"
    read -r -p "按回车键退出..."
    exit 1
fi
PY_VER=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
echo "[OK] Python $PY_VER 已检测到"

# 2. 虚拟环境
VENV_DIR="$SCRIPT_DIR/.venv"
if [ ! -d "$VENV_DIR" ]; then
    echo "[信息] 首次运行，正在创建虚拟环境..."
    python3 -m venv "$VENV_DIR" || {
        echo "[错误] 创建虚拟环境失败。Linux 请执行: sudo apt install python3-venv"
        read -r -p "按回车键退出..."
        exit 1
    }
fi
. "$VENV_DIR/bin/activate"

# 3. 依赖
if ! python -c "import flask, openpyxl, cryptography, flask_cors" 2>/dev/null; then
    echo "[信息] 首次运行，正在安装依赖（请保持联网）..."
    python -m pip install --upgrade pip -q
    python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple -q || {
        echo "[错误] 依赖安装失败，请检查网络后重试。"
        read -r -p "按回车键退出..."
        exit 1
    }
fi
echo "[OK] 依赖已就绪"

# 4. 启动
export APP_DATA_DIR="$SCRIPT_DIR"
export FLASK_HOST="127.0.0.1"
export FLASK_PORT="${FLASK_PORT:-5001}"
export FLASK_DEBUG="0"

echo ""
echo "================================================"
echo "  服务已启动"
echo "  请在浏览器打开:  http://127.0.0.1:$FLASK_PORT"
echo "  关闭工具: 在此窗口按 Ctrl+C"
echo "================================================"
echo ""

# 延时打开浏览器
(
    sleep 2
    URL="http://127.0.0.1:$FLASK_PORT"
    if command -v open >/dev/null 2>&1; then
        open "$URL" >/dev/null 2>&1 || true
    elif command -v xdg-open >/dev/null 2>&1; then
        xdg-open "$URL" >/dev/null 2>&1 || true
    fi
) &

python app.py
