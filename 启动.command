#!/bin/bash
# 数据整合分析系统 · Mac / Linux 一键启动
# 用法：双击本文件（首次若提示无权限，先在终端执行：chmod +x 启动.command）
cd "$(dirname "$0")" || exit 1
echo "=============================================================="
echo "  数据整合分析系统 · 一键启动（Mac）"
echo "=============================================================="
echo
PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "✗ 没有找到 Python。请先安装 Python 3.9 或更高版本："
  echo "    https://www.python.org/downloads/   （或装 Anaconda）"
  echo
  echo "按回车键关闭窗口。"; read -r _
  exit 1
fi
"$PY" 启动.py "$@"
echo
echo "按回车键关闭窗口。"
read -r _
