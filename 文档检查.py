#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档检查.py —— 校验「文档里写的数字」与「代码里的实际」是否一致。

为什么需要它
------------
文档最容易的失效方式不是写错，而是**过期**：方法加了 2 个、图表加了 1 种、
版本发到 v661，文档里还写着 91 / 31 / v659，看的人就被误导了。

本脚本检查这几处（都能通过 `生成使用说明书.py` 一键修好）：

  1) 《使用说明书.md》里的 DOCCHECK 标记      → 方法数 / 分类数 / 图表数 / 版本号
  2) 《方法使用说明.md》标题里的方法数          → 与代码实际方法数
  3) 启动说明.txt 里的「方法库 N 种」「顶栏 N 个步骤」「跑回归.py 共 N 个脚本」
  4) 可选：--docs 检查 docs/ 下的图文手册文件是否存在

用法
----
    python 文档检查.py            # 检查并打印结果（有问题返回码 1）
    python 文档检查.py --docs     # 额外检查 docs/ 下手册文件是否齐

在发版流程里跑一次即可（release.py 结束会提示）。
"""
import ast
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)


def _read(path):
    try:
        return io.open(path, encoding="utf-8").read()
    except Exception:
        return ""


def suite_count():
    """现取「默认跑回归要执行多少个脚本」= SUITE + SUITE_PY + EXTRA 三个列表的长度之和。

    IT-446（2026-10-02）：`启动说明.txt` 里这个数字是**手写**的，实测已经过期过
      （写「41 套」，而当时实际是 42 套画布/界面 + 6 套纯后端 + 2 个冒烟探针 = 50 个脚本）。
    这里用 AST 直接读三个列表字面量 —— 既不手抄常量，也不会触发 `跑回归.py` 的模块级副作用
      （它在 import 时会去探测 node 路径、NODE_PATH，没必要为了数个数跑那一套）。
    """
    src = _read(os.path.join(ROOT, "跑回归.py"))
    if not src:
        return -1
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return -1
    total = 0
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            t = node.targets[0]
            if isinstance(t, ast.Name) and t.id in ("SUITE", "SUITE_PY", "EXTRA") \
                    and isinstance(node.value, ast.List):
                total += len(node.value.elts)
    return total


def actual_counts():
    """直接从代码抽实际值（复用生成器的解析逻辑，保证同一事实源）。"""
    import importlib
    gen = importlib.import_module("生成使用说明书")
    D = gen.parse_code()
    return D["counts"], D["ver"]


def main():
    problems = []
    notes = []

    counts, ver = actual_counts()
    am, ac, av, aver = counts["methods"], counts["cats"], counts["viz"], ver

    # ── 1) 使用说明书 ──
    md = _read(os.path.join(ROOT, "使用说明书.md"))
    if not md:
        problems.append("《使用说明书.md》不存在 → 跑 `python 生成使用说明书.py`")
    else:
        m = re.search(r"<!-- DOCCHECK methods=(\d+) cats=(\d+) viz=(\d+) ver=(\w+) -->", md)
        if not m:
            problems.append("《使用说明书.md》缺少 DOCCHECK 标记（被手改过？）→ 重新生成")
        else:
            pairs = [("方法数", int(m.group(1)), am), ("分类数", int(m.group(2)), ac),
                     ("图表种数", int(m.group(3)), av), ("版本号", m.group(4), aver)]
            for label, docv, codev in pairs:
                if docv != codev:
                    problems.append("《使用说明书.md》%s：文档写 %s，代码是 %s" % (label, docv, codev))

    # ── 2) 方法使用说明 ──
    mm = _read(os.path.join(ROOT, "方法使用说明.md"))
    if mm:
        m = re.search(r"全 (\d+) 种", mm)
        if m and int(m.group(1)) != am:
            problems.append("《方法使用说明.md》标题写「全 %s 种」，代码实际 %d 种" % (m.group(1), am))
        m2 = re.search(r"按 \*\*(\d+) 大类\*\*", mm)
        if m2 and int(m2.group(1)) != ac:
            problems.append("《方法使用说明.md》写「%s 大类」，代码实际 %d 大类" % (m2.group(1), ac))
        m3 = re.search(r"适用版本：\*\*(v\d+)\*\*", mm)
        if m3 and m3.group(1) != aver:
            notes.append("《方法使用说明.md》适用版本 %s ≠ 当前 %s（release.py 会自动同步，若提示未改请手动核对）"
                         % (m3.group(1), aver))

    # ── 3) 启动说明 ──
    qd = _read(os.path.join(ROOT, "启动说明.txt"))
    if qd:
        m = re.search(r"方法库 (\d+) 种", qd)
        if m and int(m.group(1)) != am:
            problems.append("启动说明.txt 写「方法库 %s 种」，代码实际 %d 种" % (m.group(1), am))
        html = _read(os.path.join(ROOT, "templates", "index.html"))
        n_steps = len(re.findall(r'class="pstep" data-step=', html))
        n_ext = len(re.findall(r'class="pstep pstep-ext"', html))
        m = re.search(r"顶栏 (\d+) 个步骤", qd)
        if m and int(m.group(1)) != n_steps:
            problems.append("启动说明.txt 写「顶栏 %s 个步骤」，实际 %d 个步骤" % (m.group(1), n_steps))
        m = re.search(r"(\d+) 个外挂工具", qd)
        if m and int(m.group(1)) != n_ext:
            problems.append("启动说明.txt 写「%s 个外挂工具」，实际 %d 个" % (m.group(1), n_ext))
        m = re.search(r"当前版本 v(\d+)", qd)
        if m and ("v" + m.group(1)) != aver:
            problems.append("启动说明.txt 写「当前版本 v%s」，代码实际 %s" % (m.group(1), aver))
        # IT-446：回归脚本数也归它管（手写数字最常过期的一处，实测写 41、实际 50）
        n_scripts = suite_count()
        m = re.search(r"跑回归\.py（共 (\d+) 个脚本", qd)
        if m and n_scripts > 0 and int(m.group(1)) != n_scripts:
            problems.append("启动说明.txt 写「跑回归.py 共 %s 个脚本」，实际 %d 个"
                            % (m.group(1), n_scripts))

    # ── 4) docs 手册 ──
    if "--docs" in sys.argv:
        for f in ["使用说明书.html", "节点续算图文手册.html"]:
            p = os.path.join(ROOT, "docs", f)
            if not os.path.exists(p):
                problems.append("docs/%s 不存在 → 跑 `python 生成使用说明书.py`" % f)

    # ── 输出 ──
    n_scripts = suite_count()
    print("代码实际：方法 %d 个 / %d 大类 · 图表 %d 种 · 版本 %s · 回归 %d 个脚本"
          % (am, ac, av, aver, n_scripts))
    if notes:
        for n in notes:
            print("  [提示] " + n)
    if problems:
        print("\n[FAIL] 文档与代码不一致 %d 处：" % len(problems))
        for p in problems:
            print("  · " + p)
        print("\n修法：python 生成使用说明书.py  （自动同步自动部分；手写文案改脚本里的 SCENARIOS）")
        return 1
    print("[PASS] 文档与代码一致 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
