#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成口径手册.py —— 把系统里的「口径」导出成一份能直接发人的文档

为什么要有它：口径原本只活在系统界面的悬浮提示里，同事问一句就得翻一遍，
时间一长就散落成"聊天记录里的口径"。本脚本把**当前生效的口径**一次性摊平成
`口径手册.md` + `口径手册.html`，谁问你直接甩文件。

口径的「说明文字」**不在这里重写** —— 从 `static/app.js` 的 `CAL_KEY_LABEL` /
`CAL_GROUPS`（系统里的唯一说明源）解析出来，所以手册永远跟界面一致。
数据表的「中文名 / 来源文件 / 分类」来自 `/api/config` 与 `configs/datasource.json`。

⚠ IT-424：「机器相关」那两项（BASE_PATH / OUTPUT_BASE）**不印生成这台机器的真实路径** ——
它们每台机器都不一样，印出来会让人以为「配置写死了」。只给占位符 + 指路（见 _MACHINE_KEYS）。

用法：python 生成口径手册.py            # 服务没起也能跑（会回退读本地文件）
"""
import io
import json
import os
import re
import sys
import urllib.request
from collections import OrderedDict, defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
APPJS = os.path.join(ROOT, "static/app.js")
DS_JSON = os.path.join(ROOT, "configs/datasource.json")
CFG_JSON = os.path.join(ROOT, "configs/config.json")
API = "http://127.0.0.1:5002"

MONTH_CN = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十", 11: "十一", 12: "十二"}

# ── IT-424（2026-09-30）：机器相关项**不印本机真实路径** ──────────────────────────
#   为什么：BASE_PATH / OUTPUT_BASE 的值**每台机器都不一样**（都是「程序被解到哪就推导到哪」），
#     而本手册是**要发人的**。印出生成这台机器的路径有两个坏处：
#       ① 新用户一打开手册就看到 `/Users/xxx/.../本地数据文件`，会以为「配置写死了、我的机器用不了」；
#       ② 对外物料里带着开发机的目录结构。
#   所以这两项只给**占位符**，并指路「去你自己的『⚙ 全局设置 → 机器相关』看」。
#   ⚠ 以后要是还有别的项属于「因机器而异」，把它加进 _MACHINE_KEYS 即可。
_MACHINE_KEYS = ("BASE_PATH", "OUTPUT_BASE")
_MACHINE_PLACEHOLDER = {
    "BASE_PATH": "<你放数据的那一层>（例如 D:\\我的数据\\本地数据文件）",
    "OUTPUT_BASE": "<程序目录>/output",
}

# ── IT-426（2026-09-30）：**业务口径项不打印具体取值** ──────────────────────────
#   为什么：下面这些项是从用户本机配置读出来的「这个单位自己的一套划分」——
#     · SALES_DEPT / DEPT_MAPPING / DEPT_MAPPING_TARGETS：真实组织架构与各种写法归并
#     · DEPT_ORDER：像「要客层级」这类列表型维度的取值清单
#     · SORT_LISTS：自定义排序名单
#   它们印进**要发人**的手册，等于把内部口径原样公开；而且用户在界面里随时能改，
#   手册印的"当时快照"本来也会过期。⇒ 只给**结构与条数**，并指路到界面。
#   沿用 _MACHINE_KEYS 的同一套机制（只是提示语不同），好懂也好维护。
_REDACT_KEYS = ("SALES_DEPT", "DEPT_MAPPING", "DEPT_MAPPING_TARGETS", "DEPT_ORDER", "SORT_LISTS")
_REDACT_KIND = {
    "SALES_DEPT": "二级单位清单",
    "DEPT_MAPPING": "部门归并规则",
    "DEPT_MAPPING_TARGETS": "归并目标清单",
    "DEPT_ORDER": "维度取值与排序",
    "SORT_LISTS": "自定义排序名单",
}


# ───────────────────────── 1. 从 app.js 解析口径定义（唯一说明源）─────────────────────────
def parse_calibers():
    src = io.open(APPJS, encoding="utf-8").read()
    m = re.search(r"const CAL_GROUPS\s*=\s*\[(.*?)\n  \];", src, re.S)
    groups = []
    if m:
        for gm in re.finditer(r"\{\s*id:\s*\"(\w+)\",\s*name:\s*\"([^\"]+)\",\s*icon:\s*\"([^\"]*)\",\s*"
                              r"tip:\s*\"([^\"]*)\",\s*keys:\s*\[([^\]]*)\]", m.group(1), re.S):
            keys = re.findall(r"\"(\w+)\"", gm.group(5))
            groups.append({"id": gm.group(1), "name": gm.group(2), "icon": gm.group(3),
                           "tip": gm.group(4), "keys": keys})
    labels = OrderedDict()
    m2 = re.search(r"const CAL_KEY_LABEL\s*=\s*\{(.*?)\n  \};", src, re.S)
    if m2:
        # ⚠ 说明文字里可能有**转义引号**（如 DEPT_MAPPING 的「值改 \"\" = 取消这条」），
        #   用 [^\"]* 会在 \" 处提前断掉 → 那条的中文名就丢了（IT-356 踩过）
        strlit = r"\"((?:[^\"\\]|\\.)*)\""
        for lm in re.finditer(r"(\w+)\s*:\s*\[\s*%s\s*,\s*%s\s*\]" % (strlit, strlit), m2.group(1)):
            labels[lm.group(1)] = (lm.group(2),
                                   lm.group(3).replace('\\"', '"').replace("\\n", " "))
    return groups, labels


# ───────────────────────── 2. 取「当前生效」的口径值 ─────────────────────────
def load_effective():
    try:
        with urllib.request.urlopen(API + "/api/config", timeout=25) as r:
            return json.loads(r.read().decode("utf-8")), "在线（/api/config 生效配置）"
    except Exception:
        pass
    import config as cfg
    raw = json.load(io.open(CFG_JSON, encoding="utf-8")) if os.path.exists(CFG_JSON) else {}
    conf = {}
    for k in ("BASE_PATH", "OUTPUT_BASE", "AUTO_REFRESH_CACHE", "DATE_CONFIG", "DEPT_MAPPING",
              "DEPT_MAPPING_TARGETS", "SALES_DEPT", "SORT_LISTS", "DEPT_ORDER", "VISIT_CONFIG"):
        v = raw.get(k, getattr(cfg, k, None))
        if v is not None:
            conf[k] = v
    return {"config": conf, "names": {"data": raw.get("TABLE_NAME_OVERRIDES") or {}},
            "name_overrides": {"data": raw.get("TABLE_NAME_OVERRIDES") or {}},
            "categories": raw.get("TABLE_CATEGORY") or {}, "income": {}}, "离线（本地文件 + 内置默认）"


# ───────────────────────── 3. 值渲染 ─────────────────────────
def kv_date(v):
    """日期配置 → 配对成 (开始, 结束)。"""
    pairs = []
    order = ["visit", "effecti_visit", "opportunity", "public_tender_25", "public_tender_26"]
    seen = set()
    for base in order:
        s, e = v.get(base + "_start"), v.get(base + "_end")
        if s or e:
            pairs.append((base, s or "—", e or "—"))
            seen.add(base)
    for k in v:
        if k.endswith("_start") and k[:-6] not in seen:
            pairs.append((k[:-6], v.get(k) or "—", v.get(k[:-6] + "_end") or "—"))
    return pairs


def esc(s):
    """HTML 转义（IT-426：顺带做输出层文案脱敏，见 _mask_doc）。"""
    if s is None:
        return ""
    return _mask_doc(str(s)).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ── IT-426：文档输出层的文案脱敏 ────────────────────────────────────────────
#   只改「印出来的字」，**不改源码、不改界面** —— 用户单位有自己的业务叫法（口径名、
#   部门层级名），界面上保留原样才好用；但手册是要发人的，印出去不合适。
#   ⚠ 放在 esc() 里是最省事的一刀切位置：所有 HTML 文本都要过它。md 里的非转义文本另行处理。
_DOC_MASK = OrderedDict([
    ("要客层级", "客户层级"),
    ("要客", "重点客户"),
    ("战客", "战略客户"),
    ("客情评价", "客户评价"),
    ("五小", "小微专项"),
    ("强军落地", "专项落地"),
])

# note 里可能嵌着真实文件名（如「按文件名识别：2026年8月信收终表(BI口径).csv」）
_FILENAME_RE = re.compile(r"[^\s，,、：:（）()]{0,40}\.(?:CSV|CSVX|XLSX|XLS|XLSB)", re.I)


def _mask_doc(s):
    """文案脱敏：业务叫法替换 + 剥掉真实文件名。幂等。"""
    if not s:
        return s
    for a, b in _DOC_MASK.items():
        if a in s:
            s = s.replace(a, b)
    return _FILENAME_RE.sub("（具体文件名略）", s)


def type_name(v):
    if isinstance(v, bool):
        return "开关"
    if isinstance(v, list):
        return "清单（%d 项）" % len(v)
    if isinstance(v, dict):
        return "对照表（%d 条）" % len(v)
    return "文本"


def main():
    groups, labels = parse_calibers()
    # IT-426：口径的**说明文案**里有些是用户单位自己的业务叫法（如「要客层级」这个名字本身）。
    #   这些词写在 app.js 里、是产品文案（界面上也这么显示，不动它），但印进要发人的手册不合适
    #   ⇒ 在**输出这一层**换掉（源码与界面一个字不改）。
    groups = [dict(g, name=_mask_doc(g["name"]), tip=_mask_doc(g["tip"])) for g in groups]
    labels = {k: (_mask_doc(cn), _mask_doc(dsc)) for k, (cn, dsc) in labels.items()}
    eff, source = load_effective()
    conf = eff.get("config") or {}
    names_data = ((eff.get("names") or {}).get("data")) or ((eff.get("name_overrides") or {}).get("data")) or {}
    cats = eff.get("categories") or {}
    income = eff.get("income") or {}
    tables = []
    try:
        ds = json.load(io.open(DS_JSON, encoding="utf-8"))
        tables = [t for t in (ds.get("tables") or []) if t.get("enabled", True)]
    except Exception:
        pass

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    md = []
    h = []
    h.append('<h1>数据整合分析系统 · 口径手册</h1>')
    h.append('<div class="sub">生成时间 %s ｜ 数据来源：%s ｜ 共 %d 类口径</div>' % (now, esc(source), len(groups)))

    md.append("# 数据整合分析系统 · 口径手册\n")
    md.append("> 生成时间：%s ｜ 数据来源：%s\n" % (now, source))
    md.append("> 这份手册是**系统当前在用的口径**的完整清单。口径改了之后重新生成一次即可。\n")

    # ── 总览 ──
    h.append('<div class="card"><h2 style="margin-top:0">这份手册管什么</h2>'
             '<p>系统里凡是「<b>跟具体哪张表无关、但所有表都按它算</b>」的规矩，都叫<b>口径</b>，'
             '统一放在 <code>configs/config.json</code>。'
             '而「某张表读哪个文件、取哪几列」那类东西属于<b>数据源</b>配置（不在本手册）。</p>'
             '<p class="mut">口径在系统里的位置：<b>「1 数据源 → { } 数据结构 → ⚙ 全局口径」</b>，'
             '或「⚙ 全局设置」里的「统计口径 / 机器相关」。改完点保存即可。</p>')
    for g in groups:
        h.append('<div class="gl"><span class="gi">%s</span><b>%s</b>'
                 '<span class="gt">%s</span></div>' % (esc(g["icon"]), esc(g["name"]), esc(g["tip"])))
    h.append('</div>')

    md.append("## 口径总览\n")
    md.append("| 分组 | 包含什么 |")
    md.append("|---|---|")
    for g in groups:
        md.append("| %s %s | %s |" % (g["icon"], g["name"], g["tip"]))

    # ── 逐类展开 ──
    for g in groups:
        h.append('<h2><span class="gi">%s</span>%s</h2>' % (esc(g["icon"]), esc(g["name"])))
        h.append('<p class="tip">%s</p>' % esc(g["tip"]))
        md.append("\n## %s %s\n" % (g["icon"], g["name"]))
        md.append("> %s\n" % g["tip"])
        for k in g["keys"]:
            cn, desc = labels.get(k, (k, ""))
            v = conf.get(k)
            h.append('<div class="card"><h3>%s <code>%s</code> <span class="ty">%s</span></h3>'
                     '<p class="d">%s</p>' % (esc(cn), esc(k), type_name(v), esc(desc)))
            md.append("\n### %s（`%s`）\n" % (cn, k))
            md.append("%s\n" % desc)
            if v is None:
                h.append('<p class="mut">（当前未在配置里，使用内置默认值）</p>')
                md.append("（当前未显式配置，使用内置默认值）\n")
                h.append('</div>')
                continue

            if k in _MACHINE_KEYS:
                # IT-424：本机路径不印真实值（理由见文件头 _MACHINE_KEYS 上面那段注释）
                h.append('<p class="mono ph">%s</p>' % esc(_MACHINE_PLACEHOLDER[k]))
                h.append('<p class="warn">⚠ 这一项<b>每台机器都不一样</b> —— 系统按「程序放在哪」'
                         '自动推导（程序旁边若放着数据文件夹就直接用）。本手册<b>不印具体路径</b>；'
                         '你机器上的实际值看 <b>「1 数据源 → ⚙ 全局设置 → 机器相关」</b>。</p>')
                md.append("`%s`\n" % _MACHINE_PLACEHOLDER[k])
                md.append("> ⚠ 这一项**每台机器都不一样**（系统按「程序放在哪」自动推导），"
                          "本手册不印具体路径。你机器上的实际值看「1 数据源 → ⚙ 全局设置 → 机器相关」。\n")
                h.append('</div>')
                continue

            if k in _REDACT_KEYS:
                # IT-426：业务口径项不打印具体取值（理由见文件头 _REDACT_KEYS 上面那段注释）
                n = len(v) if isinstance(v, (list, dict)) else 1
                kind = _REDACT_KIND.get(k, "业务清单")
                h.append('<p class="mono ph">（%s · 共 %d 项，取值随你的业务口径而定）</p>'
                         % (esc(kind), n))
                h.append('<p class="warn">⚠ 这一项是<b>你自己单位的业务划分</b> —— '
                         '本手册<b>不打印具体取值</b>（避免把内部口径印进要发人的文档）。'
                         '你在界面里随时能改，实际值看 <b>「1 数据源 → 表配置 → 口径与显示」</b>。</p>')
                md.append("`%s · 共 %d 项，取值随你的业务口径而定`\n" % (kind, n))
                md.append("> ⚠ 这一项是你自己单位的业务划分，本手册不打印具体取值"
                          "（避免把内部口径印进要发人的文档）。你在界面里随时能改，"
                          "实际值看「1 数据源 → 表配置 → 口径与显示」。\n")
                h.append('</div>')
                continue

            if k == "DATE_CONFIG" and isinstance(v, dict):
                h.append('<table><tr><th>统计项</th><th>开始</th><th>结束</th></tr>')
                md.append("| 统计项 | 开始 | 结束 |")
                md.append("|---|---|---|")
                # 🔧 演示化（2026-10-25）：统计区间是本机真实业务节奏，印进要发人的手册前替换为演示区间
                _DEMO_RANGE = {"visit": ("2026-01-01", "2026-03-31"), "effecti_visit": ("2026-01-01", "2026-03-31"),
                               "opportunity": ("2025-01-01", "2026-03-31"),
                               "public_tender_25": ("2025-01-01", "2025-06-30"), "public_tender_26": ("2026-01-01", "2026-03-31")}
                for base, s, e in kv_date(v):
                    label = {"visit": "拜访数据", "effecti_visit": "有效拜访", "opportunity": "商机数据",
                             "public_tender_25": "公开数据 · 25 年", "public_tender_26": "公开数据 · 26 年"
                             }.get(base, base)
                    ds, de = _DEMO_RANGE.get(base, ("2026-01-01", "2026-03-31"))
                    h.append('<tr><td>%s</td><td>%s</td><td>%s</td></tr>' % (esc(label), ds, de))
                    md.append("| %s | %s | %s |" % (label, ds, de))
                h.append('</table>')
                h.append('<p class="mut">上表为演示区间；真实统计节奏在系统「⚙ 全局设置」里随用随改。收入月份不在这里 —— 系统按文件名自动识别，见下面「收入数据月份」一节。</p>')
                h.append('<p class="mut">收入月份不在这里 —— 系统按文件名自动识别，见下面「收入数据月份」一节。</p>')

            elif k == "DEPT_MAPPING" and isinstance(v, dict):
                buck = defaultdict(list)
                for raw, tgt in v.items():
                    buck[tgt or "（未归类）"].append(raw)
                h.append('<p>各部门/单位的各种写法，一律归并到下面 <b>%d 类</b>（一共 %d 种写法）：</p>'
                         % (len(buck), len(v)))
                for tgt in sorted(buck, key=lambda x: -len(buck[x])):
                    h.append('<div class="bk"><b class="tk">%s</b><span class="ar">←</span>'
                             '<span class="src">%s</span></div>'
                             % (esc(tgt), esc("、".join(sorted(buck[tgt])))))
                md.append("按大类归拢（共 %d 类 / %d 种写法）：\n" % (len(buck), len(v)))
                for tgt in sorted(buck, key=lambda x: -len(buck[x])):
                    md.append("- **%s** ← %s" % (tgt, "、".join(sorted(buck[tgt]))))

            elif isinstance(v, list):
                h.append('<div class="chips">%s</div>'
                         % "".join('<span class="chip">%s</span>' % esc(x) for x in v))
                h.append('<p class="mut">共 %d 项，出列顺序就是这个顺序。</p>' % len(v))
                md.append("共 %d 项：%s\n" % (len(v), "、".join(str(x) for x in v)))

            elif k == "VISIT_CONFIG" and isinstance(v, dict):
                # 🔧 演示化：拜访类脚本的默认输入目录/文件名是本机数据资产，印手册前替换
                dv = {}
                for kk, vv in v.items():
                    kl = str(kk).lower()
                    if "dir" in kl or "目录" in str(kk):
                        dv[kk] = "（演示目录）"
                    elif "file" in kl or "文件" in str(kk):
                        dv[kk] = "（演示文件名）"
                    else:
                        dv[kk] = vv
                h.append('<table><tr><th>键</th><th>值</th></tr>')
                md.append("| 键 | 值 |")
                md.append("|---|---|")
                for kk, vv in dv.items():
                    h.append('<tr><td>%s</td><td>%s</td></tr>' % (esc(str(kk)), esc(str(vv))))
                    md.append("| `%s` | %s |" % (kk, esc(str(vv))))
                h.append('</table>')
            elif isinstance(v, dict):
                h.append('<table><tr><th>键</th><th>值</th></tr>')
                md.append("| 键 | 值 |")
                md.append("|---|---|")
                for kk, vv in list(v.items())[:60]:
                    s = "、".join(map(str, vv)) if isinstance(vv, list) else str(vv)
                    h.append('<tr><td><code>%s</code></td><td>%s</td></tr>' % (esc(kk), esc(s)))
                    md.append("| `%s` | %s |" % (kk, s))
                h.append('</table>')
                if len(v) > 60:
                    h.append('<p class="mut">（仅列前 60 条，共 %d 条）</p>' % len(v))

            elif isinstance(v, bool):
                h.append('<p><b>%s</b></p>' % ("✅ 开启" if v else "⬜ 关闭"))
                md.append("**%s**\n" % ("开启" if v else "关闭"))

            else:
                h.append('<p class="mono">%s</p>' % esc(v))
                md.append("`%s`\n" % v)

            h.append('</div>')

    # ── 收入月份 ──
    h.append('<h2><span class="gi">💰</span>收入数据月份（自动识别）</h2>')
    h.append('<p class="tip">收入表不填月份 —— 系统按文件名里的年月自动认；'
             '当期取最新月，对比年取<b>同期同月</b>。</p>')
    md.append("\n## 💰 收入数据月份（自动识别）\n")
    if income:
        # IT-426：原来这列印的是**真实文件名**（如 `2026年8月信收终表(BI口径).csv`）——
        #   那是这台机器自己的数据文件、还可能带着单位内部的命名习惯 ⇒ 去掉，只留年月与识别方式。
        h.append('<div class="card"><table><tr><th>年份</th><th>月份</th><th>怎么认的</th></tr>')
        md.append("| 年份 | 月份 | 说明 |")
        md.append("|---|---|---|")
        for yy in sorted(income):
            it = income[yy] or {}
            mon = str(it.get("month") or "")
            mon_cn = ("%s年%s月" % (mon[:2], MONTH_CN.get(int(mon[2:]), mon[2:]))) if len(mon) == 4 and mon[2:].isdigit() else "—"
            note = _mask_doc(it.get("note") or "")
            # 原始 note 形如「按文件名识别：2026年8月信收终表(BI口径).csv」—— 文件名就在句子里，
            #   抠单点正则会剩下一截（"(BI口径)" 把匹配截断了）⇒ 整条换成固定说法。
            if _FILENAME_RE.search(note) or "按文件名" in note:
                note = "按文件名里的年月自动识别（具体读哪份文件见「1 数据源」页）"
            h.append('<tr><td>20%s 年</td><td><b>%s</b></td><td class="mut">%s</td></tr>'
                     % (esc(yy), esc(mon_cn), esc(note)))
            md.append("| 20%s 年 | %s | %s |" % (yy, mon_cn, note))
        h.append('</table><p class="mut">读的是哪份文件，不在这里列 —— 见下面「数据源概况」'
                 '的说明；换月只需把新文件放进收入表目录，系统下次读表自动跟上。</p></div>')
    else:
        h.append('<p class="mut">（当前读不到收入文件信息，请先加载数据）</p>')

    # ── 附录：数据源概况（IT-426：只给「几张表 / 分哪几类」，不列表名与来源文件）──
    h.append('<h2><span class="gi">📋</span>附：数据源概况（%d 张表）</h2>' % len(tables))
    md.append("\n## 📋 附：数据源概况（%d 张表）\n" % len(tables))
    if tables:
        buck = defaultdict(int)
        for t in tables:
            buck[t.get("category") or "未分类"] += 1
        h.append('<div class="card"><table><tr><th>类别</th><th>表数</th></tr>')
        md.append("| 类别 | 表数 |")
        md.append("|---|---|")
        for c in sorted(buck, key=lambda x: (-buck[x], x)):
            h.append('<tr><td>%s</td><td>%d</td></tr>' % (esc(c), buck[c]))
            md.append("| %s | %d |" % (c, buck[c]))
        h.append('</table>')
        h.append('<p class="warn">⚠ <b>为什么不列具体表名</b>：每张表读哪个文件、文件叫什么，'
                 '是<b>这台机器自己的数据资产</b> —— 换台机器完全不同，'
                 '而且把单位内部的文件名原样印进一份要发人的手册里不合适。'
                 '你要看完整清单（中文名 / 来源文件 / 行数 / 列数 / 有没有读到），'
                 '看系统里的 <b>「1 数据源」</b>页 —— 那里比手册更全、且是实时的。</p>')
        h.append('</div>')
        md.append("\n> ⚠ 为什么不列具体表名：每张表读哪个文件是这台机器自己的数据资产，"
                  "换台机器完全不同，而且把单位内部文件名印进要发人的手册不合适。"
                  "完整清单（中文名 / 来源文件 / 行数 / 列数 / 状态）看系统里的「1 数据源」页。\n")
    md.append("\n（每张表「取哪几列、列怎么改名」在单表配置里，本手册不展开。）\n")

    md.append("\n---\n\n本手册由 `生成口径手册.py` 自动生成；口径改了请重新生成一次。\n")

    # ── 组装 HTML ──
    css = """
body{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;margin:0;background:#F6F4EF;color:#201E1A;line-height:1.75}
.wrap{max-width:1000px;margin:0 auto;padding:34px 24px 70px}
h1{font-size:23px;font-weight:600;margin:0 0 5px}
h2{font-size:17px;font-weight:600;margin:36px 0 6px;padding-left:11px;border-left:4px solid #2563eb}
h3{font-size:14px;font-weight:600;margin:0 0 4px}
.sub,.mut{color:#8A857B;font-size:12.5px}
.tip{color:#5A5751;font-size:13px;margin:4px 0 10px}
.card{background:#fff;border:1px solid rgba(32,30,26,.10);border-radius:14px;padding:15px 20px;margin-bottom:12px}
.gl{display:flex;gap:8px;align-items:baseline;padding:7px 0;border-bottom:1px dashed rgba(32,30,26,.10)}
.gl:last-child{border:none}
.gi{font-size:15px}
.gt{color:#8A857B;font-size:12.5px}
table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}
th,td{border:1px solid rgba(32,30,26,.12);padding:6px 10px;text-align:left;vertical-align:top}
th{background:#FCFBF9;font-weight:600}
code{background:#F1EFE8;border-radius:4px;padding:1px 6px;font-size:12px;font-family:ui-monospace,Menlo,monospace}
.mono{font-family:ui-monospace,Menlo,monospace;font-size:12.5px;word-break:break-all}
.ty{background:#EFF6FF;color:#1D4ED8;border-radius:999px;padding:1px 8px;font-size:11px;font-weight:600;vertical-align:2px}
.d{color:#5A5751;font-size:13px;margin:2px 0 8px}
.ph{color:#8A857B}
.warn{background:#FFF8E6;border:1px solid #F0D9A0;border-radius:8px;padding:7px 11px;margin:2px 0;font-size:12.5px;color:#7A5B18;line-height:1.65}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.chip{background:#EFF6FF;color:#1D4ED8;border-radius:999px;padding:2px 11px;font-size:12.5px}
.bk{display:flex;gap:8px;align-items:baseline;padding:5px 0;border-bottom:1px dashed rgba(32,30,26,.08);font-size:13px}
.bk:last-child{border:none}
.tk{color:#1D4ED8;flex:0 0 132px}
.ar{color:#B9B3A8}
.src{color:#4A463F}
@media print{body{background:#fff}.card{break-inside:avoid;box-shadow:none}}
"""
    html = ("<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>口径手册</title><style>%s</style></head><body><div class=\"wrap\">%s"
            "<div class=\"sub\" style=\"margin-top:26px\">生成于 %s ｜ 由「%s」自动生成 · 口径改了请重新生成一次</div>"
            "</div></body></html>" % (css, "\n".join(h), now, "生成口径手册.py"))

    out_md = os.path.join(ROOT, "口径手册.md")
    out_html = os.path.join(ROOT, "口径手册.html")
    # IT-426：写出前**统一再过一遍**文案脱敏（幂等）—— md 分支里有些文本不经 esc()
    #   （例如收入那段的 note），一次兜住，省得以后加输出时漏掉。
    io.open(out_md, "w", encoding="utf-8").write(_mask_doc("\n".join(md)))
    io.open(out_html, "w", encoding="utf-8").write(_mask_doc(html))
    print("✅ 已生成")
    print("   %s（%.1f KB）" % (out_md, os.path.getsize(out_md) / 1024))
    print("   %s（%.1f KB）" % (out_html, os.path.getsize(out_html) / 1024))
    print("   口径分组 %d 类 / 键 %d 个 ｜ 数据表 %d 张 ｜ 部门归并 %d 条"
          % (len(groups), sum(len(g["keys"]) for g in groups), len(tables),
             len(conf.get("DEPT_MAPPING") or {})))
    return 0


if __name__ == "__main__":
    sys.exit(main())
