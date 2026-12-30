#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键备份代码（IT-253 附带）。

做两件事：
  1) 把当前仓库**镜像推送**到 backup 远程（本地裸仓库，默认在
     ../版本发布包/_git备份/可视化分析系统.git）——历史完整、可随时回溯；
  2) 额外生成一份 **git bundle 单文件快照**（含全部分支与标签），保留最近 N 份，
     放到同一个目录，方便整体拷走 / 换机器。

用法（两种都行）：
    cd 可视化分析系统 && python 备份代码.py
    cd 可视化分析系统 && python3 备份代码.py

首次在一台新机器上恢复：
    git clone <备份目录>/可视化分析系统.git 可视化分析系统
    # 或者从 bundle： git clone 代码快照_YYYYMMDD_HHMM.bundle 可视化分析系统
"""
import glob
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BKLIB = os.path.abspath(os.path.join(HERE, "..", "版本发布包", "_git备份"))
KEEP = 5          # 保留最近几份 bundle 快照


def run(args):
    r = subprocess.run(args, cwd=HERE, capture_output=True, text=True)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n/1:.2f}".rstrip("0").rstrip(".") + unit
        n /= 1024.0


def main():
    os.makedirs(BKLIB, exist_ok=True)
    print("=" * 58)
    print("代码备份")
    print("  备份目录：" + BKLIB)
    print("=" * 58)

    code, head, _ = run(["git", "log", "-1", "--format=%h %s"])
    if code != 0:
        print("✗ 这里不是 git 仓库，或 git 不可用。")
        return 1
    print("当前版本：" + head)

    # 未提交改动只提醒、不自动提交（避免把半成品混进历史）
    _, st, _ = run(["git", "status", "--porcelain"])
    dirty = [l for l in st.splitlines() if l.strip()]
    if dirty:
        print(f"⚠️  注意：有 {len(dirty)} 处未提交改动，本次备份只含已提交内容：")
        for l in dirty[:8]:
            print("     " + l)
        if len(dirty) > 8:
            print(f"     …另有 {len(dirty) - 8} 处")
    print()

    ok = True

    # 1) 镜像推送到 backup 远程
    _, remotes, _ = run(["git", "remote"])
    if "backup" in remotes.split():
        code, out, err = run(["git", "push", "--mirror", "backup"])
        if code == 0:
            print("[1/2] 镜像推送到 backup 远程 …… OK")
        else:
            ok = False
            print("[1/2] 镜像推送失败：")
            print("     " + (err or out).replace("\n", "\n     ")[:600])
    else:
        print("[1/2] 未配置 backup 远程，已跳过（加上即可启用：")
        print('     git remote add backup "../版本发布包/_git备份/可视化分析系统.git"）')

    # 2) 生成 bundle 单文件快照
    stamp = time.strftime("%Y%m%d_%H%M")
    out_path = os.path.join(BKLIB, f"代码快照_{stamp}.bundle")
    if os.path.exists(out_path):
        # 同一分钟内重复跑，加后缀避免覆盖
        out_path = os.path.join(BKLIB, f"代码快照_{stamp}_{int(time.time()) % 100}.bundle")
    code, out, err = run(["git", "bundle", "create", out_path, "--all"])
    if code == 0 and os.path.exists(out_path):
        print(f"[2/2] 生成快照 …… OK  {os.path.basename(out_path)}（{human(os.path.getsize(out_path))}）")
    else:
        ok = False
        print("[2/2] 生成快照失败：")
        print("     " + (err or out).replace("\n", "\n     ")[:600])

    # 清理过旧的快照
    snaps = sorted(glob.glob(os.path.join(BKLIB, "代码快照_*.bundle")))
    for f in snaps[:-KEEP]:
        try:
            os.remove(f)
            print("     清理旧快照 " + os.path.basename(f))
        except OSError:
            pass
    print(f"     现有快照 {min(len(snaps), KEEP)} 份（保留最近 {KEEP} 份）")

    print()
    print("✅ 备份完成" if ok else "⚠️  备份未全部成功，请看上面提示")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
