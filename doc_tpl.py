# -*- coding: utf-8 -*-
"""《使用说明》页面模板（被 生成使用说明.py 引用）。

用 Python 的 %-字典插值渲染 —— 所以**模板里所有字面的百分号都要写成 %%**。
占位符：ver / toc / n_methods / n_covered / n_missing / n_viz /
        ch_start / ch_load / ch_join / ch_analyze / ch_viz / ch_split / ch_tools / ch_update /
        ch_appendix / ch_caliber / ch_manual / ch_vizdoc / svg_overview / svg_viz

IT-413：第 8 页**只有这一份文档**。
        上一版（IT-412）在左侧目录里额外挂了「配套文档」一组、正文末尾内嵌 4 个 iframe
        —— 点进去看到的是另一个网页（自带页头、侧栏目录、另一套配色）。这一版把那四份文档
        **独有**的内容用本页排版并进对应章节：
            先看这里      ← 《使用说明书》      %(ch_start)s
            1 数据源      ← 《口径手册》        %(ch_caliber)s
            2 整合（画布） ← 《节点续算图文手册》 %(ch_manual)s
            4 可视化      ← 《可视化使用说明书》 %(ch_vizdoc)s
        取舍与内容源在 生成使用说明.py 的 MERGE 里；这里只负责「插到哪一节」和样式。
"""
from __future__ import annotations

TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>使用说明 · 数据整合分析系统 %(ver)s</title>
<!-- IT-414：本页是独立生成的 HTML，没引用站点图标 → 浏览器回退去要 /favicon.ico → 404。
     主页面 templates/index.html 早就引了同一个文件，这里补上，消掉那条 404。 -->
<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
<style>
  /* ── 设计令牌：中国移动蓝主色 + 浅底深字 ──
     圆角只取 6/8/12/14 与胶囊；字号按 11·12·13·13.5·14·16·20 档；间距按 4·6·8·10·12·14 档 */
  :root{
    --accent:#0a5bb5; --accent-2:#1a7fd0; --accent-bg:#eaf3fb; --accent-bd:#a9cbea;
    --ink:#1c2536; --ink2:#465064; --mut:#7b8597; --line:#e4e8f0; --line2:#cfd9e6;
    --card:#fff; --paper:#f5f8fc; --chip:#eef2f7;
    --ok:#16a34a; --ok-bg:#eefaf1; --warn:#b45309; --warn-bg:#fff7ed; --bad:#dc2626;
    --r1:6px; --r2:8px; --r3:12px;
    --sh:0 1px 3px rgba(15,23,42,.06);
  }
  *{box-sizing:border-box} html,body{margin:0;padding:0}
  /* IT-415：掐断滚动链 —— 本页在主站第 8 页的 iframe 里，滚到顶/底后若把滚动传给外层，
     整个 iframe 会被带动上移、顶部被主站顶栏盖住（「重合 + 回弹」的另一半根源） */
  html{overscroll-behavior:none}
  body{background:var(--paper);color:var(--ink);
    font:14.5px/1.8 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
    -webkit-font-smoothing:antialiased}
  .wrap{display:flex;max-width:1440px;margin:0 auto}

  /* ── 页头 ──
     IT-415：深蓝 hero 已撤（用户不要了）⇒ 标题与版本号收进左侧栏顶部、统计信息走正文首行 .doc-meta。
     .hero 那套样式留着纯属浪费，一并删掉（没人用了就是死样式，红线 11）；打印规则里的 .hero 也去掉。 */
  /* 页标题（原 hero 的 h1 + 版本号挪到这里；目录分组名「本 说 明」保持不动，别改它） */
  aside .aside-hd{font-size:15px;font-weight:600;color:var(--ink);padding:4px 8px 2px;letter-spacing:.3px}
  aside .aside-hd .vr{font-size:11px;font-weight:400;color:var(--accent);background:var(--accent-bg);
    border:1px solid var(--accent-bd);padding:1px 8px;border-radius:999px;margin-left:6px;letter-spacing:0}
  .doc-meta{margin:0 0 18px;padding:10px 14px;border:1px solid var(--line);border-radius:var(--r2);
    background:var(--bg-subtle);font-size:12px;color:var(--mut);line-height:1.75}

  /* ── 目录 ── */
  aside{width:236px;flex:none;position:sticky;top:0;align-self:flex-start;height:100vh;
    overflow:auto;border-right:1px solid var(--line);background:#fff;padding:12px 10px 40px}
  aside .atop{font-size:11px;color:var(--mut);padding:6px 8px 10px;letter-spacing:1px}
  .ti{display:block;padding:8px 10px;border-radius:var(--r2);text-decoration:none;color:var(--ink2);
    border:1px solid transparent;margin-bottom:2px}
  .ti b{display:block;font-size:13px;font-weight:600;color:var(--ink)}
  .ti small{display:block;font-size:11px;color:var(--mut);line-height:1.5;margin-top:1px}
  .ti i{display:none}
  .ti:hover{background:var(--paper)}
  .ti.on{background:var(--accent-bg);border-color:var(--accent-bd)}
  .ti.on b{color:var(--accent)}
  .ti:focus-visible{outline:2px solid var(--accent);outline-offset:1px}

  /* ── 右栏：本章小目录（IT-414）──
     左栏是 9 个章节（一页一个），但每章内部还有 5~10 个 h3（如「2 整合」下的各方法分组、
     「先看这里」下的 18 个场景）—— 光靠左栏定位不到，只能一路滚着找。右栏跟着滚动
     显示「当前这一章」的下级小节，点一下直接跳过去。 */
  .rtoc{width:206px;flex:none;position:sticky;top:0;align-self:flex-start;height:100vh;
    overflow:auto;border-left:1px solid var(--line);background:#fff;padding:12px 8px 40px}
  .rtoc .rhead{font-size:11px;color:var(--mut);padding:6px 10px 9px;letter-spacing:1px;
    border-bottom:1px solid var(--line);margin-bottom:8px}
  .rtoc .rname{font-size:12.5px;font-weight:600;color:var(--ink);padding:2px 10px 8px;line-height:1.45}
  .rti{display:block;padding:5px 10px;border-radius:var(--r1);text-decoration:none;color:var(--ink2);
    font-size:12.5px;line-height:1.45;border-left:2px solid transparent;margin-bottom:1px;
    overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .rti.lv2{padding-left:22px;font-size:12px;color:var(--mut)}
  .rti:hover{background:var(--paper);color:var(--ink)}
  .rti.on{color:var(--accent);font-weight:600;background:var(--accent-bg);border-left-color:var(--accent)}
  .rti:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
  .rtoc .rempty{font-size:12px;color:var(--mut);padding:4px 10px;line-height:1.6}

  /* ── 正文 ── */
  main{flex:1;min-width:0;padding:22px 26px 80px;max-width:1100px}
  section.ch{background:#fff;border:1px solid var(--line);border-radius:var(--r3);
    padding:20px 24px 26px;margin-bottom:18px;box-shadow:var(--sh)}
  h2.ch-t{margin:0 0 4px;font-size:20px;display:flex;align-items:center;gap:10px}
  h2.ch-t em{font-style:normal;font-size:12px;color:#fff;background:var(--accent);
    padding:2px 9px;border-radius:999px;font-weight:500}
  .ch-sub{color:var(--mut);font-size:12.5px;margin:0 0 16px;padding-bottom:14px;border-bottom:1px solid var(--line)}
  h3{font-size:16px;margin:26px 0 10px;padding-left:10px;border-left:3px solid var(--accent)}
  h4{font-size:14.5px;margin:20px 0 6px;color:var(--accent)}
  p{margin:8px 0}
  p.lead{background:var(--accent-bg);border-left:3px solid var(--accent);padding:10px 14px;
    border-radius:0 var(--r2) var(--r2) 0;font-size:14px}
  code{background:var(--chip);padding:1px 5px;border-radius:4px;font-size:12.5px;
    font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:#8a3b12}
  .mut{color:var(--mut)}

  /* 步骤 */
  ol.stp{margin:10px 0 14px;padding-left:0;list-style:none;counter-reset:s}
  ol.stp li{counter-increment:s;position:relative;padding:6px 0 6px 34px;border-bottom:1px dashed var(--line)}
  ol.stp li:last-child{border-bottom:0}
  ol.stp li::before{content:counter(s);position:absolute;left:0;top:7px;width:22px;height:22px;
    border-radius:50%%;background:var(--accent);color:#fff;font-size:12px;display:grid;place-items:center}
  ul.bul{margin:6px 0;padding-left:20px}
  ul.bul li{margin:3px 0}

  /* 表 */
  .fld{margin:12px 0}
  .fld-h{font-size:12.5px;font-weight:600;color:var(--ink2);margin-bottom:6px}
  table.ft{width:100%%;border-collapse:collapse;font-size:13px;border:1px solid var(--line);
    border-radius:var(--r2);overflow:hidden}
  table.ft th{width:170px;text-align:left;background:var(--paper);padding:7px 12px;font-weight:600;
    border-bottom:1px solid var(--line);vertical-align:top;color:var(--ink)}
  table.ft td{padding:7px 12px;border-bottom:1px solid var(--line);vertical-align:top}
  table.ft tr:last-child th,table.ft tr:last-child td{border-bottom:0}

  /* 提示 / FAQ */
  .tip{background:var(--warn-bg);border:1px solid #fcd9a8;border-radius:var(--r2);padding:10px 14px;margin:12px 0}
  .tip-h{font-size:12.5px;font-weight:600;color:var(--warn)}
  .faq{margin:12px 0}
  details.q{border:1px solid var(--line);border-radius:var(--r2);margin-bottom:6px;background:#fff}
  details.q summary{cursor:pointer;padding:9px 12px;font-size:13.5px;font-weight:500;list-style:none}
  details.q summary::-webkit-details-marker{display:none}
  details.q summary::before{content:"＋";color:var(--accent);font-weight:700;margin-right:6px}
  details.q[open] summary::before{content:"－"}
  details.q summary:hover{background:var(--paper)}
  .qa{padding:2px 12px 12px;font-size:13px;color:var(--ink2);border-top:1px dashed var(--line);padding-top:10px}

  .pill{display:inline-block;font-size:11px;padding:1px 7px;border-radius:999px;background:var(--chip);
    color:var(--ink2);border:1px solid var(--line2)}
  .pill.ok{background:var(--ok-bg);color:var(--ok);border-color:#a7dfba}
  .pill.warn{background:var(--warn-bg);color:var(--warn);border-color:#fcd9a8}

  /* 图 */
  .fig{margin:16px 0}
  .fig svg.dg{width:100%%;height:auto;display:block;background:#fff;border:1px solid var(--line);
    border-radius:var(--r3);padding:6px}
  .fig figcaption{text-align:center;font-size:12px;color:var(--mut);margin-top:6px}

  /* 方法库 */
  .mtools{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:12px 0 10px}
  .mq{flex:1;min-width:200px;height:32px;border:1px solid var(--line2);border-radius:var(--r2);
    padding:0 12px;font-size:13px;outline:none}
  .mq:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(10,91,181,.12)}
  .ctabs{display:flex;gap:6px;flex-wrap:wrap}
  .ctab{height:30px;padding:0 12px;border:1px solid var(--line2);background:#fff;border-radius:999px;
    font-size:12.5px;cursor:pointer;color:var(--ink2)}
  .ctab:hover{border-color:var(--accent-2);color:var(--accent)}
  .ctab.on{background:var(--accent);border-color:var(--accent);color:#fff}
  .ctab small{opacity:.7}
  .csec{margin:14px 0 22px}
  .csec-h{display:flex;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid var(--line);margin-bottom:8px}
  .cdot{width:8px;height:8px;border-radius:50%%;display:inline-block}
  .csec-h b{font-size:14px}
  .csec-h small{color:var(--mut);font-size:11.5px;margin-left:auto}
  details.mcard{border:1px solid var(--line);border-radius:var(--r2);margin-bottom:6px;background:#fff}
  details.mcard summary{cursor:pointer;padding:9px 12px;list-style:none;display:flex;
    align-items:center;gap:8px;flex-wrap:wrap}
  details.mcard summary::-webkit-details-marker{display:none}
  details.mcard summary:hover{background:var(--paper)}
  .mn{font-size:13.5px;color:var(--ink);min-width:96px}
  .mk{font-size:11px;color:var(--mut);font-family:ui-monospace,Menlo,monospace}
  .mh{font-size:10.5px;background:var(--warn-bg);color:var(--warn);border:1px solid #fcd9a8;
    padding:0 6px;border-radius:999px}
  .mw{font-size:12.5px;color:var(--ink2);margin-left:auto;text-align:right;flex:1;min-width:200px}
  .mbody{padding:4px 14px 14px;border-top:1px dashed var(--line)}
  .mbody p.mm{margin:8px 0;font-size:13px}
  .mbody p.warn{color:var(--warn)}
  .deep{background:var(--accent-bg);border:1px solid var(--accent-bd);border-radius:var(--r2);
    padding:10px 12px;margin:10px 0}
  .deep p{margin:4px 0 0;font-size:13px;line-height:1.85}
  .deep .fld-h{color:var(--accent)}

  /* 图表速查 */
  .vgrp{border:1px solid var(--line);border-radius:var(--r2);margin-bottom:10px;overflow:hidden}
  .vgrp-h{background:var(--paper);padding:7px 12px;font-size:13px;border-bottom:1px solid var(--line)}
  .vgrp-h span{margin-left:8px;font-size:12px}
  .vrow{display:flex;align-items:center;gap:10px;padding:7px 12px;border-bottom:1px solid var(--line);font-size:13px}
  .vrow:last-child{border-bottom:0}
  .vrow b{min-width:92px}
  .vk{font-size:11.5px;color:var(--mut);font-family:ui-monospace,Menlo,monospace;min-width:90px}
  .vt{flex:1;color:var(--ink2);font-size:12.5px}

  .empty{padding:24px;text-align:center;color:var(--mut);font-size:13px}
  .ft-note{text-align:center;font-size:12px;color:var(--mut);padding:14px 0 0}

  /* ── IT-413：四份配套文档的独有内容并进章节后，用的那几个类 ──
     · .mrg      每条并入内容顶部的来源提示条
     · .mdt/.mdtw 普通数据表（.ft 是「键值两列」专用，第一列固定 170px，不适合当数据表）
     · pre.cb    代码块    · h5.h5 更深的标题    · .mtw 节点续算手册的外层作用域 */
  .mrg{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin:22px 0 6px;
    padding:9px 12px;background:var(--accent-bg);border:1px solid var(--accent-bd);
    border-radius:var(--r2);font-size:12.5px;color:var(--ink2);line-height:1.7}
  .mrg b{color:var(--accent);font-weight:600;flex:none}
  .mrg small{margin-left:auto;color:var(--mut);flex:none}
  .mrg code{background:#fff}
  .mdtw{overflow-x:auto;margin:10px 0 14px}
  table.mdt{width:100%%;border-collapse:collapse;font-size:13px;background:#fff;
    border:1px solid var(--line);border-radius:var(--r2);overflow:hidden}
  table.mdt th{background:var(--paper);padding:7px 11px;text-align:left;font-weight:600;
    border-bottom:1px solid var(--line);vertical-align:top}
  table.mdt td{padding:7px 11px;border-bottom:1px solid var(--line);vertical-align:top}
  table.mdt tr:last-child td{border-bottom:0}
  table.mdt img{width:100%%;height:auto;display:block;border:1px solid var(--line);
    border-radius:var(--r1);margin:0;background:#fff}
  h5.h5{font-size:13.5px;margin:16px 0 4px;color:var(--ink2)}
  pre.cb{background:#1e293b;color:#e2e8f0;border-radius:var(--r2);padding:12px 14px;
    overflow:auto;font-size:12.5px;line-height:1.6;margin:10px 0}
  pre.cb code{background:none;color:inherit;padding:0;font-size:12.5px}
  section.ch img{max-width:100%%;height:auto;display:block;background:#fff;margin:8px 0;
    border:1px solid var(--line);border-radius:var(--r2)}
  /* 节点续算手册的外层：它自己写了 background:var(--mt-bg)（浅灰底），在白色卡片里会
     显出一整块灰 —— 用双类名提权盖成透明（不靠 !important，免得以后压不住） */
  .mtw.mtw{background:transparent;padding:0}

  /* IT-365 E4：复杂方法「输入 → 输出」对照示意 */
  .mfig{display:flex;align-items:center;gap:10px;margin:10px 0 2px;flex-wrap:wrap}
  .mf-side{min-width:0}
  .mf-tag{font-size:10.5px;font-weight:700;color:#0a5bb5;background:#eaf3fb;border:1px solid #a9cbea;
    border-radius:999px;display:inline-block;padding:1px 8px;margin-bottom:4px}
  .mf-tag.out{color:#047857;background:#ecfdf5;border-color:#a7f3d0}
  .mf-arrow{font-size:16px;color:#94a3b8;flex:0 0 auto}
  .mf-tb{border-collapse:collapse;font-size:11.5px}
  .mf-tb th{background:#f1f5f9;border:1px solid #dbe3ee;padding:3px 8px;font-weight:600;white-space:nowrap}
  .mf-tb td{border:1px solid #e2e8f0;padding:3px 8px;color:#334155;white-space:nowrap}
  .mf-cap{font-size:11.5px;color:#64748b;margin:6px 0 0}

  @media (max-width:900px){ aside{display:none} main{padding:14px} }
  /* IT-414：小目录要够宽才摆得下（左栏 236 + 右栏 206 + 正文），不够宽就先把它收掉 ——
     它只是「更方便」，收掉不影响任何内容可读 */
  @media (max-width:1240px){ .rtoc{display:none} }
  @media print{ aside{display:none} .doc-meta{border-color:#ccc} details.q,details.mcard{break-inside:avoid} }
  :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
</style>
</head>
<body>
<!-- IT-415：顶部那条深蓝 hero 横幅已撤（用户 2026-09-28 截图：「这个也去掉吧，不要了」）。
     信息不丢 —— 标题与版本号收进左侧栏顶部，统计信息改成正文首行的一行小字（.doc-meta）。 -->
<div class="wrap">
<aside>
  <div class="aside-hd">使用说明 <span class="vr">%(ver)s</span></div>
  <div class="atop">本 说 明</div>
  %(toc)s
</aside>

<main>

<p class="doc-meta">数据整合分析系统 · 这份说明由《生成使用说明.py》自动生成 —— 方法 %(n_methods)s 个（逐条细写 %(n_covered)s 个，
  暂无细写的：%(n_missing)s）· 图表 %(n_viz)s 种 · 内容随代码抽取，改完功能重跑脚本即可同步</p>

<section class="ch" id="overview">
  <h2 class="ch-t"><em>开卷</em>先看这里</h2>
  <p class="ch-sub">三分钟搞清楚：数据从哪来、到哪去、每一步在哪个页面做。
    本章并入了《使用说明书》的三分钟上手、顶栏 8 个入口、Excel 批量工具，以及 18 个「我要做 X」任务场景。</p>
  <div class="fig">%(svg_overview)s<figcaption>整个系统的数据走向：读进来 → 加工 → 各取所需</figcaption></div>
  <p><b>一句话概括</b>：把散在本地各个 Excel / CSV 里的原始数据读成统一的「内存表」，
    然后在<b>整合页（画布）</b>里把加工过程摆成一条看得见的链路，最后按需要去做分析、画图、拆分导出。</p>
  <p><b>如果你是第一次打开</b>：右上角点「🧭 数据源向导」，它会帮你的数据源指向本地数据目录；
    读进来的表，再到第 2 步「整合」里拖过来加工。</p>
  <p><b>八个页面各自的职责</b>：</p>
  <div class="fld"><table class="ft">
    <tr><th>1 数据源</th><td>把本地文件读进系统、给每张表配好中文名 / 分类（一次配置，长期复用）</td></tr>
    <tr><th>2 整合</th><td>核心工作台：清洗、关联、聚合、透视……所有加工在这块画布上完成</td></tr>
    <tr><th>3 分析</th><td>基于表做口径化的分析结论</td></tr>
    <tr><th>4 可视化</th><td>拖字段出图，可存图表库 / 拼看板 / 导出图片</td></tr>
    <tr><th>5 拆分</th><td>按某列的取值，把一张大表拆成多个文件（比如按部门 / 地市分发）</td></tr>
    <tr><th>6 工具</th><td>常用脚本与口径手册</td></tr>
    <tr><th>7 更新</th><td>版本历史与本次改动</td></tr>
    <tr><th>8 使用说明</th><td>就是你现在看的这一页</td></tr>
  </table></div>
  %(ch_start)s
</section>

<section class="ch" id="load">
  <h2 class="ch-t"><em>1</em>数据源</h2>
  <p class="ch-sub">最容易卡住人的一步：这里讲清楚「文件怎么找、读进来是什么、为什么改了没生效」。
    本章并入了《口径手册》——系统当前在用的口径清单（统计区间 / 部门归并 / 显示名 / 机器相关）。</p>
  %(ch_load)s
</section>

<section class="ch" id="join">
  <h2 class="ch-t"><em>2</em>整合（画布）</h2>
  <p class="ch-sub">核心工作台，含 %(n_methods)s 个方法的逐条说明。
    本章并入了《节点续算图文手册》——一张表产出新表之后，怎么在那张新表上接着加方法。</p>
  %(ch_join)s
</section>

<section class="ch" id="analyze">
  <h2 class="ch-t"><em>3</em>分析</h2>
  <p class="ch-sub">基于已经加工好的表，按口径出结论。</p>
  %(ch_analyze)s
</section>

<section class="ch" id="viz">
  <h2 class="ch-t"><em>4</em>可视化</h2>
  <p class="ch-sub">%(n_viz)s 种图表怎么挑、字段往哪拖。
    本章并入了《可视化使用说明书》的标记卡六位 / 工具条 / 图表库 / 筛选 / 看板拼装 / 导出，以及 %(n_viz)s 张实拍样例。</p>
  <div class="fig">%(svg_viz)s<figcaption>出图的通用流程：选表 → 拖字段进槽位 → 选图表类型 → 出图</figcaption></div>
  %(ch_viz)s
</section>

<section class="ch" id="split">
  <h2 class="ch-t"><em>5</em>拆分</h2>
  <p class="ch-sub">按某列的取值，把一个大表拆成多个文件。</p>
  %(ch_split)s
</section>

<section class="ch" id="tools">
  <h2 class="ch-t"><em>6</em>工具</h2>
  <p class="ch-sub">常用脚本与口径手册。</p>
  %(ch_tools)s
</section>

<section class="ch" id="update">
  <h2 class="ch-t"><em>7</em>更新</h2>
  <p class="ch-sub">版本历史在哪看、怎么知道自己用的是哪一版。</p>
  %(ch_update)s
</section>

<section class="ch" id="appendix">
  <h2 class="ch-t"><em>附</em>附录</h2>
  <p class="ch-sub">快捷键 · 出问题先查什么 · 文件都放哪。</p>
  %(ch_appendix)s
</section>

<p class="ft-note">《使用说明》%(ver)s · 由 生成使用说明.py 自动产出 · 有遗漏请提一句，文档会跟着代码一起补</p>
</main>

<aside class="rtoc" id="rtoc">
  <div class="rhead">本 章 目 录</div>
  <div class="rname" id="rtocName"></div>
  <div id="rtocList"></div>
</aside>
</div>

<script>
(function () {
  // 左侧目录：随滚动点亮当前章节
  var links = Array.prototype.slice.call(document.querySelectorAll('.ti'));

  // ── 右栏「本章目录」（IT-414）────────────────────────────────────
  // 左侧是 9 个章节，章内还有 5~10 个 h3 —— 右栏跟着滚动列出「当前这章」的下级小节。
  // h3/h4 在文档里原本没有 id，这里按「章节 id + 序号」补一个稳定锚点（顺序固定 → id 固定）。
  var secs = Array.prototype.slice.call(document.querySelectorAll('section.ch'));
  var rName = document.getElementById('rtocName');
  var rList = document.getElementById('rtocList');
  secs.forEach(function (sec) {
    Array.prototype.forEach.call(sec.querySelectorAll('h3,h4'), function (h, i) {
      if (!h.id) { h.id = (sec.id || 'sec') + '-h' + (i + 1); }
    });
  });
  var curSec = -1;
  var escAttr = function (s) { return String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;'); };
  var escText = function (s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;'); };

  function renderRtoc(si) {
    if (si === curSec || !rList) { return; }
    curSec = si;
    var sec = secs[si];
    if (!sec) { rList.innerHTML = ''; return; }
    var h2 = sec.querySelector('h2.ch-t'), nm = '';
    if (h2) {
      var c = h2.cloneNode(true), e = c.querySelector('em');
      if (e) { c.removeChild(e); }
      nm = (c.textContent || '').trim();
    }
    if (rName) { rName.textContent = nm; }
    var hs = Array.prototype.slice.call(sec.querySelectorAll('h3,h4'));
    if (hs.length < 2) {
      rList.innerHTML = '<div class="rempty">本章没有再分小节</div>';
      return;
    }
    rList.innerHTML = hs.map(function (h) {
      var t = (h.textContent || '').trim();
      return '<a class="rti' + (h.tagName === 'H4' ? ' lv2' : '') + '" href="#' + h.id +
        '" data-h="' + h.id + '" title="' + escAttr(t) + '">' + escText(t) + '</a>';
    }).join('');
  }

  function markRtoc(si, y) {
    var sec = secs[si];
    if (!sec || !rList) { return; }
    var hs = Array.prototype.slice.call(sec.querySelectorAll('h3,h4')), ci = -1;
    hs.forEach(function (h, i) { if (h.offsetTop <= y) { ci = i; } });
    Array.prototype.forEach.call(rList.querySelectorAll('.rti'), function (a, i) {
      a.classList.toggle('on', i === ci);
    });
  }

  function onScroll() {
    var y = window.scrollY + 150, cur = 0;
    links.forEach(function (a, i) {
      var s = document.getElementById(a.dataset.t);
      if (s && s.offsetTop <= y) { cur = i; }
    });
    links.forEach(function (a, i) { a.classList.toggle('on', i === cur); });
    renderRtoc(cur);
    markRtoc(cur, y);
  }
  window.addEventListener('scroll', onScroll, { passive: true });
  onScroll();

  // 点右栏小节：平滑滚过去（原生锚点会瞬移，且被页头压住第一行）
  if (rList) {
    rList.addEventListener('click', function (e) {
      var a = e.target && e.target.closest ? e.target.closest('.rti') : null;
      if (!a) { return; }
      var h = document.getElementById(a.dataset.h);
      if (!h) { return; }
      e.preventDefault();
      window.scrollTo({ top: h.offsetTop - 16, behavior: 'smooth' });
      if (history.replaceState) { history.replaceState(null, '', '#' + a.dataset.h); }
    });
  }

  // 方法搜索：中文名 / 英文名 / 正文 都能搜
  // IT-365 E3：分类与搜索必须组合过滤 —— 旧版 apply 不认识当前分类，
  //   点分类后调 apply()，搜索框为空 = 全部命中 = 把刚藏起来的分组又全显示回来（分类筛选等于没点）
  var q = document.getElementById('mq');
  var curCat = 'all';
  function apply() {
    var s = (q && q.value ? q.value : '').trim().toLowerCase();
    var shown = 0;
    Array.prototype.forEach.call(document.querySelectorAll('.csec'), function (sec) {
      // 分类不匹配的分组直接隐藏，组内不再搜索
      if (curCat !== 'all' && sec.dataset.c !== curCat) { sec.style.display = 'none'; return; }
      var n = 0;
      Array.prototype.forEach.call(sec.querySelectorAll('.mcard'), function (c) {
        var hay = ((c.dataset.t || '') + ' ' + (c.textContent || '')).toLowerCase();
        var hit = !s || hay.indexOf(s) >= 0;
        c.style.display = hit ? '' : 'none';
        if (hit) { n++; }
      });
      sec.style.display = n ? '' : 'none';
      if (n) { shown++; }
    });
    var em = document.getElementById('mEmpty');
    if (em) { em.style.display = shown ? 'none' : ''; }
  }
  if (q) { q.addEventListener('input', apply); }

  // 分类切换（分类 + 搜索词组合生效：切分类保留搜索词，在该分类内继续搜）
  Array.prototype.forEach.call(document.querySelectorAll('.ctab'), function (b) {
    b.addEventListener('click', function () {
      Array.prototype.forEach.call(document.querySelectorAll('.ctab'), function (x) {
        x.classList.remove('on');
      });
      b.classList.add('on');
      curCat = b.dataset.c || 'all';
      apply();
    });
  });
})();
</script>
</body>
</html>
"""
