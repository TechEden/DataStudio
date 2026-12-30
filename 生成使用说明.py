# -*- coding: utf-8 -*-
"""生成《使用说明》——顶栏「8 使用说明」页（docs/使用说明.html）。

IT-362 / V7：把散在各处的说明合成一份**图文并茂的主力文档**，随产品一起发布。

设计要点（改这份脚本前请先读）：
1. **文档跟着代码走**：方法清单、中文名/分类/描述、图表清单、版本号全部从 `static/app.js` 抽取；
   方法的「用途/场景/参数说明/示例/易踩的坑/配置详解」来自 `docsrc/method_docs.json`；
   各页面的操作说明来自 `docsrc/module_docs.json`。改完功能重跑本脚本即同步，**不要手改 HTML**（会被覆盖）。
2. **图片全部是内联 SVG**：历史上的《使用说明书》用截图，代码一改图就失联、连线还错位；
   本页所有示意图都是脚本画出来的矢量图，几何确定、不会失真失链。
3. 产出的 HTML **自包含**（内联 CSS/JS），既能被顶栏 iframe 嵌入，也能双击单独打开。
4. 🔴 **IT-413 起，另外四份文档的「独有内容」也由本脚本并进对应章节**（见文件下方的 `MERGE`）：
   《使用说明书》→「先看这里」、《口径手册》→「1 数据源」、《节点续算图文手册》→「2 整合」、
   《可视化使用说明书》→「4 可视化」。第 8 页从此**只有一份文档**，左侧目录不再有第二组。
   内容源与取舍清单都在 `MERGE` 里；`doc_md.pick()` 一节都没挑到会**直接报错**，不会静默少一节。

用法：  python 生成使用说明.py
"""
from __future__ import annotations

import io
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "docs", "使用说明.html")
METHOD_JSON = os.path.join(ROOT, "docsrc", "method_docs.json")
MODULE_JSON = os.path.join(ROOT, "docsrc", "module_docs.json")

sys.path.insert(0, ROOT)
import doc_md        # noqa: E402  —— 共享的 md 渲染器（见 doc_md.py 顶部说明）


# ─────────────────────────── 读取与抽取 ───────────────────────────
def read_text(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def _read_or_fail(p, hint):
    """要并入本说明的文档必须在场 —— 缺了就直接停，不静默少一节（本项目红线 5）。"""
    if not os.path.exists(p):
        sys.exit("✗ 找不到 %s\n  %s" % (p, hint))
    return read_text(p)


def _block(src, start_marker):
    """从 start_marker 起，取到与之配对的、独立成行的收尾大括号为止。"""
    i = src.find(start_marker)
    if i < 0:
        return ""
    j = src.find("\n", i)
    buf = []
    for ln in src[j:].split("\n"):
        if re.match(r"^\s*\};?\s*$", ln):
            break
        buf.append(ln)
    return "\n".join(buf)


def parse_methods(js):
    """抽 S_METHODS：type → {l 中文名, c 分类, d 描述, s 来源, x 示例, hot 常用}"""
    blk = _block(js, "const S_METHODS = {")
    out = {}
    for ln in blk.split("\n"):
        m = re.match(r"\s*([A-Za-z_][\w]*):\s*\{(.*)\},?\s*$", ln)
        if not m:
            continue
        key, inner = m.group(1), m.group(2)

        def pick(name):
            mm = re.search(name + r':\s*"([^"]*)"', inner)
            return mm.group(1) if mm else ""

        out[key] = {"l": pick("l"), "c": pick("c"), "d": pick("d"),
                    "s": pick("s"), "x": pick("x"),
                    "hot": bool(re.search(r"\bhot:\s*1", inner))}
    return out


def parse_flow_methods(js):
    """IT-289：流程控制类方法（循环开始/结束、断点观测）不在 S_METHODS 里，单列在 CV_FLOW_METHODS。
    它们同样出现在界面方法库（94 张卡的另外 3 张），文档必须一起收，否则「界面有、文档没有」。
    """
    out = {}
    for m in re.finditer(r'\{\s*type:\s*"([^"]+)",\s*l:\s*"([^"]*)",\s*c:\s*"([^"]*)",\s*d:\s*"([^"]*)"', js):
        key = m.group(1)
        # 只收这 3 个流程控制节点（避免把其它同形对象误收进来）
        if key not in ("loop_start", "loop_end", "breakpoint"):
            continue
        inner = js[m.start():m.end()]
        xs = re.search(r'x:\s*"([^"]*)"', inner)
        out[key] = {"l": m.group(2), "c": m.group(3), "d": m.group(4),
                    "s": (re.search(r's:\s*"([^"]*)"', inner).group(1)
                          if re.search(r's:\s*"([^"]*)"', inner) else ""),
                    "x": xs.group(1) if xs else "",
                    "hot": bool(re.search(r"\bhot:\s*true", inner))}
    return out


def parse_cats(js):
    m = re.search(r"const CV_CATS = \[([^\]]*)\]", js)
    if not m:
        return []
    return [x for x in re.findall(r'"([^"]+)"', m.group(1)) if x not in ("全部", "常用")]


def parse_cat_color(js):
    m = re.search(r"const CV_ICBG = \{([^}]*)\}", js)
    if not m:
        return {}
    return dict(re.findall(r'"([^"]+)":\s*"(#[0-9A-Fa-f]{6})"', m.group(1)))


def parse_viz(js):
    """抽 VIZ_TYPES（图表类型）与 VIZ_EXAMPLES（每种图的示例配置）"""
    types = []
    for m in re.finditer(r'\{\s*id:\s*"([^"]+)",\s*name:\s*"([^"]*)",\s*grp:\s*"([^"]*)"', js):
        types.append({"id": m.group(1), "name": m.group(2), "grp": m.group(3)})
    ex = {}
    for ln in _block(js, "const VIZ_EXAMPLES = {").split("\n"):
        mm = re.match(r'\s*"?([A-Za-z0-9_\-]+)"?:\s*"([^"]*)",?\s*$', ln)
        if mm:
            ex[mm.group(1)] = mm.group(2)
    return types, ex


def parse_ver(js):
    m = re.search(r'window\.APP_VER\s*=\s*"([^"]+)"', js)
    return m.group(1) if m else "—"


def load_json(p):
    if not os.path.exists(p):
        return {}
    with io.open(p, encoding="utf-8") as f:
        return json.load(f)


# ─────────────────────────── SVG 画图小工具 ───────────────────────────
# 约定：浅蓝=起点/数据，白=处理环节，浅绿=结果（产物）。

def _open(w, h, mid, title):
    return (
        '<svg class="dg" viewBox="0 0 %d %d" xmlns="http://www.w3.org/2000/svg" '
        'role="img" aria-label="%s">'
        '<defs><marker id="%s" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
        'markerHeight="7" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#8aa0bb"/></marker></defs>'
        % (w, h, title, mid))


CLOSE = "</svg>"


def bx(x, y, w, h, t, sub="", tone="w"):
    """一个矩形环节"""
    fill = {"w": "#ffffff", "b": "#eaf3fb", "g": "#eefaf1"}[tone]
    stroke = {"w": "#ccd8e6", "b": "#a9cbea", "g": "#a7dfba"}[tone]
    s = ('<rect x="%d" y="%d" width="%d" height="%d" rx="8" fill="%s" stroke="%s" stroke-width="1.2"/>'
         % (x, y, w, h, fill, stroke))
    y0 = y + h / 2 + (-2 if sub else 0)
    s += ('<text x="%s" y="%s" text-anchor="middle" font-size="13" font-weight="600" '
          'fill="#1c2536">%s</text>' % (x + w / 2, y0, t))
    if sub:
        s += ('<text x="%s" y="%s" text-anchor="middle" font-size="11" fill="#7b8597">%s</text>'
              % (x + w / 2, y0 + 16, sub))
    return s


def ar(x1, y1, x2, y2, mid):
    return ('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#8aa0bb" stroke-width="1.6" '
            'marker-end="url(#%s)"/>' % (x1, y1, x2, y2, mid))


def note(x, y, t, size=11, anchor="start", color="#7b8597", weight=400):
    return ('<text x="%d" y="%d" text-anchor="%s" font-size="%d" fill="%s" font-weight="%s">%s</text>'
            % (x, y, anchor, size, color, weight, t))


def port(x, y, label="", side="left", num=None):
    """节点上的圆端口（侧边决定标签放左还是放右）"""
    s = ('<circle cx="%d" cy="%d" r="6" fill="#ffffff" stroke="#0a5bb5" stroke-width="1.6"/>' % (x, y))
    if num:
        s += ('<text x="%d" y="%d" text-anchor="middle" font-size="8" fill="#0a5bb5">%s</text>'
              % (x, y + 3, num))
    if label:
        s += note(x - 12, y + 4, label) if side == "left" else note(x + 12, y + 4, label)
    return s


# ─────────────────────────── 各张示意图 ───────────────────────────

def svg_overview():
    m = "mk-ov"
    s = _open(880, 250, m, "系统总流程")
    s += bx(20, 26, 170, 58, "本地数据文件", "Excel / CSV · 同步盘", "b")
    s += bx(240, 26, 190, 58, "1 数据源", "选文件·Sheet·跳行·筛列", "w")
    s += bx(480, 26, 150, 58, "内存表", "后面所有页的取数对象", "g")
    s += ar(190, 55, 238, 55, m)
    s += ar(430, 55, 478, 55, m)
    s += note(650, 42, "首次读取会落磁盘缓存，", 11)
    s += note(650, 60, "之后再打开秒进（不必重复解析大表）", 11)
    # 竖直主干 + 横向总线
    s += '<line x1="555" y1="84" x2="555" y2="118" stroke="#8aa0bb" stroke-width="1.6"/>'
    s += '<line x1="88" y1="118" x2="712" y2="118" stroke="#8aa0bb" stroke-width="1.6"/>'
    row2 = [(20, "2 整合（画布）", "加工成新表"), (176, "3 分析", "按口径出结论"),
            (332, "4 可视化", "图表 / 看板"), (488, "5 拆分", "按列拆成多文件"),
            (644, "6 工具", "脚本 / 口径")]
    for x, t, sub in row2:
        cxx = x + 68
        s += ar(cxx, 120, cxx, 152, m)
        s += bx(x, 154, 136, 56, t, sub, "w")
    s += CLOSE
    return s


def svg_load_chain():
    m = "mk-ld"
    s = _open(880, 190, m, "读取链路")
    steps = [(20, "① 定位文件", "通配 / 精确 → 取最新", "b", 110),
             (170, "② 选 Sheet", "一个文件多张表", "w", 110),
             (320, "③ 跳行", "去掉标题脏行", "w", 110),
             (470, "④ 筛列·改名", "columns / rename", "w", 110),
             (620, "⑤ 磁盘缓存", "cache/readcache", "w", 110),
             (770, "内存表", "读了就能用", "g", 90)]
    for i, (x, t, sub, tone, wdt) in enumerate(steps):
        s += bx(x, 60, wdt, 62, t, sub, tone)
        if i < len(steps) - 1:
            s += ar(x + wdt, 91, steps[i + 1][0] - 2, 91, m)
    s += note(20, 40, "配的那份文件找不到时，系统会去同目录找同类名、取日期最新的那一个", 12)
    s += note(20, 162, "表配置一旦变更（Sheet / 跳行 / 筛选列 / 改名），旧缓存会自动失效并重读", 12)
    s += CLOSE
    return s


def svg_canvas_node():
    """画布节点结构解剖图"""
    m = "mk-cn"
    s = _open(880, 336, m, "节点结构")
    s += ('<rect x="300" y="60" width="270" height="190" rx="12" fill="#ffffff" '
          'stroke="#c9d6e4" stroke-width="1.4"/>')
    s += '<line x1="300" y1="100" x2="570" y2="100" stroke="#e4e8f0" stroke-width="1"/>'
    s += note(316, 86, "节点标题（双击可改名）", 13, "start", "#1c2536", 600)
    s += '<circle cx="548" cy="82" r="6" fill="#16a34a"/>'
    s += note(566, 86, "状态点", 11)
    # 内联芯片
    s += ('<rect x="316" y="116" width="72" height="26" rx="13" fill="#eaf3fb" stroke="#a9cbea" '
          'stroke-width="1"/>')
    s += note(352, 133, "行筛选", 11, "middle", "#0a5bb5")
    s += ('<rect x="396" y="116" width="60" height="26" rx="13" fill="#eaf3fb" stroke="#a9cbea" '
          'stroke-width="1"/>')
    s += note(426, 133, "求和", 11, "middle", "#0a5bb5")
    s += note(464, 133, "← 内联芯片", 11, "start")
    # 产物表徽标
    s += ('<rect x="316" y="156" width="92" height="22" rx="6" fill="#eef2f7" stroke="#cfd9e6" '
          'stroke-width="1"/>')
    s += note(362, 171, "⎘ node_x1", 10, "middle", "#465064")
    s += note(416, 171, "← 产物表名（其它页可直接用）", 11, "start")
    # 底部按钮
    s += ('<rect x="316" y="192" width="238" height="26" rx="8" fill="#f5f8fc" stroke="#cfd9e6" '
          'stroke-width="1"/>')
    s += note(435, 209, "＋ 添加方法 / ⚙ 配置参数", 11, "middle", "#465064")
    # 端口
    s += port(300, 150, "输入口 df1", "left", "1")
    s += port(300, 190, "输入口 df2", "left", "2")
    s += '<circle cx="300" cy="228" r="6" fill="#ffffff" stroke="#0a5bb5" stroke-width="1.2"/>'
    s += note(288, 232, "＋ 添加入口", 11, "end")
    s += port(570, 130, "输出口", "right")
    # IT-365 E2：原来两条长说明横着排在输出口右侧（x=582 起），正好压进「下游节点」框里叠字
    #   → 改成短标签贴端口，长说明挪到节点下方的空白带（y=268/288），谁也不挡谁
    s += note(300, 270, "▶ 输出口可拖向下一个节点；多输出时右侧会出现 ① ② ③ 多个输出口，各连各的下游", 11, "start")
    # 上下游
    s += bx(50, 118, 150, 56, "上游节点 / 表节点", "拖它的输出口过来 →", "b")
    s += ar(202, 146, 296, 146, m)
    s += bx(720, 104, 140, 56, "下游节点", "← 接它加工后的数据", "w")
    s += ar(602, 130, 716, 130, m)
    s += note(20, 306, "左边是输入（df1、df2…），右边是输出；连线方向永远是「输出 → 输入」", 12)
    s += CLOSE
    return s


def svg_py_multi():
    """Python 节点：多输入多输出"""
    m = "mk-py"
    s = _open(880, 262, m, "Python 多进多出")
    for i, (t, sub) in enumerate([("表 A", "脚本里叫 df1"), ("表 B", "脚本里叫 df2"), ("表 C", "脚本里叫 df3")]):
        y = 30 + i * 66
        s += bx(20, y, 110, 46, t, sub, "b")
        s += ar(132, y + 23, 214, 96 + i * 26, m)
    s += ('<rect x="216" y="72" width="180" height="96" rx="12" fill="#ffffff" stroke="#c9d6e4" '
          'stroke-width="1.4"/>')
    s += note(306, 104, "Python 脚本", 14, "middle", "#1c2536", 600)
    s += note(306, 126, "Py", 12, "middle", "#7c3aed", 700)
    s += note(306, 148, "df1/df2/df3 → return 多张表", 11, "middle")
    for i in range(3):
        s += ('<circle cx="216" cy="%d" r="6" fill="#ffffff" stroke="#0a5bb5" stroke-width="1.6"/>'
              % (96 + i * 26))
        s += ('<text x="216" y="%d" text-anchor="middle" font-size="8" fill="#0a5bb5">%d</text>'
              % (99 + i * 26, i + 1))
    for i in range(2):
        s += ('<circle cx="396" cy="%d" r="6" fill="#ffffff" stroke="#0a5bb5" stroke-width="1.6"/>'
              % (100 + i * 40))
        s += ('<text x="396" y="%d" text-anchor="middle" font-size="8" fill="#0a5bb5">%d</text>'
              % (103 + i * 40, i + 1))
    s += bx(470, 74, 130, 52, "输出 1", "结果表 A", "g")
    s += bx(470, 128, 130, 52, "输出 2", "结果表 B", "g")
    s += ar(404, 100, 468, 100, m)
    s += ar(404, 140, 468, 140, m)
    s += bx(660, 74, 190, 52, "下游①（比如明细）", "", "w")
    s += bx(660, 128, 190, 52, "下游②（比如汇总）", "", "w")
    s += ar(602, 100, 658, 100, m)
    s += ar(602, 140, 658, 140, m)
    s += note(20, 238, "return 几张，节点右侧就出现几个输出按钮；每个按钮可以分别连到不同的下游 —— 一次算出，多处复用", 12)
    s += CLOSE
    return s


def svg_join():
    m = "mk-jn"
    s = _open(880, 216, m, "JOIN 关联")
    s += bx(30, 30, 170, 52, "主表（左表）", "保留它的全部行", "b")
    s += bx(30, 104, 170, 52, "关联表 1", "按连接键补充列", "b")
    s += bx(30, 172, 170, 46, "关联表 2", "", "b")
    s += ar(202, 56, 322, 96, m)
    s += ar(202, 130, 322, 118, m)
    s += ar(202, 195, 322, 140, m)
    s += ('<rect x="324" y="76" width="170" height="76" rx="10" fill="#ffffff" stroke="#c9d6e4" '
          'stroke-width="1.4"/>')
    s += note(409, 106, "JOIN（VLOOKUP）", 14, "middle", "#1c2536", 600)
    s += note(409, 130, "主表 + 多路关联表", 11, "middle")
    s += ar(496, 114, 566, 114, m)
    s += bx(568, 82, 190, 64, "关联结果", "行数 = 主表行数（可放大）", "g")
    s += note(30, 24, "要点：连接键两侧按文本比对；参考表的键列若不唯一，结果行数会被放大", 12)
    s += CLOSE
    return s


def svg_pivot():
    """透视：长表转宽表"""
    m = "mk-pv"
    s = _open(880, 208, m, "透视")
    cw, rh, y0 = 88, 30, 44
    s += note(20, 28, "长表（每行一个组合）", 12, "start", "#465064", 600)
    for i, head in enumerate(["部门", "月份", "收入"]):
        s += ('<rect x="%d" y="%d" width="%d" height="%d" fill="#eaf3fb" stroke="#a9cbea" '
              'stroke-width="1"/>' % (20 + i * cw, y0, cw, rh))
        s += note(20 + i * cw + 8, y0 + 20, head, 11, "start", "#0a5bb5")
    for r, row in enumerate([["东区", "1月", "10"], ["东区", "2月", "12"], ["西区", "1月", "8"]]):
        for c, v in enumerate(row):
            s += ('<rect x="%d" y="%d" width="%d" height="%d" fill="#ffffff" stroke="#dbe3ec" '
                  'stroke-width="1"/>' % (20 + c * cw, y0 + (r + 1) * rh, cw, rh))
            s += note(20 + c * cw + 8, y0 + (r + 1) * rh + 20, v, 11, "start", "#465064")
    s += note(20, 186, "index＝行(部门) · columns＝列(月份) · values＝值(收入)", 12)
    s += ar(310, 100, 372, 100, m)
    x1 = 392
    s += note(x1, 28, "宽表（月份取值摊成列）", 12, "start", "#465064", 600)
    for i, head in enumerate(["部门", "1月", "2月"]):
        s += ('<rect x="%d" y="%d" width="%d" height="%d" fill="#eaf3fb" stroke="#a9cbea" '
              'stroke-width="1"/>' % (x1 + i * cw, y0, cw, rh))
        s += note(x1 + i * cw + 8, y0 + 20, head, 11, "start", "#0a5bb5")
    for r, row in enumerate([["东区", "10", "12"], ["西区", "8", "—"]]):
        for c, v in enumerate(row):
            s += ('<rect x="%d" y="%d" width="%d" height="%d" fill="#ffffff" stroke="#dbe3ec" '
                  'stroke-width="1"/>' % (x1 + c * cw, y0 + (r + 1) * rh, cw, rh))
            s += note(x1 + c * cw + 8, y0 + (r + 1) * rh + 20, v, 11, "start", "#465064")
    s += note(x1, 186, "⚠ 值列是纯文本时，聚合别选「求和 / 均值」，会直接报错 —— 选「计数」", 12)
    s += CLOSE
    return s


def svg_viz_slots(n_viz):
    m = "mk-vz"
    s = _open(880, 196, m, "可视化槽位")
    s += bx(20, 40, 130, 56, "选一张表", "内存表 / 节点产物", "b")
    s += ar(152, 68, 200, 68, m)
    s += note(204, 34, "把字段拖进槽位：", 12, "start", "#465064", 600)
    for i, t in enumerate(["X 轴（维度）", "Y 轴（度量）", "颜色（分组）", "大小 / 标签 / 提示"]):
        y = 44 + i * 26
        s += ('<rect x="204" y="%d" width="152" height="22" rx="6" fill="#f5f8fc" stroke="#cfd9e6" '
              'stroke-width="1"/>' % y)
        s += note(214, y + 15, t, 11, "start", "#465064")
    s += ar(360, 68, 430, 68, m)
    # IT-417：图型数从 static/app.js 现取（红线 28：能现取的数字别手写）
    s += bx(432, 40, 140, 56, "选图表类型", "%d 种 · 按下表挑" % n_viz, "w")
    s += ar(574, 68, 626, 68, m)
    s += bx(628, 40, 210, 56, "画布出图", "存图表库 / 拼看板 / 导 PNG", "g")
    s += note(20, 140, "怎么挑图：比大小 → 柱状/条形；看变化 → 折线/面积；看占比 → 饼/环形/玫瑰/瀑布；", 12)
    s += note(20, 162, "看分布 → 散点/箱线；看关系 → 热力/相关；有层级 → 旭日/矩形树图/漏斗", 12)
    s += CLOSE
    return s


# ─────────────────────────── HTML 组装 ───────────────────────────
def esc(s):
    return (str(s if s is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def steps_html(steps):
    if not steps:
        return '<div class="empty">（这一节还没写操作步奏）</div>'
    return '<ol class="stp">%s</ol>' % "".join("<li>%s</li>" % esc(s) for s in steps)


def fields_html(fields, title="字段 / 按钮说明"):
    if not fields:
        return ""
    rows = "".join("<tr><th>%s</th><td>%s</td></tr>" % (esc(k), esc(v)) for k, v in fields.items())
    return '<div class="fld"><div class="fld-h">%s</div><table class="ft">%s</table></div>' % (title, rows)


def faq_html(faqs, title="常见问题"):
    if not faqs:
        return ""
    rows = []
    for f in faqs:
        if isinstance(f, dict):
            q, a = f.get("q", ""), f.get("a", "")
        else:
            q, a = str(f), ""
        rows.append("<details class='q'><summary>%s</summary><div class='qa'>%s</div></details>"
                    % (esc(q), esc(a).replace("\n", "<br>")))
    return '<div class="faq"><div class="fld-h">%s</div>%s</div>' % (title, "".join(rows))


def notes_html(notes, title="要注意"):
    if not notes:
        return ""
    return ('<div class="tip"><div class="tip-h">%s</div><ul class="bul">%s</ul></div>'
            % (title, "".join("<li>%s</li>" % esc(n) for n in notes)))


def mod_html(mod):
    h = '<p class="lead">%s</p>' % esc(mod["one"]) if mod.get("one") else ""
    h += steps_html(mod.get("steps"))
    h += fields_html(mod.get("fields"))
    h += notes_html(mod.get("notes"))
    h += faq_html(mod.get("faq"))
    return h


# ── IT-365 E4：复杂方法的「输入 → 输出」对照示意图（CSS 小表，随文档重生成永不过时）──
def _tbl_html(head, rows):
    th = "".join("<th>%s</th>" % esc(h) for h in head)
    tr = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % esc(c) for c in r) for r in rows)
    return '<table class="mf-tb"><tr>%s</tr>%s</table>' % (th, tr)


def method_fig_html(key):
    fig = METHOD_FIGS.get(key)
    if not fig:
        return ""
    cap = '<p class="mf-cap">%s</p>' % esc(fig["cap"]) if fig.get("cap") else ""
    return ('<div class="mfig"><div class="mf-side"><div class="mf-tag">输入</div>%s</div>'
            '<span class="mf-arrow">➜</span>'
            '<div class="mf-side"><div class="mf-tag out">输出</div>%s</div></div>%s'
            % (_tbl_html(fig["in"][0], fig["in"][1]),
               _tbl_html(fig["out"][0], fig["out"][1]), cap))


METHOD_FIGS = {
    "groupby": {
        "in": (["客户", "部门", "收入"], [["A公司", "甲部", "100"], ["A公司", "乙部", "80"], ["B公司", "甲部", "60"]]),
        "out": (["客户（分组列）", "收入（求和）"], [["A公司", "180"], ["B公司", "60"]]),
        "cap": "按「客户」分组，对「收入」求和——多列分组就是多列组合各算各的。"},
    "pivot": {
        "in": (["月份", "部门", "收入"], [["1月", "甲部", "100"], ["1月", "乙部", "80"], ["2月", "甲部", "120"]]),
        "out": (["月份", "甲部", "乙部"], [["1月", "100", "80"], ["2月", "120", "（空）"]]),
        "cap": "行=月份、列=部门、值=收入：长表变宽表，「每个月各部门收入一览」。"},
    "melt": {
        "in": (["月份", "甲部", "乙部"], [["1月", "100", "80"], ["2月", "120", "95"]]),
        "out": (["月份", "部门", "收入"], [["1月", "甲部", "100"], ["1月", "乙部", "80"], ["2月", "甲部", "120"], ["2月", "乙部", "95"]]),
        "cap": "透视的逆操作：宽表变长表，列名变成一列值。"},
    "crosstab": {
        "in": (["部门", "拜访结果"], [["甲部", "成功"], ["甲部", "失败"], ["乙部", "成功"]]),
        "out": (["部门", "成功", "失败"], [["甲部", "1", "1"], ["乙部", "1", "0"]]),
        "cap": "和透视同一套四区配置，但值固定按「计数」——看两个维度的组合频次。"},
    "vlookup": {
        "in": (["本表·客户", "本表·收入"], [["A公司", "100"], ["B公司", "60"]]),
        "out": (["客户", "收入", "参考表·行业（带过来的）"], [["A公司", "100", "信息技术"], ["B公司", "60", "制造"]]),
        "cap": "画布里选中节点开 JOIN 抽屉：按「客户 = 客户编号」把参考表的列带过来（一对一时用）。"},
    "mapping": {
        "in": (["客户", "部门编码"], [["A公司", "Z01"], ["B公司", "Z03"]]),
        "out": (["客户", "部门编码", "部门名称（映射来的）"], [["A公司", "Z01", "甲部"], ["B公司", "Z03", "乙部"]]),
        "cap": "拿一张「编码→名称」字典表，把代码翻译成中文。"},
    "match_ref": {
        "in": (["客户", "（参考表名单）"], [["A公司", "…重点客户名单"], ["C公司", "…"]]),
        "out": (["客户", "是否在名单中"], [["A公司", "是"], ["C公司", "否"]]),
        "cap": "只回答「在不在参考表里」，不带回其它列——打标专用。"},
    "fuzzy_match": {
        "in": (["本列（有错字）"], [["华兴科技有现公司"], ["讯达科通"]]),
        "out": (["本列", "匹配到的参考列", "相似度"], [["华兴科技有现公司", "华兴科技有限公司", "0.93"], ["讯达科通", "讯达通信", "0.88"]]),
        "cap": "错字、多空格也能对上——按相似度给最像的候选，低于阈值留空。"},
    "group_concat": {
        "in": (["客户", "联系人"], [["A公司", "张三"], ["A公司", "李四"], ["B公司", "王五"]]),
        "out": (["客户", "联系人（拼接）"], [["A公司", "张三、李四"], ["B公司", "王五"]]),
        "cap": "一个客户多条记录 → 拼进一个格子里（分隔符可改）。"},
    "rule_engine": {
        "in": (["收入", "拜访次数"], [["150", "12"], ["40", "1"]]),
        "out": (["收入", "拜访次数", "客户等级（规则打的标）"], [["150", "12", "A"], ["40", "1", "C"]]),
        "cap": "每行一条「条件 => 结果」，从上往下第一条命中即生效。"},
    "ungroup_list": {
        "in": (["客户", "联系人列表"], [["A公司", "[张三, 李四]"]]),
        "out": (["客户", "联系人"], [["A公司", "张三"], ["A公司", "李四"]]),
        "cap": "一格里的列表摊成多行——「一户多联系人」统计前的关键一步。"},
    "one_to_many": {
        "in": (["客户", "负责产品"], [["A公司", "专线,云,物联"]]),
        "out": (["客户", "负责产品"], [["A公司", "专线"], ["A公司", "云"], ["A公司", "物联"]]),
        "cap": "按分隔符把一格拆成多行（explode）。"},
    "top_n_group": {
        "in": (["部门", "客户", "收入"], [["甲部", "A公司", "100"], ["甲部", "C公司", "85"], ["甲部", "D公司", "60"]]),
        "out": (["部门", "客户", "收入（部门内前 2）"], [["甲部", "A公司", "100"], ["甲部", "C公司", "85"]]),
        "cap": "每个分组内按排序列取前 N——「每部门 Top2 客户」。"},
    "quantile_cut": {
        "in": (["客户", "收入"], [["A", "150"], ["B", "60"], ["C", "20"]]),
        "out": (["客户", "收入", "档位（分箱）"], [["A", "150", "高"], ["B", "60", "中"], ["C", "20", "低"]]),
        "cap": "按分位点把数值切成档（自动算边界），输出新一列。"},
    "diff_tables": {
        "in": (["新版本（本表）"], [["A公司 收入100"], ["C公司 收入70"]]),
        "out": (["客户", "状态"], [["A公司", "两边都有"], ["C公司", "仅新版有（新增）"]]),
        "cap": "本表=新版、参考表=旧版：找出新增 / 掉标 / 数值变化的记录。"},
}


def method_card(key, meta, doc):
    name = meta.get("l") or key
    cat = meta.get("c", "")
    deep = doc.get("deep") or ""
    hot = " <span class='mh'>常用</span>" if meta.get("hot") else ""
    params = doc.get("params") or {}
    what = doc.get("what") or meta.get("d") or ""
    h = ('<details class="mcard" data-k="%s" data-c="%s" data-t="%s %s">'
         '<summary><b class="mn">%s</b><span class="mk">%s</span>%s'
         '<span class="mw">%s</span></summary>'
         % (esc(key), esc(cat), esc(name), esc(key), esc(name), esc(key), hot, esc(what)))
    body = ""
    fig = method_fig_html(key)               # IT-365 E4：复杂方法配「输入 → 输出」示意图
    if fig:
        body += fig
    if doc.get("when"):
        body += "<p class='mm'><b>什么时候用</b>：%s</p>" % esc(doc["when"])
    if meta.get("x"):
        body += "<p class='mm'><b>系统示例</b>：%s</p>" % esc(meta["x"])
    if params:
        prow = "".join("<tr><th>%s</th><td>%s</td></tr>" % (esc(k), esc(v)) for k, v in params.items())
        body += ('<div class="fld"><div class="fld-h">参数怎么填</div><table class="ft">%s</table></div>'
                 % prow)
    if doc.get("eg"):
        body += "<p class='mm'><b>举例</b>：<code>%s</code></p>" % esc(doc["eg"])
    if doc.get("tips"):
        body += "<p class='mm warn'><b>坑 / 须知</b>：%s</p>" % esc(doc["tips"])
    if deep:
        body += ('<div class="deep"><div class="fld-h">手把手配</div><p>%s</p></div>'
                 % esc(deep).replace("\n", "<br>"))
    if not body:
        body = '<p class="mm mut">（这条还没写细，用法见方法库简介：%s）</p>' % esc(meta.get("d", ""))
    return h + '<div class="mbody">%s</div></details>' % body


def viz_html(types, examples):
    order, groups = [], {}
    for t in types:
        groups.setdefault(t["grp"], []).append(t)
        if t["grp"] not in order:
            order.append(t["grp"])
    guide = {"对比": "看谁大谁小、几条之间的差别", "趋势": "看随时间怎么走",
             "占比": "看部分占整体的份额", "分布": "看疏密与异常值",
             "矩阵": "看两个维度交叉处的强弱", "流向": "看层级 / 流经关系"}
    h = ""
    for g in order:
        h += ('<div class="vgrp"><div class="vgrp-h">%s<span class="mut">%s</span></div>'
              % (esc(g), esc(guide.get(g, ""))))
        for t in groups[g]:
            h += ('<div class="vrow"><b>%s</b><span class="vk">%s</span><span class="vt">%s</span></div>'
                  % (esc(t["name"]), esc(t["id"]), esc(examples.get(t["id"], ""))))
        h += "</div>"
    return h


# ───────────────────── 整合页（重头戏，手工撰写） ─────────────────────
JOIN_DOC = """
<p class="lead">整合页是一块<b>画布</b>：一个方框（节点）代表一步处理，一条连线代表数据流向。
好处是「所见即所得」——你摆出来的这条链路就是数据的加工过程，中间任何一步的结果都能单独看、单独导出。</p>
<p class="lead">用过 KN 的话这里几乎是一一对应的：方框 = 节点，连线 = 流程连接，运行 = 执行。KN 里常用的那几个节点在这里也都有。</p>

<div class="fig">__SVG_CANVAS__<figcaption>一个节点长什么样：左边是输入口（df1 / df2…），右边是输出口，中间是这一步要做的事</figcaption></div>

<h3>四步做出第一条链路</h3>
<ol class="stp">
<li><b>放一张表进来</b>：从左栏「数据源」里拖（或点）某张表到画布；也可以先点「＋ 通用数据源」放个空节点，再用节点上的「＋ 选来源」挑表。<b>节点上的「⇄ 换源」随时能把这一步改指向另一张表</b>，下游连线和配置都会保留。</li>
<li><b>加处理</b>：点节点底部的「＋ 添加方法」挑要做的处理；也可以从左侧方法库把方法<b>直接拖到节点上</b>——拖上去的方法会变成节点里的一枚内联芯片。</li>
<li><b>连到下一个节点</b>：按住前一节点的<b>输出口</b>拖到下一个节点的<b>输入口</b>松手。方向永远是「输出 → 输入」。</li>
<li><b>点 ▶ 运行</b>：画布按依赖关系从上游到下游依次执行。跑完之后点节点就能浏览这一步的结果。</li>
</ol>

<h3>两种加方法的用法要分清</h3>
<div class="fld"><table class="ft">
<tr><th>内联芯片</th><td>方法直接挂在某个节点身上（像一串珠子），适合「按顺序一步步做」，节点数量少、画布干净。</td></tr>
<tr><th>独立节点</th><td>方法自成一个方框，上游可以是任意节点。适合「同一份结果要分给多个下游」或「这一步要单独看结果」。</td></tr>
</table></div>

<h3>界面上的状态怎么读（很重要）</h3>
<div class="fld"><table class="ft">
<tr><th>灰色</th><td>还没运行 / 还没配好，点节点先做配置</td></tr>
<tr><th>状态点转圈</th><td>正在算（大表可能要等一会儿）</td></tr>
<tr><th>绿点 + <span class="pill ok">已生成</span></th><td>这一步已经跑出产物表，可以浏览、可以连给下游</td></tr>
<tr><th><span class="pill warn">⟳ 上游已换源 · 产物待重跑</span></th><td>上游换了表，但这一步的产物还是按旧表算出来的 —— 点 ▶ 运行即可更新（不会自动重算，这是故意的：大表跑一次要不少时间）</td></tr>
<tr><th>红框 + 缺列提示</th><td>这一步配置里用到的列，在换源后的新表里没有了。运行会照常放行但会失败并报出缺哪个列，按提示改配置即可</td></tr>
<tr><th>标题右边的 ⎘ node_xx</th><td>这一步算出来的<b>产物表名</b>，在其它页面（可视化、拆分）可以直接用这个名字取数</td></tr>
</table></div>

<h3>几种典型链路</h3>

<h4>1）多张表纵向拼起来（结构相同、批次不同）</h4>
<p>最简单：在表节点的配置里填要合并的其它表名，读进来就是拼好的一张。
也可以搬出独立节点来做：纵向拼接（行数相加，按列名对齐）、横向并排（列数相加，按行对齐）。</p>

<h4>2）按键把两张表的信息并到一起（JOIN / VLOOKUP）</h4>
<div class="fig">__SVG_JOIN__<figcaption>主表保留全部行，关联表按连接键把列补过来</figcaption></div>
<p>主表从左边的 <b>main</b> 口进，其余每张关联表从各自的 <b>aux</b> 口进，一个 JOIN 可以挂多路关联。
<b>连接键两侧是按文本比对的</b>，所以 <code>001</code> 与 <code>1</code>、带空格的文本都对不上；
参考表的键列如果有重复，结果行数会被放大——用之前先确认唯一。</p>

<h4>3）透视 / 分组汇总</h4>
<div class="fig">__SVG_PIVOT__<figcaption>透视：把某一列的取值摊成顶部的多个列</figcaption></div>
<p>透视里 <b>index＝行</b>、<b>columns＝要摊开的列</b>、<b>values＝要算的值</b>（可以多列，每列单独选聚合方式）。
<b>值列是纯文本时别选求和 / 平均，会直接报错</b>，改选「计数」。</p>

<h4>4）Python 脚本：多张进、多张出</h4>
<div class="fig">__SVG_PY__<figcaption>Python 节点：左边有几个输入口，脚本里就有几个 dfN；return 几张，右边就有几个输出按钮</figcaption></div>
<p>脚本里按连线顺序拿到 <code>df1</code>、<code>df2</code>…（pandas 的 DataFrame），<b>它们就是传进来的参数</b>。
全站统一一种<b>标准写法</b>：脚本末尾用 <code>return</code> 把结果交出来 —— <b>返回几张，节点右侧就出现几个输出按钮</b>，每个按钮可以连到不同的下游。</p>
<pre class="cb"><code>明细 = df1.copy()
汇总 = df1.groupby('客户编号', as_index=False)['收入'].sum()
return 明细, 汇总</code></pre>
<ul class="bul">
<li><b>出 1 张</b>：<code>return df1</code>（改完列直接返回，例如 <code>df1['提成'] = df1['收入'] * 0.1</code> 之后再 <code>return df1</code>）。</li>
<li><b>出多张</b>：<code>return 表1, 表2</code> —— 用逗号并列即可，返回几张就有几个输出按钮。</li>
<li><b>方法式写法（等价）</b>：把整段脚本写成一个函数，<code>df1</code>、<code>df2</code> 就是它的参数，系统按输入表的个数调用它：
<pre class="cb"><code>def run(df1, df2):
    明细 = df1.merge(df2, on='客户编号', how='left')
    return 明细, 明细.groupby('客户编号', as_index=False)['收入'].sum()</code></pre>
返回值的个数要和输入表数对得上；对不上会明确告诉你「run 要几个参数、本节点接了几张表」。</li>
<li><b>每个返回值都必须是一张表</b>（DataFrame），否则会明确报错并指出是<b>第几个</b>输出不对 —— 不会静默少给你一张。</li>
<li><b>老写法仍然有效</b>：<code>result = …</code> 照样能跑；如果 <code>return</code> / <code>result</code> 一个都没写，则输出第一个输入表 <code>df1</code>（含你在脚本里就地改过的内容），并在运行结果里给一条提示。</li>
<li><b>怎么看每一张输出表</b>：节点跑过一次之后，<b>在画布上单击输出口的数字圈</b>（<code>①</code>、<code>②</code>…）就能在下方预览区单独看这一张；也可以选中节点，用预览区标题右边的 <b>「1 名称」/「2 名称」</b> 小按钮切换，当前那张会高亮。按住输出口拖动仍然是拉连线 —— <b>单击看数据、拖动接下游</b>，两个动作互不冲突。</li>
<li><b>想让「第 2 张」接着往下算</b>：直接<b>从那个输出口的数字圈上拖一条线</b>接到下一个节点就行 —— 连线会记住你拖的是第几路，下游拿到的就是那一张。画布上会给这条线标一个 <code>②</code> 小徽章，下游节点上也会写一行「<b>← 输出 2 · 汇总（2 行 × 2 列）</b>」，拖线时光标旁的气泡也会点名是哪张 —— 全程不用猜。</li>
<li><b>把方法加到「其中一张」上</b>：把左侧方法卡点到多输出的 Python 节点上时，系统会先问你「<b>作用在输出 1 还是输出 2</b>」（带表名与行×列），选完<b>自动在那一张后面接一个方法节点并连好线</b>，直接弹出配置面板填参数。（不建议把方法直接挂在 Python 节点本体上：脚本吐什么由 <code>return</code> 决定，挂在本体上的方法不参与计算。）</li>
</ul>
<p>节点头部会显示 <span class="pill ok">Py 已配置</span>。沙箱里不能读写文件、不能 import，
但可以直接调用系统口径 <code>an.职务分级</code> 这类能力，以及工具库里的脚本 <code>lib.xxx(df1, …)</code>。</p>

<h3>整合页常见问题</h3>
<div class="faq">
<div class="fld-h">点开看看</div>
<details class='q'><summary>明明配好了，为什么下面还是不动？</summary><div class='qa'>画布<b>不会自动重算</b>：改了上游（换源、改方法参数）之后，下游节点会显示「⟳ 待重跑」的提示条，这时点 ▶ 运行才会更新。这样设计是因为大表跑一次要几十秒，先让你看清要重算哪些，反而更省时间。</div></details>
<details class='q'><summary>换源之后，为什么下游还是旧数据？</summary><div class='qa'>同上。换源这一步本身是瞬间完成的（只改指向），但<b>下游已经算出来的产物还是按旧表算的</b>，必须重跑才会更新 —— 看节点上的「⟳ 待重跑」提示条，点一次 ▶ 运行。</div></details>
<details class='q'><summary>为什么有些方法的下拉里选不到我要的列？</summary><div class='qa'>一个节点能用的列来自它的上游。上游换了表、或者前面的方法把某列删了/改名了，后面就选不到。按上游到下游的顺序检查一遍列名变化即可。</div></details>
<details class='q'><summary>做好的链路能复用吗？</summary><div class='qa'>能。用画布工具栏的<b>工作流 ▾</b>保存 / 加载整套流程，或存成<b>模板</b>（模板只存配置不存数据）。下次换一批数据，接进来跑一遍就行。</div></details>
<details class='q'><summary>删掉节点之后，它算出来的表还在吗？</summary><div class='qa'>删节点时系统会回收没人引用的产物表（<code>node_</code> 开头的那些）。如果那张表已经在可视化 / 看板里用着，建议先到数据源页把它登记成正式表，避免引用断掉。</div></details>
<details class='q'><summary>方法库里找不到某个方法？</summary><div class='qa'>有些方法只对特定类型的数据可用（比如只有存在列表列时才用得上「列表展开」）；另一些需要上游先<b>跑出结果</b>（物化）之后才会出现在可选列表里。</div></details>
</div>

<h3 id="methods">方法库逐条说明（__N_METHODS__ 个）</h3>
<p>下面把整合页能用的方法一个一个摊开讲：点开卡片看<b>参数怎么填</b>、<b>填完得到什么</b>、<b>有什么坑</b>；
带「手把手配」的都是配置项多、最容易配错的方法（列表怎么拆、正则怎么选多列、透视怎么摆……）。</p>
<div class="mtools">
  <input id="mq" class="mq" type="search" placeholder="搜方法：中文名 / 英文名 / 用途都能搜" aria-label="搜索方法">
  <div class="ctabs">__TABS__</div>
</div>
__METHODS__
<div id="mEmpty" class="empty" style="display:none">没有匹配的方法 —— 换个词试试（也可以按上面的分类按钮浏览）</div>
"""


APPENDIX_EXTRA = """
<h3>画布常用快捷键</h3>
<div class="fld"><table class="ft">
<tr><th>Ctrl / Cmd + Z</th><td>撤销（画布有完整的操作历史）</td></tr>
<tr><th>Ctrl / Cmd + Shift + Z</th><td>重做</td></tr>
<tr><th>Delete / Backspace</th><td>删除选中的节点或连线</td></tr>
<tr><th>Ctrl / Cmd + A</th><td>全选节点（在输入框里打字时不生效，正常输入不受影响）</td></tr>
<tr><th>双击节点标题</th><td>给这个节点改个好认的名字</td></tr>
<tr><th>空格 + 拖动 / 滚轮</th><td>平移画布 / 缩放</td></tr>
</table></div>

<h3>出问题先查这三样</h3>
<ol class="stp">
<li><b>跑体检</b>：在项目目录下执行 <code>python 体检.py</code>，九段自检会把运行环境、数据文件是否损坏、缓存状态都过一遍。</li>
<li><b>清一次缓存再冷加载</b>：配置文件改完，要验证是否真的生效，<b>必须清缓存重新读</b>——读命中缓存时根本不会去碰源文件，只看界面是看不出问题的。</li>
<li><b>看右下角「📋 日志」胶囊</b>：接口报错、脚本异常都收在那里，失败会变红并显示未读数。</li>
</ol>
"""


TOC = [("overview", "先看这里", "三分钟搞清楚整个系统"),
       ("load", "1 数据源", "怎么把本地文件读进来"),
       ("join", "2 整合（画布）", "核心：加工数据 + 方法逐个讲"),
       ("analyze", "3 分析", "按口径出结论"),
       ("viz", "4 可视化", "图表怎么挑、怎么拖"),
       ("split", "5 拆分", "按列拆成多个文件"),
       ("tools", "6 工具", "脚本与口径"),
       ("update", "7 更新", "版本在哪看"),
       ("appendix", "附录", "快捷键 · 排错 · 文件在哪")]

# ─────────────── IT-413：四份配套文档并进对应章节（不再单列一组） ───────────────
# 上一版（IT-412）是「左侧目录多一组『配套文档』+ 正文末尾 4 个内嵌 iframe」。用起来还是别扭：
# 点进去看到的是**另一个网页**（自带页头、侧栏目录、另一套配色），像把 4 份文档塞进抽屉。
# 这一版把它们**独有**的内容用本页的排版直接并进对应章节，第 8 页从此只有一份文档。
#
# 取舍原则：**与已有章节重复的一律不搬**（同一页里不重复两遍），过期/开发者向的也不搬。
#   · 先看这里      ← 《使用说明书》：三分钟上手 / 界面结构（顶栏 8 个入口）/ Excel 批量工具 /
#                     任务场景引导 18 个场景
#                     去掉：§2 方法库 94 个（与「2 整合」逐条卡片重复）、§3 可视化全量图型
#                     （与「4 可视化」重复）、附录 A~E（启动 / 快捷键 / 常见问题 / 文件位置
#                     与本章「附录」重复，E 是开发者向的「文档怎么更新」）
#   · 1 数据源      ← 《口径手册》全文（配置驱动：改口径要重跑 生成口径手册.py）
#   · 2 整合（画布） ← 《节点续算图文手册》正文（表 → 节点 → 新表 → 继续加方法）
#   · 4 可视化      ← 《可视化使用说明书》四~十三节（标记卡六位 / 工具条 / 智能推荐 / 图表库 /
#                     筛选 / 看板拼装 / 导出 / 常见问题 / 图型↔数值列 / 全部实拍样例）
#                     去掉：§一 三分钟上手、§二 界面导览、§三 图型速查（本章已有速查），
#                     以及文末「数据源向导 / 口径包 / 派生分析默认关闭」（属于先看这里与数据源章）
#
# ⚠ 这些 keep 是**子串匹配**：源文档的小节标题一改，doc_md.pick() 会因为「一节都没挑到」直接报错
#   —— 不会静默出个空章节。加标题时同步加在这里。
MERGE = [
    dict(key="ch_start", src="使用说明书.md", gen="生成使用说明书.py", icon="📘",
         name="《使用说明书》", keep=["三分钟上手", "界面结构", "Excel 批量工具", "场景 "],
         note="只并进来别处没有的内容 —— 与「2 整合」重复的方法清单、与「4 可视化」重复的图型速查表已去掉"),
    dict(key="ch_caliber", src="口径手册.md", gen="生成口径手册.py", icon="🧭",
         name="《口径手册》", keep=None,
         note="系统当前在用的口径清单（配置驱动，改口径重跑生成脚本）"),
    dict(key="ch_manual", src="docs/节点续算图文手册.html", gen=None, icon="📐",
         name="《节点续算图文手册》", keep=None,
         note="一张表经过节点（如透视）产出新表之后，怎么在那张新表上继续加方法"),
    dict(key="ch_vizdoc", src="可视化使用说明书.md", gen="生成可视化手册.py", icon="📊",
         name="《可视化使用说明书》", keep=["四、标记卡", "五、工具条", "六、智能推荐", "七、图表库",
                                          "八、筛选", "九、看板拼装", "十、导出", "十一、常见问题",
                                          "十二、附", "十三、附"],
         note="只并进来别处没有的内容 —— 三分钟上手 / 三栏导览 / 图型速查本章已有一份"),
]

# 手册取正文时要去掉的行（自动生成的戳、出处说明那类）
_MERGE_DROP_LINES = ("生成时间", "本手册由")


def _merge_bar(m):
    """每个并入章节顶部的一条小字提示 —— 说清「这段是哪来的、怎么同步」。"""
    hint = ("内容源 <code>%s</code> · 改完跑 <code>python %s</code>" % (m["src"], m["gen"])
            if m["gen"] else "内容源 <code>%s</code>（随包发布）" % m["src"])
    return ('<div class="mrg"><b>%s 并入%s</b><span>%s</span><small>%s</small></div>'
            % (m["icon"], m["name"], m["note"], hint))


def frag_md(m):
    """从一份 .md 里挑出要的小节，渲染成本页排版（frag 档）。"""
    p = os.path.join(ROOT, m["src"])
    md = _read_or_fail(p, "这份文档是本节的内容源，丢了本节就是空的 —— 先把它补回来。")
    picked = doc_md.pick(md, keep=m["keep"], drop_lines=_MERGE_DROP_LINES)
    html, _ = doc_md.render(picked, profile="frag")
    return _merge_bar(m) + "\n" + html


# ── 节点续算手册是手写的 HTML，不是 md：抽正文 + 把它的样式「作用域化」再嵌 ──
# 它自带的样式里有 :root / body / th,td / code / table 这类**全局**选择器，直接拼进来会
# 污染整页（而且它在 :root 之后，会盖掉本页的 --ink/--line/--card）。所以做三件事：
#   ① 类名统一加 mt- 前缀（躲开 .tip / .card / .note 这些和本页重名的）
#   ② 自定义属性（--cmcc / --ink / --line …）也加前缀 —— 否则 .mtw 上重定义一次，
#      作用域内的本页规则会跟着换色（内向污染，比外向更难看）
#   ③ 图片路径改成绝对路由（/manual_imgs/…），免得相对路径在不同挂载点下失联
_CLS_RE = re.compile(r'\.([a-zA-Z][\w-]*)')
_VAR_RE = re.compile(r'--([a-zA-Z][\w-]*)')


def _pfx_css(css, p="mt-"):
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    css = _VAR_RE.sub(lambda m: "--%s%s" % (p, m.group(1)), css)
    return _CLS_RE.sub(lambda m: "." + p + m.group(1), css)


def _pfx_attrs(html):
    return re.sub(r'class="([^"]*)"',
                  lambda m: 'class="%s"' % " ".join("mt-" + t for t in m.group(1).split() if t),
                  html)


def _scope_css(css, scope=".mtw"):
    """给一小段 CSS 的每条选择器加作用域前缀（@media 递归，@keyframes 原样保留）。"""
    blocks, depth, buf = [], 0, ""
    for ch in css:
        buf += ch
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                blocks.append(buf)
                buf = ""
    out = []
    for blk in blocks:
        head, _, body = blk.partition("{")
        head, body = head.strip(), body.rstrip("}").strip()
        if head.startswith("@media"):
            out.append("%s{%s}" % (head, _scope_css(body, scope)))
        elif head.startswith("@"):
            out.append(blk.strip())
        else:
            sels = []
            for s in head.split(","):
                s = s.strip()
                if not s:
                    continue
                if s in (":root", "body", "html"):
                    sels.append(scope)
                elif s == "*":
                    sels.append(scope + " *")
                else:
                    sels.append(scope + " " + s)
            out.append("%s{%s}" % (",".join(sels), body))
    return "".join(out)


def frag_manual(m):
    raw = _read_or_fail(os.path.join(ROOT, m["src"]),
                        "这份手册在 docs/ 下、随包发布，丢了本节就是空的。")
    ms = re.search(r'<style>(.*?)</style>', raw, re.S)
    mw = re.search(r'<div class="wrap">(.*)</div>\s*</body>', raw, re.S)
    if not (ms and mw):
        sys.exit("✗ %s 的结构变了（找不到 <style> 或 <div class=\"wrap\">）"
                 " → 改 生成使用说明.py 的 frag_manual()" % m["src"])
    body = mw.group(1)
    body = re.sub(r'<header>.*?</header>', '', body, flags=re.S)            # 页头：本章自己有一条
    body = re.sub(r'<div class="foot">.*?</div>', '', body, flags=re.S)     # 出处说明：开发者向
    body = body.replace('src="manual_imgs/', 'src="/manual_imgs/')
    # 正文里内嵌的 <style>（SVG 那一段）同样要加前缀 + 作用域
    body = re.sub(r'<style>(.*?)</style>',
                  lambda mm: '<style>%s</style>' % _scope_css(_pfx_css(mm.group(1))),
                  body, flags=re.S)
    body = _pfx_attrs(body)
    return (_merge_bar(m) + '\n<div class="mtw">\n<style>%s</style>\n%s\n</div>'
            % (_scope_css(_pfx_css(ms.group(1))), body))


def build_merges():
    """产出 4 个章节片段 + 各自的字数，返回 (dict, 报告行列表)。"""
    frags, report = {}, []
    for m in MERGE:
        frags[m["key"]] = frag_manual(m) if m["src"].endswith(".html") else frag_md(m)
        report.append("  %-12s ← %-24s %6d 字" % (m["key"], m["src"], len(frags[m["key"]])))
    # 《口径手册.md》是「配置驱动」的产物：比 configs/ 旧就提醒一句（不拦）
    cal = os.path.join(ROOT, "口径手册.md")
    if os.path.exists(cal):
        if os.path.getmtime(cal) < max([os.path.getmtime(os.path.join(ROOT, "configs", f))
                                        for f in ("config.json", "datasource.json")
                                        if os.path.exists(os.path.join(ROOT, "configs", f))] or [0]):
            report.append("  ⚠ 口径手册.md 比 configs/ 旧 —— 先跑 python 生成口径手册.py 再重跑本脚本")
    return frags, report


# ─────────────────────────── 主流程 ───────────────────────────
def build():
    js = read_text(os.path.join(ROOT, "static", "app.js"))
    methods = parse_methods(js)
    methods.update(parse_flow_methods(js))      # IT-289 流程控制三件套（循环开始/结束/断点）
    if not methods:
        sys.exit("没抽到方法清单 —— 检查 static/app.js 里的 S_METHODS 还在不在")
    cats = parse_cats(js)
    cat_color = parse_cat_color(js)
    viz_types, viz_ex = parse_viz(js)
    ver = parse_ver(js)
    mdocs = load_json(METHOD_JSON)
    moddocs = load_json(MODULE_JSON)

    covered = [k for k in mdocs if k in methods]
    missing = [k for k in methods if k not in mdocs]

    toc_html = "".join(
        '<a href="#%s" class="ti" data-t="%s"><i></i><b>%s</b><small>%s</small></a>'
        % (k, k, esc(t), esc(s)) for k, t, s in TOC)

    # IT-413：四份配套文档的独有内容并进对应章节（见文件上方 MERGE 的说明）
    frags, _rep = build_merges()

    # 方法卡片按分类归堆
    cards_by_cat = {}
    for k, meta in methods.items():
        cards_by_cat.setdefault(meta.get("c") or "其它", []).append(
            method_card(k, meta, mdocs.get(k, {})))
    cat_order = [c for c in cats if c in cards_by_cat] + \
                [c for c in cards_by_cat if c not in cats]

    cat_html = ""
    for c in cat_order:
        items = cards_by_cat[c]
        col = cat_color.get(c, "#6b7280")
        cat_html += ('<div class="csec" data-c="%s"><div class="csec-h"><span class="cdot" '
                     'style="background:%s"></span><b>%s</b><small>%d 个方法</small></div>%s</div>'
                     % (esc(c), col, esc(c), len(items), "".join(items)))

    tabs = ('<button type="button" class="ctab on" data-c="all">全部 <small>%d</small></button>'
            % len(methods))
    tabs += "".join('<button type="button" class="ctab" data-c="%s">%s</button>'
                    % (esc(c), esc(c)) for c in cat_order)

    load_mod = moddocs.get("load", {})
    data_mod = moddocs.get("data", {})

    ch_load = (mod_html(load_mod)
               + '<div class="fig">%s<figcaption>一张表从「躺在文件夹里」到「能被后面所有页面使用」'
                 '，中间经过这几步</figcaption></div>' % svg_load_chain()
               + '<h3>顺带：怎么查看已经读进来的表</h3>' + mod_html(data_mod)
               + frags["ch_caliber"])          # IT-413：《口径手册》并进本章

    ch_join = (JOIN_DOC
               .replace("__SVG_CANVAS__", svg_canvas_node())
               .replace("__SVG_JOIN__", svg_join())
               .replace("__SVG_PIVOT__", svg_pivot())
               .replace("__SVG_PY__", svg_py_multi())
               .replace("__N_METHODS__", str(len(methods)))
               .replace("__TABS__", tabs)
               .replace("__METHODS__", cat_html)
               + frags["ch_manual"])           # IT-413：《节点续算图文手册》并进本章

    html = TEMPLATE % {
        "ver": esc(ver),
        "toc": toc_html,
        "ch_start": frags["ch_start"],         # IT-413：《使用说明书》并进「先看这里」
        "n_methods": len(methods),
        "n_covered": len(covered),
        "n_missing": ", ".join(missing) if missing else "无",
        "n_viz": len(viz_types),
        "ch_load": ch_load,
        "ch_join": ch_join,
        "ch_analyze": mod_html(moddocs.get("analyze", {})),
        "ch_viz": viz_html(viz_types, viz_ex) + frags["ch_vizdoc"],   # IT-413：《可视化使用说明书》并进本章
        "ch_split": mod_html(moddocs.get("split", {})),
        "ch_tools": mod_html(moddocs.get("tools", {})),
        "ch_update": mod_html(moddocs.get("update", {})),
        "ch_appendix": mod_html(moddocs.get("appendix", {})) + APPENDIX_EXTRA,
        "svg_overview": svg_overview(),
        "svg_viz": svg_viz_slots(len(viz_types)),
    }

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with io.open(OUT, "w", encoding="utf-8") as f:
        f.write(html)
    # IT-413 自查：本页只该有一个 <style>（在 head 里），且必须在 <body> 之前闭合。
    # 踩过一次：新样式插错位置把 </style> 提前写出来，后面整段 CSS 就变成**页面正文**，
    # 一打开是满屏 `@media` `.mfig{…}` —— 这行断言专门拦这个。
    _head = html.split("<body>")[0]
    if _head.count("<style") != 1 or _head.count("</style>") != 1:
        sys.exit("✗ 生成的 HTML 结构不对：head 里 <style>/</style> 不是各一个"
                 "（新样式插错位置了？检查 doc_tpl.py 的 <style> 区块）")
    size_kb = os.path.getsize(OUT) / 1024.0
    print("已生成 %s（%.0f KB）" % (OUT, size_kb))
    print("  方法 %d 个 · 逐条详写 %d 个 · 没写的：%s" % (len(methods), len(covered), None or (", ".join(missing) if missing else "无")))
    print("  并入的四份文档：")
    for _line in _rep:
        print(_line)
    print("  图表 %d 种 · 版本 %s" % (len(viz_types), ver))
    if missing:
        print("  ⚠ 这些方法缺文档语料：%s" % ", ".join(missing))
    return 0


# ─────────────────────────── 页面模板 ───────────────────────────
try:
    from doc_tpl import TEMPLATE  # noqa: F401  （模板在同目录 doc_tpl.py 里，便于单独维护）
except ImportError:  # pragma: no cover
    TEMPLATE = r"""__TPL__"""


if __name__ == "__main__":
    sys.exit(build())
