#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成可视化手册.py —— 把《可视化使用说明书.md》渲染成能在线看的 HTML（IT-411）。

为什么需要
----------
《可视化使用说明书.md》原来只是一份 .md —— 浏览器打不开，等于只有开发者能看。
本脚本把它渲染成 docs/可视化使用说明书.html（/vizdoc 路由，也是「可发人 / 腾讯文档」那份）。

⚠ IT-413 起，「第 8 页《使用说明》」不再内嵌这一页：它**独有**的那几节（四~十三节）已经
并用《使用说明》的排版直接并进「4 可视化」章节读了。本脚本产出的独立页仍然保留 ——
它多出「页头 + 侧边目录 + 自己一套配色」，适合单独发人 / 挂到腾讯文档。

三个设计要点（改本脚本前请先读）
1. **零依赖**：requirements.txt 里没有 markdown 库，也**刻意不加** —— 「首次安装一次成功」是硬指标，
   不为一份文档引入新依赖。渲染器在 doc_md.py（同样是零依赖），本脚本只传 profile="page"。
2. **版本号从代码取**：只把 .md 里那一行「> 适用版本：**vNNN**（YYYY-MM-DD）」写回为当前
   APP_VER + 今天 —— 省得每次发版手改两处。**正文其它行不碰**（.md 仍是人维护的内容源）。
3. **图片走 /sample_imgs/**：实拍图在 `示例数据/图表样例/`，由 app.py 的静态路由提供。
   不内联 base64 —— 那会让发布包白胖 1.5 MB（图本身已经在包里了）。

用法：python 生成可视化手册.py
"""
from __future__ import annotations

import io
import os
import re
import sys
from datetime import date

ROOT = os.path.dirname(os.path.abspath(__file__))
MD_IN = os.path.join(ROOT, "可视化使用说明书.md")
HTML_OUT = os.path.join(ROOT, "docs", "可视化使用说明书.html")
APP_JS = os.path.join(ROOT, "static", "app.js")

# 图片前缀映射：md 里写相对项目根的路径，HTML 里改成走静态路由
IMG_MAP = (("示例数据/", "/sample_imgs/"),)

sys.path.insert(0, ROOT)
import doc_md        # noqa: E402  —— 共享的 md 渲染器（见 doc_md.py 顶部说明）


def read_text(p):
    with io.open(p, encoding="utf-8") as f:
        return f.read()


def app_ver():
    """从 static/app.js 抽当前版本号（与 release.py 同一口径）。"""
    m = re.search(r'window\.APP_VER\s*=\s*"(v\d+)"', read_text(APP_JS))
    return m.group(1) if m else "v0"


def viz_type_count():
    """数一数 static/app.js 里 VIZ_TYPES 有几个图型（用于校验文档里写的"N 种图"）。"""
    src = read_text(APP_JS)
    m = re.search(r'const VIZ_TYPES\s*=\s*\[(.*?)\n\s*\];', src, re.S)
    if not m:
        return -1
    return len(re.findall(r'\{\s*id:', m.group(1)))


# ─────────────────────────── markdown → html ───────────────────────────
# 解析器已抽到 doc_md.py —— 同一份 md 会去两个地方（独立文档页 / 内嵌《使用说明》章节），
# 两处各写一份解析器必然分叉，所以那边是「一份实现、两种输出档」，这里只做薄包装。


def md_to_html(md):
    """返回 (正文 html, 目录条目列表)。"""
    return doc_md.render(md, profile="page", img_map=IMG_MAP)


# ─────────────────────────── 套页面壳 ───────────────────────────

CSS = """
:root{
  --accent:#0a5bb5; --accent-2:#1a7fd0; --accent-bg:#eaf3fb; --accent-bd:#a9cbea;
  --ink:#1c2536; --ink2:#465064; --mut:#7b8597; --line:#e4e8f0; --line2:#cfd9e6;
  --card:#fff; --paper:#f5f8fc; --chip:#eef2f7;
  --ok:#16a34a; --warn:#b45309; --warn-bg:#fff7ed;
  --r2:8px; --r3:12px;
  --sh:0 1px 3px rgba(15,23,42,.06);
}
*{box-sizing:border-box} html,body{margin:0;padding:0}
body{background:var(--paper);color:var(--ink);
  font:14.5px/1.85 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased}
.hero{background:linear-gradient(135deg,#0a5bb5 0%,#1a7fd0 100%);color:#fff;padding:18px 22px 16px;box-shadow:var(--sh)}
.hero-in{max-width:1080px;margin:0 auto}
.hero h1{margin:0 0 5px;font-size:20px;font-weight:600;letter-spacing:.5px;
  display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.hero .vr{font-size:12px;font-weight:400;background:rgba(255,255,255,.16);
  border:1px solid rgba(255,255,255,.28);padding:2px 10px;border-radius:999px}
.hero .meta{font-size:12px;opacity:.92;line-height:1.7}

.tocbar{position:sticky;top:0;z-index:9;background:rgba(255,255,255,.97);
  border-bottom:1px solid var(--line);box-shadow:0 1px 3px rgba(15,23,42,.04);
  backdrop-filter:saturate(1.6) blur(6px)}
.tocbar-in{max-width:1080px;margin:0 auto;display:flex;gap:6px;overflow-x:auto;
  padding:8px 22px;scrollbar-width:thin}
.tocbar a{flex:none;text-decoration:none;font-size:12px;color:var(--ink2);
  border:1px solid var(--line2);background:#fff;border-radius:999px;padding:3px 11px;
  white-space:nowrap;transition:all .15s}
.tocbar a:hover{background:var(--accent-bg);border-color:var(--accent-bd);color:var(--accent)}

main{max-width:1080px;margin:0 auto;padding:20px 22px 90px}
h2{font-size:17px;margin:26px 0 10px;padding:0 0 8px 0;border-bottom:2px solid var(--accent-bg);
  display:flex;align-items:center;gap:9px;scroll-margin-top:56px}
h2 span{flex:1;min-width:0}
h3{font-size:15px;margin:20px 0 8px;padding-left:10px;border-left:3px solid var(--accent)}
h4{font-size:14px;margin:16px 0 5px;color:var(--accent)}
p{margin:8px 0}
b{color:var(--ink)}
code{background:var(--chip);padding:1px 5px;border-radius:4px;font-size:12.5px;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:#8a3b12}
pre{background:#1e293b;color:#e2e8f0;border-radius:var(--r2);padding:12px 14px;
  overflow:auto;font-size:12.5px;line-height:1.5;margin:10px 0}
pre code{background:none;color:inherit;padding:0;font-size:12.5px}
blockquote{margin:10px 0;background:var(--accent-bg);border-left:3px solid var(--accent);
  border-radius:0 var(--r2) var(--r2) 0;padding:9px 14px;font-size:13.5px}
blockquote p{margin:0}
ul.md,ol.md{margin:8px 0 12px;padding-left:22px}
ul.md li,ol.md li{margin:4px 0}
.tw{overflow-x:auto;margin:12px 0}
table.md{width:100%;border-collapse:collapse;font-size:13px;background:#fff;
  border:1px solid var(--line);border-radius:var(--r2);overflow:hidden}
table.md th{background:var(--paper);padding:7px 11px;text-align:left;font-weight:600;
  border-bottom:1px solid var(--line);white-space:nowrap}
table.md td{padding:7px 11px;border-bottom:1px solid var(--line);vertical-align:top}
table.md tr:last-child td{border-bottom:0}
table.md tbody tr:hover{background:#fafcff}
img{max-width:100%;height:auto;display:block;border:1px solid var(--line);
  border-radius:var(--r2);background:#fff;margin:8px 0}
table.md img{width:100%;margin:0}
footer{max-width:1080px;margin:0 auto;padding:0 22px 40px;font-size:11.5px;color:var(--mut);
  line-height:1.8}
footer code{font-size:11px}
"""


def build_page(ver, n_viz, nsamp, body, toc):
    nav = "".join('<a href="#%s">%s</a>' % (sid, t) for sid, t in toc)
    return ("""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>可视化使用说明书 · 数据整合分析系统 %(ver)s</title>
<style>%(css)s</style>
</head>
<body>
<div class="hero">
  <div class="hero-in">
    <h1>可视化使用说明书 <span class="vr">%(ver)s</span></h1>
    <div class="meta">顶部第 <b>4</b> 步「可视化 / Chart」· %(nviz)d 种图表 · 标记卡六位 · 会随代码校验版本号<br>
      页面位置：应用内顶栏「8 使用说明」→ 标签「可视化手册」（也可直接访问 <code style="background:rgba(255,255,255,.18);color:#fff">/vizdoc</code>）</div>
  </div>
</div>
<div class="tocbar"><div class="tocbar-in">%(nav)s</div></div>
<main>
%(body)s
</main>
<footer>
  本文档由 <code>生成可视化手册.py</code> 从 <code>可视化使用说明书.md</code> 渲染（零依赖，不改原文其它内容）。
  版本号与「%(nviz)d 种图」会与本机代码自动核对；改了可视化功能，重跑一次 <code>python 生成可视化手册.py</code> 即同步。
  %(nsamp)d 张实拍样例图取自 <code>示例数据/图表样例/</code>（应用内查看时由 <code>/sample_imgs/</code> 提供，双击单独打开本文件时图不显示）。
</footer>
</body>
</html>
""" % {"ver": ver, "css": CSS, "body": body, "nav": nav, "nviz": n_viz, "nsamp": nsamp})


# ─────────────────────────── 主流程 ───────────────────────────

def main():
    if not os.path.exists(MD_IN):
        print("✗ 找不到源文档：%s" % MD_IN)
        return 1

    ver = app_ver()
    today = date.today().strftime("%Y-%m-%d")
    md0 = read_text(MD_IN)

    # ① 版本号那一行写回当前版本 + 今天（正文其它行原样保留）
    md1, nsub = re.subn(r'(> 适用版本：\*\*)v\d+(\*\*（)\d{4}-\d{2}-\d{2}(）)',
                        lambda m: "%s%s%s%s%s" % (m.group(1), ver, m.group(2), today, m.group(3)),
                        md0, count=1)
    if nsub:
        if md1 != md0:
            with io.open(MD_IN, "w", encoding="utf-8") as f:
                f.write(md1)
            print("· 已把 .md 里的适用版本更新为 %s（%s）" % (ver, today))
        else:
            print("· .md 里的适用版本已是 %s，无需改动" % ver)
    else:
        print("⚠ 没找到「> 适用版本：**vNNN**（日期）」那一行，版本号未同步")

    # ② 校验「N 种图」与代码实际
    n_viz = viz_type_count()
    m = re.search(r'(\d+)\s*种图', md1)
    claimed = int(m.group(1)) if m else -1
    if n_viz <= 0:
        print("⚠ 数不出 static/app.js 的 VIZ_TYPES 条数（解析失败？）—— 页头「N 种图」只能退回上一版数字，请手工核对")
    elif claimed > 0 and claimed != n_viz:
        print("⚠ 文档里写「%d 种图」，但 static/app.js 的 VIZ_TYPES 实际是 %d 种 → 请核对"
              % (claimed, n_viz))
    else:
        print("· 图型数核对通过：%d 种" % n_viz)

    # ③ 渲染
    body, toc = md_to_html(md1)
    # IT-417：实拍样例图张数从**源 md** 现数 —— 数「引用了几个不同的样例图文件」。
    #   ⚠ 不能在渲染后的 body 里数：doc_md 已把 `示例数据/` 映射成 `/sample_imgs/`，
    #   路径早就不是这个前缀了（第一版就栽在这：数出来恒为 0，页脚写成「0 张」还误报缺图）。
    #   按**去重**计数：第十三节里 29_四象限图 在正文与图格里各出现一次，那是同一张图。
    nsamp = len(set(re.findall(r'图表样例/([^)\s"]+?\.png)', md1)))
    if n_viz > 0 and nsamp and nsamp != n_viz:
        print("⚠ 实拍样例图 %d 张，但图型有 %d 种 → 有图型缺样例图（第十三节）" % (nsamp, n_viz))
    html = build_page(ver, n_viz if n_viz > 0 else 38, nsamp, body, toc)

    os.makedirs(os.path.dirname(HTML_OUT), exist_ok=True)
    with io.open(HTML_OUT, "w", encoding="utf-8") as f:
        f.write(html)

    n_img = html.count("<img ")
    print("✓ 已生成 %s" % HTML_OUT)
    print("  %s · %d 字 · 目录 %d 条 · 图片 %d 张 · 内嵌样式" %
          (ver, len(html), len(toc), n_img))
    return 0


if __name__ == "__main__":
    sys.exit(main())
