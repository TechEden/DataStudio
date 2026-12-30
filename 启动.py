#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动.py —— 一键启动（含环境自检）。普通用户双击 启动.command（Mac）/ 启动.bat（Windows）即调用本脚本。

它替用户挡掉四件最容易「第一次就失败」的事：

  ① Python 版本不够（< 3.9）→ 明确告知要装哪个版本，而不是抛一堆 Traceback
  ② 依赖没装（flask / pandas / numpy / openpyxl）→ 自动 pip install，失败给人话指引（含内网镜像写法）
  ③ 端口被占 → 若占用的就是本系统（已在运行）就直接打开浏览器；否则**自动换端口**，不让用户看到「Address already in use」
  ④ 数据目录不存在 → 提前提示「还没配数据源，可先用示例数据」，而不是等加载时一堆报错

命令行用法（排障时）：
    python 启动.py                  # 自检 + 启动 + 自动开浏览器
    python 启动.py --port 5005      # 指定端口
    python 启动.py --no-browser     # 不自动开浏览器
    python 启动.py --check          # 只做自检，不启动
    python 启动.py --no-install     # 缺依赖时不自动安装，只提示
"""
import argparse
import io
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

# IT-328：Windows 控制台默认是 GBK 编码 —— 本脚本要打印中文与框线字符，只要有一个字符
#   编不出来就抛 UnicodeEncodeError，把启动**中途打断**（用户看到的现象就是"双击闪一下就没了"）。
#   这里统一把输出兜成 utf-8 + 出错替换，任何控制台（GBK/UTF-8/重定向到文件）都能把话说完。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.abspath(__file__))
REQ = os.path.join(ROOT, "requirements.txt")
APP = os.path.join(ROOT, "app.py")
TITLE_MARK = "数据整合分析系统"      # 用来判断「占着端口的到底是不是本系统」

NEED = [("flask", "flask"), ("pandas", "pandas"), ("numpy", "numpy"), ("openpyxl", "openpyxl")]
OPTIONAL = [("python_calamine", "python-calamine", "读 Excel 的加速引擎（不装也能用，只是读大表慢）"),
            ("psutil", "psutil", "内存显示与脚本沙箱限制（不装只少这两项功能）")]

C_OK, C_WARN, C_ERR, C_DIM, C_END = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[0m"
if os.name == "nt":      # Windows 老终端不支持 ANSI，直接不用颜色
    C_OK = C_WARN = C_ERR = C_DIM = C_END = ""


def say(msg=""):
    print(msg, flush=True)


def line():
    say("─" * 62)


def check_python():
    v = sys.version_info
    if v < (3, 9):
        say("%s✗ Python 版本太低：%s%s" % (C_ERR, ".".join(map(str, v[:3])), C_END))
        say("  本系统需要 Python 3.9 或更高。")
        say("  · 官网下载：https://www.python.org/downloads/")
        say("  · 或装 Anaconda（自带 Python）")
        return False
    say("%s✓%s Python %s" % (C_OK, C_END, ".".join(map(str, v[:3]))))
    return True


def check_deps(auto_install=True):
    import importlib.util
    missing = [pip for mod, pip in NEED if importlib.util.find_spec(mod) is None]
    if missing:
        say("%s! 缺少运行依赖：%s%s" % (C_WARN, "、".join(missing), C_END))
        if not auto_install:
            say("  请手动安装： %s -m pip install -r requirements.txt" % os.path.basename(sys.executable))
            return False
        say("  正在自动安装（首次约 1~3 分钟，取决于网速）…")
        cmd = [sys.executable, "-m", "pip", "install", "-r", REQ]
        try:
            r = subprocess.run(cmd, cwd=ROOT)
        except Exception as e:
            say("%s✗ 安装失败：%s%s" % (C_ERR, e, C_END))
            return False
        if r.returncode != 0:
            say("")
            say("%s✗ 依赖安装失败。常见原因与处理：%s" % (C_ERR, C_END))
            say("  · 网络不通 / 内网限制 → 用国内镜像重试：")
            say("      %s -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple" % os.path.basename(sys.executable))
            say("  · 提示权限不足 → 先建虚拟环境再装：")
            say("      %s -m venv venv  然后  venv/bin/pip install -r requirements.txt" % os.path.basename(sys.executable))
            return False
        say("%s✓%s 依赖安装完成" % (C_OK, C_END))
    else:
        say("%s✓%s 运行依赖齐全（flask / pandas / numpy / openpyxl）" % (C_OK, C_END))

    import importlib.util
    lack = [txt for mod, _, txt in OPTIONAL if importlib.util.find_spec(mod) is None]
    if lack:
        say("%s·%s 可选加速/增强未装（不影响使用）：" % (C_DIM, C_END))
        for t in lack:
            say("    - %s" % t)
    return True


def port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.6)
        return s.connect_ex(("127.0.0.1", port)) != 0


def is_our_system(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=2.5) as r:
            html = r.read(4000).decode("utf-8", "ignore")
        return TITLE_MARK in html
    except Exception:
        return False


def pick_port(want):
    """返回 (端口, 是否已在运行)。端口被本系统占着 → 视为已在运行。"""
    if port_free(want):
        return want, False
    if is_our_system(want):
        return want, True
    say("%s! 端口 %d 被别的程序占用了，自动换一个…%s" % (C_WARN, want, C_END))
    for p in range(want + 1, want + 12):
        if port_free(p):
            say("  改用端口 %d" % p)
            return p, False
        if is_our_system(p):
            return p, True
    say("%s✗ %d~%d 全被占用，请先关掉占用端口的程序%s" % (C_ERR, want, want + 11, C_END))
    return None, False


def check_data_dir():
    """读 BASE_PATH 是否存在（不存在只提示，不阻塞——用户可以用示例数据先玩）。"""
    try:
        sys.path.insert(0, ROOT)
        import config as cfg
        base = cfg.get_effective().get("BASE_PATH") or cfg.BASE_PATH
    except Exception:
        base = "（读不到配置）"
    base = str(base)
    if base.startswith("（"):
        say("%s·%s 数据根路径：%s" % (C_DIM, C_END, base))
        return
    if os.path.isdir(base):
        say("%s✓%s 数据根路径已找到：%s" % (C_OK, C_END, base))
    else:
        say("%s!%s 数据根路径不存在：%s" % (C_WARN, C_END, base))
        say("    这不影响启动——可以先用「1 数据源」页的『⚡ 载入示例数据』试用，")
        say("    或点『📁 导入我的文件』导入自己的 Excel；要接固定数据源请在「配置中心」里改正路径。")


def wait_ready(port, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not port_free(port):          # 端口起来了
            if is_our_system(port):
                return True
        time.sleep(0.4)
    return False


def main():
    ap = argparse.ArgumentParser(description="一键启动数据整合分析系统")
    ap.add_argument("--port", type=int, default=int(os.environ.get("WB_PORT", "5002")))
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-install", action="store_true")
    ap.add_argument("--check", action="store_true", help="只自检，不启动")
    args = ap.parse_args()

    line()
    say("  数据整合分析系统 · 一键启动")
    line()
    say()

    ok = check_python()
    if not ok:
        return 1
    if not check_deps(auto_install=not args.no_install):
        return 1

    port, running = pick_port(args.port)
    if port is None:
        return 1
    if running:
        say("%s✓%s 系统已经在 %d 端口运行，直接打开浏览器（不用重复启动）" % (C_OK, C_END, port))
        if not args.no_browser:
            webbrowser.open("http://127.0.0.1:%d" % port)
        return 0

    check_data_dir()

    if args.check:
        say()
        say("%s自检通过%s（未启动，因为带了 --check）" % (C_OK, C_END))
        return 0

    say()
    line()
    env = dict(os.environ, WB_PORT=str(port), WB_DEBUG="0")   # 关调试重载：双击启动要干净、不重启
    proc = subprocess.Popen([sys.executable, APP], cwd=ROOT, env=env)
    say("  正在启动…（首次启动要读配置，约 2~10 秒）")
    if wait_ready(port):
        url = "http://127.0.0.1:%d" % port
        say("")
        say("  %s✓ 已就绪：%s%s" % (C_OK, url, C_END))
        say("")
        say("  · 关闭本窗口即停止服务（或按 Ctrl+C）")
        say("  · 第一次用，建议先在「1 数据源」点「⚡ 载入示例数据」看看效果")
        say("  · Excel 批量工具：%s/excel/" % url)
        say("")
        line()
        if not args.no_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
    else:
        say("%s! 等了 40 秒还没就绪，下面窗口里的报错信息能说明原因%s" % (C_WARN, C_END))

    try:
        proc.wait()
    except KeyboardInterrupt:
        say("\n正在停止…")
        # ⚠ Windows 上按 Ctrl+C，控制台会把事件**同时**发本脚本和子进程 app.py ——
        #   app.py 自己会走完优雅退出（那边的退出路径已改成"刷缓冲 + 跳过 finalize"，
        #   不会再蹦 Fatal Python error: _enter_buffered_busy）。
        #   所以先留时间让它自己退干净，超时再强杀；一上来就 terminate() 反而是在它收尾时插一刀。
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except Exception:
                proc.kill()
        say("已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
