#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""doc_md.py —— 项目内通用的「极简 markdown → HTML」渲染器（零第三方依赖）。

为什么要有它
------------
同一份 .md 会去两个地方：
  · **独立文档页**（docs/可视化使用说明书.html …）—— 自带页头与侧边目录，样式自成一套；
  · **《使用说明》的章节内嵌**（docs/使用说明.html）—— 要跟那一页的排版保持一致。

两边各写一份解析器必然分叉（本项目的老毛病），所以这里**一份实现、两种输出档**：

    profile="page"   独立页用：h2（带锚点，进侧栏目录）/h3/h4、table.md、ul.md / ol.md、
                     blockquote、pre、.tw
    profile="frag"   《使用说明》章节内嵌用：h3/h4、table.mdt、ul.bul / ol.stp、
                     p.lead、pre.cb、图片直接铺（走 /sample_imgs/ 这类静态路由）

另外提供 pick()：按标题名**挑 / 剔小节**（子串匹配），用于「只把某一章要的那几节并进去」。

用法
----
    import doc_md
    html, toc = doc_md.render(md, profile="page")
    html, _   = doc_md.render(doc_md.pick(md, keep=["三分钟上手", "场景 "]), profile="frag")
"""
from __future__ import annotations          # 红线 1：Python 3.9 地板 —— 别删

import re

# md 里写相对项目根的图片路径，HTML 里改成走静态路由
IMG_MAP = (("示例数据/", "/sample_imgs/"), ("manual_imgs/", "/manual_imgs/"))

# 行首是这些标签 → 整块原生 HTML，原样透传（不转义、不并进段落）
_RAW_BLOCK = re.compile(
    r'^</?(?:div|details|summary|table|thead|tbody|tr|ul|ol|li|figure|section|'
    r'p|h[1-6]|dl|dd|dt|pre|blockquote)[\s/>]', re.I)
# 行内允许出现的原生标签（先抠出来保护，免得被 _esc 转义）
_TAG = re.compile(r'</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>]*)?/?>')
# HTML 注释（DOCCHECK 标记那类）——整行丢掉
_COMMENT = re.compile(r'^\s*<!--.*-->\s*$')


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _img_src(url, img_map=IMG_MAP):
    u = url.strip()
    for a, b in (img_map or ()):
        if u.startswith(a):
            return b + u[len(a):]
    return u


def inline(s, img_map=IMG_MAP):
    """行内语法：原生标签保护 → 图片 → 链接 → 行内代码 → 加粗。"""
    tags = []

    def _keep(m):
        tags.append(m.group(0))
        return "\x00%d\x00" % (len(tags) - 1)

    s = _TAG.sub(_keep, s)
    s = esc(s)
    s = re.sub(r'!\[([^\]]*)\]\(([^)\s]+)\)',
               lambda m: '<img src="%s" alt="%s" loading="lazy">'
                         % (_img_src(m.group(2), img_map), esc(m.group(1))), s)
    s = re.sub(r'\[([^\]]+)\]\(([^)\s]+)\)',
               lambda m: '<a href="%s" target="_blank" rel="noopener">%s</a>'
                         % (m.group(2), m.group(1)), s)
    s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
    s = re.sub(r'\*\*([^*]+)\*\*', r'<b>\1</b>', s)
    return re.sub(r'\x00(\d+)\x00', lambda m: tags[int(m.group(1))], s)


def _split_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_sep(line):
    s = line.strip()
    return bool(re.match(r'^\|?[\s:\-|]+\|?$', s)) and "-" in s


def _is_raw_block(line):
    return bool(_RAW_BLOCK.match(line.strip()))


def _block_start(line):
    """这一行是否是「新块的开始」（用来判断段落何时结束）。"""
    st = line.strip()
    if not st:
        return True
    if st.startswith(("```", "|", ">")):
        return True
    if re.match(r'^#{1,6}\s', st):
        return True
    if re.match(r'^[-*]\s+', st) or re.match(r'^\d+[.)]\s+', st):
        return True
    if re.match(r'^-{3,}$', st):
        return True
    if _is_raw_block(st):
        return True
    return False


# ─────────────────────────── 两种输出档的模板 ───────────────────────────
_PROFILES = {
    "page": {
        "h2": '<h2 id="%(id)s"><span>%(t)s</span></h2>',
        "h3": '<h3>%(t)s</h3>',
        "h4": '<h4>%(t)s</h4>',
        "hn": '<h%(n)d>%(t)s</h%(n)d>',
        "tbl": '<div class="tw"><table class="md"><thead><tr>%(th)s</tr></thead>'
               '<tbody>%(tb)s</tbody></table></div>',
        "ul": '<ul class="md">%(x)s</ul>',
        "ol": '<ol class="md">%(x)s</ol>',
        "quote": '<blockquote><p>%(t)s</p></blockquote>',
        "pre": '<pre><code>%(t)s</code></pre>',
        "p": '<p>%(t)s</p>',
    },
    "frag": {
        # 内嵌章节：h1/h2 都落成 h3（章标题已由 <h2 class="ch-t"> 占位），h3→h4，更深→h5
        "h2": '<h3>%(t)s</h3>',
        "h3": '<h4>%(t)s</h4>',
        "h4": '<h5 class="h5">%(t)s</h5>',
        "hn": '<h%(n)d>%(t)s</h%(n)d>',
        "tbl": '<div class="mdtw"><table class="mdt"><thead><tr>%(th)s</tr></thead>'
               '<tbody>%(tb)s</tbody></table></div>',
        "ul": '<ul class="bul">%(x)s</ul>',
        "ol": '<ol class="stp">%(x)s</ol>',
        "quote": '<p class="lead">%(t)s</p>',
        "pre": '<pre class="cb"><code>%(t)s</code></pre>',
        "p": '<p>%(t)s</p>',
    },
}


def render(md, profile="page", img_map=IMG_MAP):
    """渲染 md → (html, 目录条目列表)。目录条目 = [(锚点 id, 标题)]，仅 profile=page 产出。"""
    if profile not in _PROFILES:
        raise ValueError("未知 profile：%s（只支持 page / frag）" % profile)
    P = _PROFILES[profile]
    lines = md.split("\n")
    out, toc = [], []
    i, n, sec = 0, len(lines), 0

    while i < n:
        st = lines[i].strip()

        # 原生 HTML 整块 / 注释
        if _COMMENT.match(lines[i]):
            i += 1
            continue
        if _is_raw_block(st):
            buf = []
            while i < n and lines[i].strip() and not re.match(r'^#{1,6}\s', lines[i].strip()):
                buf.append(lines[i])
                i += 1
            out.append("\n".join(buf))
            continue

        # 代码块
        if st.startswith("```"):
            i += 1
            buf = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            out.append(P["pre"] % {"t": esc("\n".join(buf))})
            continue

        # 表格（表头 + 分隔行 + 若干行）
        if st.startswith("|") and i + 1 < n and _is_sep(lines[i + 1]):
            head = _split_row(lines[i])
            i += 2
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append(_split_row(lines[i]))
                i += 1
            th = "".join("<th>%s</th>" % inline(c, img_map) for c in head)
            tb = "".join("<tr>" + "".join("<td>%s</td>" % inline(c, img_map) for c in r) + "</tr>"
                         for r in rows)
            out.append(P["tbl"] % {"th": th, "tb": tb})
            continue

        # 标题
        m = re.match(r'^(#{1,6})\s+(.*)$', st)
        if m:
            lv = len(m.group(1))
            txt = m.group(2).strip()
            plain = re.sub(r'[*`]', '', txt)
            if profile == "page":
                if lv >= 2:
                    if lv == 2:
                        sec += 1
                        sid = "s%d" % sec
                        toc.append((sid, plain))
                        out.append(P["h2"] % {"id": sid, "t": inline(txt, img_map)})
                    elif lv == 3:
                        out.append(P["h3"] % {"t": inline(txt, img_map)})
                    elif lv == 4:
                        out.append(P["h4"] % {"t": inline(txt, img_map)})
                    else:
                        out.append(P["hn"] % {"n": lv, "t": inline(txt, img_map)})
            else:
                lv2 = {1: "h2", 2: "h2", 3: "h3"}.get(lv, "h4")
                out.append(P[lv2] % {"t": inline(txt, img_map)})
            i += 1
            continue

        # 分隔线（视觉上由章节卡片承担 —— 直接吃掉）
        if re.match(r'^-{3,}$', st):
            i += 1
            continue

        # 引用块
        if st.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip()[1:].strip())
                i += 1
            txt = " ".join(x for x in buf if x)
            if txt:
                out.append(P["quote"] % {"t": inline(txt, img_map)})
            continue

        # 无序列表
        if re.match(r'^[-*]\s+', st):
            items = []
            while i < n and re.match(r'^[-*]\s+', lines[i].strip()):
                items.append(re.sub(r'^[-*]\s+', '', lines[i].strip()))
                i += 1
            out.append(P["ul"] % {"x": "".join("<li>%s</li>" % inline(x, img_map)
                                               for x in items)})
            continue

        # 有序列表
        if re.match(r'^\d+[.)]\s+', st):
            items = []
            while i < n and re.match(r'^\d+[.)]\s+', lines[i].strip()):
                items.append(re.sub(r'^\d+[.)]\s+', '', lines[i].strip()))
                i += 1
            out.append(P["ol"] % {"x": "".join("<li>%s</li>" % inline(x, img_map)
                                               for x in items)})
            continue

        # 段落
        if st:
            buf = []
            while i < n and lines[i].strip() and not _block_start(lines[i]):
                buf.append(lines[i].strip())
                i += 1
            if buf:
                out.append(P["p"] % {"t": inline(" ".join(buf), img_map)})
            continue

        i += 1

    return "\n".join(out), toc


def _units(md):
    """把 md 按「一级/二级标题」切成单元：[(级别, 标题纯文本, 该单元的全部行)]。

    单元 = 一个 #/## 标题 + 它到下一个 #/## 标题之间的所有行（含 ### 子节）。
    第一个 #/## 之前的内容算「前言」，标题记为 None。
    """
    lines = md.split("\n")
    heads = []
    for idx, ln in enumerate(lines):
        m = re.match(r'^(#{1,2})\s+(.*)$', ln.strip())
        if m:
            heads.append((idx, len(m.group(1)), re.sub(r'[*`]', '', m.group(2)).strip()))
    units = []
    if not heads:
        return [(0, None, lines)]
    if heads[0][0] > 0:
        units.append((0, None, lines[:heads[0][0]]))
    for k, (idx, lv, title) in enumerate(heads):
        end = heads[k + 1][0] if k + 1 < len(heads) else len(lines)
        units.append((lv, title, lines[idx:end]))
    return units


def pick(md, keep=None, drop=None, drop_meta=True, drop_lines=()):
    """按标题名挑 / 剔小节（子串匹配，大小写不敏感）。

    keep=None       → 全部保留（只按 drop / drop_lines 剔）
    keep=[...]      → **只留**标题命中其中任一条的单元
    drop_meta=True  → 丢掉第一个标题之前的前言，**以及所有一级标题单元**
                      （`#` 在本项目里表示「文档标题 / 第一部分」这类壳，不是可挑的小节）
    drop_lines=[..] → 含这些子串的**行**一律删掉

    ⚠ 一条都没挑到 → 直接抛错。挑到 0 节几乎一定是标题被改了，
      静默出个空章节比报错难查得多（本项目红线 5：不给「总能找到」的兜底）。
    """
    keep = [k.lower() for k in keep] if keep else None
    drop = [d.lower() for d in (drop or [])]
    out, hit = [], 0
    for lv, title, block in _units(md):
        if title is None:
            if keep is None and not drop_meta:
                out.extend(block)
            continue
        if drop_meta and lv == 1:
            continue
        tl = title.lower()
        ok = True
        if keep is not None and not any(k in tl for k in keep):
            ok = False
        if any(d in tl for d in drop):
            ok = False
        if ok:
            hit += 1
            out.extend(block)
    if keep is not None and hit == 0:
        raise ValueError("pick() 一节都没挑到 —— 标题被改过了？keep=%r" % (keep,))
    if drop_lines:
        pat = tuple(drop_lines)
        out = [ln for ln in out if not any(p in ln for p in pat)]
    # 收掉因删行留下的多余空行
    res, blank = [], 0
    for ln in out:
        if ln.strip():
            blank = 0
            res.append(ln)
        else:
            blank += 1
            if blank <= 1:
                res.append(ln)
    return "\n".join(res).strip() + "\n"


if __name__ == "__main__":
    import io
    import os
    import sys
    for p in sys.argv[1:]:
        with io.open(p, encoding="utf-8") as f:
            h, t = render(f.read(), profile="frag")
        print("%s → %d 字 · 目录 %d 条" % (os.path.basename(p), len(h), len(t)))
