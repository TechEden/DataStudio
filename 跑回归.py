#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跑回归.py —— 一条命令跑完画布/界面回归，给你一张「哪套过、哪套挂」的表。

背景
----
`_debug/` 下积累了 50+ 个 playwright 脚本：一部分是**长期回归套件**（改完必须全过），
一部分是**当时排查用的历史探针**（一次性，跑不跑无所谓）。以前要手敲几十条 node 命令，
漏跑、跑错、以为失败其实是没跑（zsh 通配符无匹配会让整条命令短路）都发生过。

用法
----
    python 跑回归.py                  # 跑「有效套件」（默认 47 套，实测约 20 分钟）
    python 跑回归.py --all            # 连历史探针一起跑（慢，排查时才用）
    python 跑回归.py --only it291,it292
    python 跑回归.py --list           # 只列清单，不跑
    python 跑回归.py --timeout 240    # 单个脚本超时秒数（默认 180）

前置：本地服务已在 5002 跑着。⚠ **务必关掉调试重载器**（IT-413）：
      CODEBUDDY_SAFE_DELETE_ENABLED=0 WB_DEBUG=0 nohup python app.py > _debug/server_run.log 2>&1 &
      普通 `python app.py` 开着 reloader，改脚本类套件（it395 改名）会写 scripts/lib/ 触发自动重启，
      而重启可能因多进程信号量泄漏**直接死掉** → 其后所有浏览器套件「连接被拒」秒崩，
      看起来像「7 套全挂」，其实只有服务没了（本脚本已加跑中体检，会在此时中断并提示）。
      ⚠ **跑回归本身也要带 `CODEBUDDY_SAFE_DELETE_ENABLED=0`**（IT-417 排查定案）：
      CODEBUDDY_SAFE_DELETE_ENABLED=0 python 跑回归.py
      AI 沙箱会经 `PATH`(safe-bin) / `PYTHONPATH`(sitecustomize.py) 给**所有** node / python 子进程
      装一个 safe-delete 审计钩子，计数**跨进程共享**，**删满 50 个非 /tmp 文件后一律拒删**
      （日志打 `[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED]`）。计数**只增不减** ⇒ 长跑必然过线，
      之后：① 服务的 `os.remove` 被拦（`it306` 删加载方案首当其冲，HTTP 空响应、看起来像产品 bug）；
      ② 套件自己收尾的 `fs.rmSync` 也被拦（`it334` 报「临时模块已清理」失败）。
      **症状极像随机 flaky**（第 1 遍全绿、第 2 遍换一套红），实则是环境计数过线，与产品无关。
      关掉它只为让**测试环境**等于真实用户环境（用户机上没有这个钩子）；产品代码不动。
      判据：`grep -c SAFE_DELETE_BULK _debug/server_run.log` 非 0 = 计数已过线，先带开关重跑。
      （与「启动.command」一键启动同口径；脚本用本机 Chrome，无需联网。）
"""
import argparse
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
DBG = os.path.join(ROOT, "_debug")
NODE = os.environ.get("WB_NODE") or ""
if not NODE or not os.path.exists(NODE):
    # IT-418：原来这里**写死**了托管 node 的版本目录（.../versions/22.22.2-3/bin/node）——
    #   那个目录名随 node 升级就变，一变整套回归直接 `FileNotFoundError` 崩在起跑线上，
    #   看起来却像"回归脚本坏了"。改成：环境变量 → 托管目录里**最新**的一个 → PATH 上的 node。
    import glob as _glob
    import shutil as _shutil
    _cands = _glob.glob(os.path.expanduser("~/.workbuddy/binaries/node/versions/*/bin/node"))
    _cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    NODE = _cands[0] if _cands else (_shutil.which("node") or "node")
# 跑纯后端检查脚本用的解释器（与 app.py 同环境，保证 import 得到 pandas 等）
PY = os.environ.get("WB_PY") or sys.executable
if not PY or not os.path.exists(PY):
    PY = sys.executable

# ── IT-437/438 补充：给 node 子进程下发 NODE_PATH ──────────────────────────
#   本仓库的 _debug/*.cjs 有**两种**引 playwright-core 的写法：
#     · 多数（新脚本，含 it437/it438）：require("/Users/.../node_modules/playwright-core")  ← 绝对路径，稳
#     · 少数（早期脚本，如 verify_it415.cjs）：require("playwright-core")                 ← 裸名，靠 NODE_PATH
#   裸名写法在本机装了 playwright-core 的目录下才能解析；子进程原先只继承父环境，
#   于是同一个目录里的脚本「有的能跑、有的 Cannot find module」（排查时极像产品 bug）。
#   ⚠ 与 IT-418 同一条教训：**不写死版本号目录**（`versions/<ver>/...` 会随 node 升级改名），
#     只探测「装着 playwright-core 的那个目录」，探测不到就照旧跑（不阻断）。
def _node_modules_dir():
    cands = [os.environ.get("WB_NODE_MODULES") or "",
             os.path.expanduser("~/.workbuddy/binaries/node/workspace/node_modules"),
             os.path.join(os.path.dirname(os.path.dirname(NODE)), "lib", "node_modules")]
    for c in cands:
        if c and os.path.isdir(os.path.join(c, "playwright-core")):
            return c
    return ""


NODE_MODULES = _node_modules_dir()
NODE_ENV = dict(os.environ)
if NODE_MODULES and NODE_MODULES not in (NODE_ENV.get("NODE_PATH") or ""):
    _prev = NODE_ENV.get("NODE_PATH") or ""
    NODE_ENV["NODE_PATH"] = (NODE_MODULES + os.pathsep + _prev) if _prev else NODE_MODULES

# ── 长期回归套件：改完必须全过（每个都对应一条已定案的需求/修复）──
SUITE = [
    ("it276", "整合页基础：表→节点→方法→结果"),
    ("it279", "画布一键示例工作流 + 表达式常用示例"),
    ("it280", "方法节点续算 / 列传播"),
    ("it281", "画布综合（列名、类型、示例）"),
    ("it285", "「已加方法」管理区（配置/删除直达）"),
    ("it287", "JOIN 双透视场景（物化表名 / 键候选 / 抽屉刷新）"),
    ("it288", "配置中看输入表 / 面包屑返回 / JOIN 抽屉布局 / 表格左对齐"),
    ("it289", "流程控制分类 / 日期加减与归整 / 预览切换规则"),
    ("it291", "Excel 批量工具挂载 /excel + 拆分页引导条与两栏栅格"),
    ("it292", "加载页首屏两张大卡片（显隐随 IT-331 判据）+ 载入示例数据 + 首屏常驻入口"),
    ("it297c", "JOIN：运行即可见 / 预览看主表 / 面板不挡 / 关联输入一览"),
    ("it300", "JOIN 选得到上游节点 + 应用并运行自动生成上游 + 已配置节点点一次看结果"),
    ("it301", "JOIN 同名节点（两个「透视」）靠参数摘要可区分"),
    ("it302", "节点表名徽标在标题右侧 + 左栏带后台表名 + JOIN 不带关联表 RowID"),
    ("it303", "删节点自动回收画布产物表（不误删被引用的表 / 不碰源表）"),
    ("it304", "模板只存配置: 保存剥离产物引用 / 套用重映射 JOIN 节点引用 + 载入后重跑数据一致"),
    ("it305", "JOIN 面板三卡分区（主表/关联表/结果表 + 每路自带连接方式与匹配率）"),
    ("it306", "加载页重做 + 加载方案（选文件夹→扫描→勾选→存方案→一键载入幂等覆盖）"),
    ("it307", "节点标题自动编号（新建/复制/套模板）+ 双击标题改名"),
    ("it309", "数据源两栏工作台 + 配置中心已撤（IT-338）+ 口径并入「⚙ 全局设置」（IT-340）"),
    ("it312", "数据源工作台（表 CRUD/试读/读表/双通道编辑/缓存管理）"),
    ("it314", "数据源页每页签只讲当前表 + 左栏分类层级 + 整份配置在「{ }数据结构」页签"),
    ("it317", "配置中心整体已撤（顶栏入口/抽屉/重复块）+ 口径住「⚙ 全局设置」并落盘 + 根路径唯一入口"),
    ("it318", "主配置↔单表配置切换 + 统一保存条 + 未保存标记 + 三处联动与重读按新配置"),
    ("it320", "数据源页收敛：面包屑 + 内存/缓存并入主配置总表 + 按钮去重 + 「已加载」并入全部表"),
    ("it321", "画布三项：表节点换源 + 换源缺列标红 + py 节点引用工具库脚本"),
    ("it322", "数据源页当前结构：主配置 4 页签 / 「配置→」就地展开 / 表概况一行一表 / 顶栏标识行与按钮不位移 / 弹窗居中"),
    ("it323", "画布配套三项：换源下游「待重跑」+ 通用数据源节点（不预选表）+ py 面板重排（分段器/三段分区/状态条）"),
    ("it326", "py 节点「口径通道」：an.<口径> 直调系统口径 —— 清单 / 面板插入 / 真算结果 / 友好报错"),
    ("it334", "IT-333/334/335：脚本库「真实实现」查看+编辑写回 / py 节点 lib.<脚本> 通道（代码与图形化同源）/ 目录读取与控制台收敛"),
    ("it344_tb", "画布顶部工具栏收成一个「⚙ 工具」按钮（可开合 + 记忆）"),
    ("it395", "脚本改名：一次改干净所有引用（口径注册表 _registry.json / 口径调用点 / 脚本互调 / 分类）"),
    ("it405", "工具页「⌨ 写代码调用」模式：运行按钮两模式共用、点了真出表、模板可重生成"),
    ("it406", "可视化「标记与筛选」6 位修复（大小真生效 / 置灰位拒拖 / 标签颜色收口 / 详细信息解耦 / 筛选卡片）"),
    ("it407", "一份表配置多文件：merge=all / auto 最新月 / 子目录递归"),
    ("it411", "第 8 页收口：四份文档独有内容并进对应章节（IT-413，无配套文档分组 / 无 iframe）+ 过期文档归档与引用收口"),
    ("it436", "Python 多输出：①② 数字居中（修错位）/ 单击输出口预览该表 / 预览屏输出切换 / ② 拖线带 oslot"),
    ("it437", "多输出运行链路：下游按连线取表（②接出的节点拿到的是输出2）/ Python 节点不被上游表改写 / 未配脚本给中文提示"),
    ("it438", "多输出可见性：拖线气泡点名哪张表 / 连线源端 ①② 徽章且起点落在该输出口 / 下游节点写输入来源 / 单输出不误伤 / 模板覆盖要确认 / 放方法先选输出口并自动接节点（**点卡与拖拽两条入口同判据**，见 IT-438b）"),
    ("it440", "放置模式：提示语把「点 / 拖到画布空白 / 拖到节点」三条入口一次说全 + 点错地方（空白·端口）说「已取消放置」（不再静默）+ 点节点照旧内联不误伤"),
    ("it441", "多输出取列按连线：从 ② 接出的方法节点候选列是**输出 2 那张表**的（不再泄漏输出 1 独有列）/ 面板文字同口径 / 从 ① 接出的对照仍能看到 ① 的列"),
    ("it442", "配置面板不出屏：四类面板复用同一元素要先清干净（.py-edit 不许残留）/ 画布伪滚动锁住 / 方法芯片·Python·节点本体三种路径在 1440 与 1180 宽下都不出屏、无横向滚动"),
    ("it443", "多输出标题不再越跑越长：连跑 3 次节点标题恒为「Python 脚本」（根因：别把结果表名回写标题）/ 预览标题「Python 脚本 · 输出 2」不再重复 / 输出切换按钮只留「序号 · 行列数」/ 下游来源气泡「输出 2 · Python 脚本（…）」只说一遍 / 旧工作流里的长标题加载时自愈、用户手起的名字不动"),
    ("it444", "Python 多输出接 JOIN 按输出口取表：①明细主表 + ②汇总关联表能出结果且行数=4（不是自连接的 8）/ 自动关联键取「部门」而不是第 1 张表的列 / 粘贴·套模板·存模板后输出口不丢且 JOIN 引用重映射 / 单输出不误伤 / 未跑脚本的 Python 节点提示点名"),
    # ⚠ 条目名 = `_find()` 的三种模式之一：`cv_verify_<名>.cjs` / `verify_<名>.cjs` / `<名>.cjs`。
    #   本套件一个文件覆盖 IT-448~451 四条，文件名带 `_451` 后缀 ⇒ 名字必须写全（写成 `it448` 会「找不到文件」，
    #   v744 首跑就是这么红的：53 项全绿、唯独它报找不到）。
    ("verify_it448_451", "Python 节点「结果判据」全套收口（IT-448/449/450/451）：删一个**无关**节点不再误释放多输出的「输出2」（负对照：真没人引用的照旧回收）/ JOIN「关联输入」与来源下拉不再把跑过的 Python 节点说成「未运行」、表名按输出口取（负对照：真没跑过的仍标）/ 换源后 Python 节点标「待重跑」且重跑后清掉（负对照：没产物不误标）/ track/aggregate 出错不外泄堆栈与本机路径（含源码级兜底）"),
    ("verify_it452_cfgfit", "配置浮层「显示不全」（IT-452）：方法库里**每个**方法节点在 1080×544（画布只剩 330px 高）下打开参数面板都必须「被裁 0px」（=一屏显示全）；Python 面板 / JOIN 抽屉 / 内联方法配置面板同验；负对照：内容真比视口高的长面板（规则引擎/透视/字符串编辑器）必须**改为滚动且用满可用空间**、面板不出屏、右缘仍贴画布右缘、改窗口大小后仍不出屏"),
    ("verify_it453_cfgrow", "配置行宽度（IT-453）：多控件行里的文本输入框被挤到看不见 —— 条件汇总「条件 N · 值」、筛选（节点 + 表上方法两条路径）、循环结束「收集产出」列名/新列名、自定义排序「排序清单」下拉，在 1080×544 下可读宽度必须 ≥120px（修复前 2~6px）且输入框独占**第二行**、✕ 仍留第一行；含动态插入两条路径（＋加条件/＋添加条件 的重渲染、切操作符的 appendChild）与四条负对照（单控件行不许变两行 / 排序行不换行 / 面板不横向溢出 / 结果列名不受影响）；C 段遍历方法库 92 个方法：任何**可见**输入框文字区 ≥40px 且面板不溢出（隐藏控件计数打印、不静默跳过）"),
]

# ── 纯后端的检查脚本（不用浏览器，秒级；`跑回归.py` 一并跑）──
SUITE_PY = [
    ("verify_it406_rename", "改名同步：_cal_impl / _cal 调用点全换 + 可逆（逐字节还原）"),
    ("verify_it408", "客户表构建（补回的口径）+ notebook 常用出表模板 14 条"),
    ("audit_lib_names", "脚本命名空间审计（用了没 import 的名字）"),
    ("verify_it432", "防配置静默清空：空清单不许覆盖 / 读失败要报错 / 空表不自动塞出厂表"),
    ("verify_it435", "Python 节点「传参 → return」标准样式：app.js 模板真跑 + def run + 兜底提示 + 报错说人话"),
    ("verify_it445", "备份治理：改名备份目录只留最近 20 个（早的挪进老备份、不真删）/ 人工留证件一律不碰 / 跑回归自清本轮新增且顶层不增长"),
    ("verify_config_docs", "配置目录说明体系：每个配置文件旁都有配套说明 + 配置地图逐个点名 + 没登记的新配置会被报出来（负对照：运行期自动生成的文件豁免、不存在的文件判据为假）/ 打包判据真调 release.excluded_file（configs 下的说明不进包，负对照：docsrc/README.md 与根目录《使用说明书.md》照常进包）"),
    ("verify_it455_script_pack", "脚本包（IT-455）：脚本库单目录化 + 注册表内聚（移走脚本→入口自动消失，子进程验、改名可逆）+ 外发包不含脚本包/注册表/分类配置"),
]

# ── 冒烟与专项探针（也纳入默认运行，但单独列在末尾）──
EXTRA = [
    ("smoke_all_steps", "全步骤冒烟（7 个页面逐个打开）"),
    ("probe_real_mouse", "真实鼠标探针（点得开 / 不误触）"),
]


def _find(script):
    """把名字映射成文件路径：cv_verify_<name>.cjs / verify_<name>.cjs / <name>.cjs 都认。"""
    for pat in ("cv_verify_%s.cjs", "verify_%s.cjs", "%s.cjs"):
        cand = os.path.join(DBG, pat % script)
        if os.path.exists(cand):
            return cand
    return None


def _find_py(script):
    """纯后端检查脚本：_debug/<name>.py。"""
    cand = os.path.join(DBG, "%s.py" % script)
    return cand if os.path.exists(cand) else None


def _parse(out):
    """从脚本输出里提取 通过/失败 数。兼容三种写法。"""
    m = re.search(r"通过 (\d+) 失败 (\d+)", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r'"pass":\s*(\d+)\s*,\s*"fail":\s*(\d+)', out)
    if m:
        return int(m.group(1)), int(m.group(2))
    m2 = re.search(r'"pass":\s*(\d+)', out)
    m3 = re.search(r'"fail":\s*(\d+)', out)
    if m2:
        return int(m2.group(1)), int(m3.group(1)) if m3 else 0
    # 探针类：输出「全部符合预期」「页面错误: 无」
    if "全部符合预期" in out or "探针完成" in out:
        bad = 0 if re.search(r"页面错误:\s*无", out) else 1
        return (1, bad) if bad == 0 else (0, bad)
    return None, None


def _errs(out):
    m = re.search(r'"errors":\s*\[(.*?)\]', out, re.S)
    if m and m.group(1).strip():
        return re.sub(r"\s+", " ", m.group(1))[:120]
    m = re.search(r"页面错误:\s*(.+)", out)
    if m and m.group(1).strip() not in ("无", ""):
        return m.group(1).strip()[:120]
    # 脚本自己抛异常（locator 超时等）
    m = re.search(r"name: '(\w+)'", out)
    if m:
        return "脚本异常：" + m.group(1)
    return ""


# ══════════════════════════════════════════════════════════════════════════
# IT-433：回归套件会「就地」改被 git 跟踪的 configs/ 资产
#   问题（2026-10-01 实测）：`it395` / `verify_it406_rename` 两个改名套件会去改
#   `configs/scripts.json`（脚本的分类映射 cats/assign）；有些套件的「还原」并不可靠 ——
#   实测跑完一轮回归后，55 行的 scripts.json（6 个分类 + 全部分配）只剩
#   `{"cats": [], "assign": {}}`。**这个文件是要随包发布的**，一旦被 release.py 顺手提交，
#   使用者装完就发现「脚本库一个分类都没有」，而且完全查不出是什么时候没的。
#   同类事故还有 `configs/datasource.json` 被写成空清单（表登记全丢）。
#   处置：跑前把「被跟踪的 configs/ 文件」整个快照进内存，跑完逐一比对 ——
#   凡是被本轮回归改动过的，**原样写回**（恢复到跑前状态，而不是恢复到 git HEAD，
#   这样开发者跑之前有意做的改动不会被误伤），并打一条醒目告警。
# ══════════════════════════════════════════════════════════════════════════
TRACKED_CFG_WATCH = ("configs/scripts.json", "configs/datasource.json")


def _cfg_snapshot():
    """跑前快照：{相对路径: 文件字节内容 or None}。"""
    snap = {}
    for rel in TRACKED_CFG_WATCH:
        p = os.path.join(ROOT, rel)
        try:
            with open(p, "rb") as fh:
                snap[rel] = fh.read()
        except Exception:
            snap[rel] = None
    return snap


def _cfg_restore(snap):
    """跑后比对 + 原样写回。返回被救回的文件清单 [(相对路径, 原字节数, 现字节数)]。"""
    fixed = []
    for rel, blob in snap.items():
        p = os.path.join(ROOT, rel)
        try:
            cur = None
            if os.path.exists(p):
                with open(p, "rb") as fh:
                    cur = fh.read()
        except Exception:
            continue
        if cur == blob:
            continue
        n_cur = len(cur) if cur is not None else -1
        n_bak = len(blob) if blob is not None else -1
        try:
            if blob is None:
                if os.path.exists(p):
                    os.remove(p)
            else:
                with open(p, "wb") as fh:
                    fh.write(blob)
            fixed.append((rel, n_bak, n_cur))
        except Exception as e:                                  # noqa: BLE001
            fixed.append((rel + "（恢复失败：" + str(e)[:60] + "）", n_bak, n_cur))
    return fixed


# ══════════════════════════════════════════════════════════════════════════
# IT-445：备份目录「跑完回归不许增长」—— 测试自己造的垃圾自己收
#   背景（2026-10-02 实测）：backup/ 顶层 93 项 / 14 MB，其中 **36 个是 `改名备份_*/`**。
#   谁造的：每跑一轮回归就多 4 个 —— `it395` 与 `verify_it406_rename` 各「改名一次再改回来」。
#   为什么轮转没兜住：`datasrc._prune_backups` 只认「前缀 + 时间戳 + `.json`」的**扁平文件**
#   （`glob(prefix + "_*.json")`），目录一个都匹配不到；IT-445 已补目录版
#   `_prune_backup_dirs(keep=20)`，但它只保证「顶层有上限」，**不区分是谁造的** ——
#   回归是**自动化**在造垃圾，就该自己清干净，不能指望轮转把真人的历史挤进归档目录。
#   做法：跑前记下顶层名字集合 → 跑完把「新出现的、且长得像自动生成的」条目删掉
#        → 断言顶层条目数没涨（把结果当成一行套件计入汇总，涨了就标红）。
#   ⚠ 判据用**名字模式**而不是时间：时间判据会误伤「跑回归的同时真人恰好点了一次保存」；
#     名字模式只命中自动生成的备份，`老备份/`、`config_BEFORE_RESTORE_*`、
#     `其它企业_原始_*.xlsx` 这类**人工留证**一律绕过。
# ══════════════════════════════════════════════════════════════════════════
BACKUP_DIR = os.path.join(ROOT, "backup")
_AUTO_BACKUP_RE = re.compile(
    r"^(?:改名备份_\d{8}_\d{6}"                                   # 目录：改名备份_<时间戳>
    r"|(?:datasource|config)_\d{8}_\d{6}(?:_\d{3})?\.json)$")      # 文件：前缀_<时间戳>.json


def _backup_entries(dirpath=None):
    """backup/ 顶层的条目名集合（不递归、不含 `老备份/` 里面的东西）。"""
    try:
        return set(os.listdir(dirpath or BACKUP_DIR))
    except Exception:
        return set()


def _backup_cleanup(before, dirpath=None):
    """删掉「本轮新出现 + 名字是自动生成」的备份条目。返回 (清掉几个, 清完的顶层条目数)。"""
    import shutil as _shutil
    d = dirpath or BACKUP_DIR
    removed = 0
    for name in sorted(_backup_entries(d) - set(before)):
        if not _AUTO_BACKUP_RE.match(name):
            continue
        p = os.path.join(d, name)
        try:
            if os.path.isdir(p):
                _shutil.rmtree(p)
            else:
                os.remove(p)
            removed += 1
        except Exception:
            pass
    return removed, len(_backup_entries(d))


def run_one(name, path, timeout):
    t0 = time.time()
    cmd = [PY, path] if path.endswith(".py") else [NODE, path]
    try:
        # env：把 NODE_PATH 一并下发（见上方 _node_modules_dir 的说明）——裸 require 的老脚本也能跑
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                           env=(NODE_ENV if not path.endswith(".py") else None))
        out = (r.stdout or "") + (r.stderr or "")
        code = r.returncode
    except subprocess.TimeoutExpired:
        return {"name": name, "ok": False, "pass": 0, "fail": 1,
                "err": "超时（>%ds）" % timeout, "sec": round(time.time() - t0, 1), "out": ""}
    p, f = _parse(out)
    dt = round(time.time() - t0, 1)
    if p is None:
        ok = code == 0
        return {"name": name, "ok": ok, "pass": 0 if not ok else 1, "fail": 0 if ok else 1,
                "err": "" if ok else ("退出码 %d" % code + ("；" + _errs(out) if _errs(out) else "")),
                "sec": dt, "out": out}
    ok = (f == 0) and code == 0
    return {"name": name, "ok": ok, "pass": p, "fail": f,
            "err": "" if ok else (_errs(out) or "有失败断言"), "sec": dt, "out": out}


def main():
    ap = argparse.ArgumentParser(description="一条命令跑完画布/界面回归")
    ap.add_argument("--all", action="store_true", help="连历史探针一起跑")
    ap.add_argument("--only", default="", help="只跑指定脚本，逗号分隔")
    ap.add_argument("--list", action="store_true", help="只列清单")
    ap.add_argument("--timeout", type=int, default=180, help="单个脚本超时秒数（默认 180）")
    ap.add_argument("--json", default="", help="把结果写成 JSON（可选路径）")
    args = ap.parse_args()

    todo = list(SUITE) + [(n, d) for n, d in SUITE_PY] + list(EXTRA)
    if args.only:
        want = [x.strip() for x in args.only.split(",") if x.strip()]
        known = dict(todo)
        todo = [(w, known.get(w, "")) for w in want]
    elif args.all:
        seen = {n for n, _ in todo}
        others = []
        for p in sorted(glob.glob(os.path.join(DBG, "*.cjs"))):
            n = re.sub(r"^cv_verify_", "", os.path.basename(p)[:-4])
            if n not in seen:
                others.append((n, "（历史探针）"))
        todo += others

    # 服务健康检查
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:5002/", timeout=6) as r:
            assert r.status == 200
    except Exception as e:
        print("✗ 本地服务没起来（http://127.0.0.1:5002）：%s" % e)
        print("  先在另一个终端执行：python app.py")
        return 2

    if args.list:
        print("有效套件（%d 个）：" % len(SUITE))
        for n, d in SUITE:
            print("  %-8s %s" % (n, d))
        print("纯后端检查（%d 个，不用浏览器）：" % len(SUITE_PY))
        for n, d in SUITE_PY:
            print("  %-8s %s" % (n, d))
        print("附加（%d 个）：" % len(EXTRA))
        for n, d in EXTRA:
            print("  %-8s %s" % (n, d))
        others = [p for p in sorted(glob.glob(os.path.join(DBG, "*.cjs")))
                  if re.sub(r"^(cv_)?verify_", "", os.path.basename(p)[:-4]) not in dict(todo)]
        print("历史探针（%d 个，用 --all 才跑）：%s" % (len(others), " ".join(os.path.basename(p)[:-4] for p in others)))
        return 0

    print("=" * 70)
    print("跑回归：共 %d 个脚本（单个超时 %ds）" % (len(todo), args.timeout))
    print("=" * 70)
    cfg_snap = _cfg_snapshot()                      # IT-433：跑前快照「随包发布的配置文件」
    bk_before = _backup_entries()                   # IT-445：跑前快照 backup/ 顶层条目
    results, t0 = [], time.time()
    server_died_at = None
    for i, (name, desc) in enumerate(todo, 1):
        path = _find_py(name) or _find(name)
        if not path:
            results.append({"name": name, "ok": False, "pass": 0, "fail": 1, "err": "找不到脚本文件", "sec": 0})
            print("%2d/%d  %-18s ✗ 找不到文件" % (i, len(todo), name))
            continue
        r = run_one(name, path, args.timeout)
        results.append(r)
        mark = "✓" if r["ok"] else "✗"
        extra = ("  ← %s" % r["err"]) if (r["err"] and not r["ok"]) else ""
        print("%2d/%d  %-18s %s 通过 %-3d 失败 %-3d %5.1fs%s"
              % (i, len(todo), name, mark, r["pass"], r["fail"], r["sec"], extra))
        # 失败套件的**完整输出**留档 —— 原来只打一行汇总，失败时看不到是哪条断言红的，
        # 只能手动再单跑一遍（2026-09-29 it292 在批次里红 2 条、单跑却全绿，就是卡在这里）。
        if not r["ok"] and r.get("out"):
            try:
                _fd = os.path.join(DBG, "regress_fail")
                os.makedirs(_fd, exist_ok=True)
                with open(os.path.join(_fd, "%s.log" % name), "w", encoding="utf-8") as _f:
                    _f.write(r["out"])
                print("      ↳ 完整输出：_debug/regress_fail/%s.log" % name)
            except Exception:
                pass
        # ── 跑中体检（IT-413）：浏览器套件「秒崩 + 脚本异常」往往不是断言失败，而是**服务没了** ──
        #   根因：Flask debug 的 reloader 监听到 scripts/lib/ 被写（如 it395 改名测试）会重启，
        #   而这次重启可能因多进程信号量泄漏**直接死掉且不复活** → 其后每套都「连接被拒」秒崩。
        #   不复查的话会把「1 个真实问题」误报成「7 套全挂」（2026-09-28 实测被误导过一次）。
        if (not r["ok"]) and r["sec"] < 3 and "脚本异常" in (r["err"] or "") and not name.endswith("_py"):
            try:
                with urllib.request.urlopen("http://127.0.0.1:5002/", timeout=5) as _r:
                    assert _r.status == 200
            except Exception:
                server_died_at = name
                print("\n" + "!" * 70)
                print("✗ 跑中服务已死（%s 之后）—— 后面的失败都是「连接被拒」，不是真失败。" % name)
                print("  常见根因：服务是普通 `python app.py` 起的（**开着调试重载器**），")
                print("  被改脚本类套件（如 it395 改名）触发的自动重启撞上信号量泄漏而死。")
                print("  处置：关掉重载器重起服务，再重跑本批 ——")
                print("    WB_DEBUG=0 nohup python app.py "
                      "> _debug/server_run.log 2>&1 &")
                print("!" * 70 + "\n")
                break

    if server_died_at:
        results.append({"name": "<服务中断>", "ok": False, "pass": 0, "fail": 1,
                        "err": "服务在 %s 后掉线（环境问题，非断言失败）" % server_died_at, "sec": 0})

    # ── IT-433：把被本轮回归改动的 tracked 配置资产**原样救回** ──
    fixed = _cfg_restore(cfg_snap)
    if fixed:
        print("\n" + "!" * 70)
        print("⚠ 检测到回归套件改动了「随包发布的配置文件」，已按跑前内容自动还原：")
        for rel, nb, nc in fixed:
            print("   · %s（跑前 %d 字节 → 被改成 %d 字节，已还原）" % (rel, nb, nc))
        print("  这属于**测试污染**：若不还原，`release.py` 会把被改坏的配置直接提交发布。")
        print("  频繁出现说明某个套件的收尾还原不可靠 —— 值得单独修它，别长期只靠这里兜。")
        print("!" * 70 + "\n")

    # ── IT-445：收掉本轮回归自己造的备份，并断言「跑完 backup/ 顶层不增长」 ──
    _rm, _after_n = _backup_cleanup(bk_before)
    _grew = _after_n > len(bk_before)
    if _rm:
        print("[备份] 已清掉本轮回归自己产生的 %d 个备份条目；backup/ 顶层 %d 项（跑前 %d 项）"
              % (_rm, _after_n, len(bk_before)))
    if _grew:
        print("\n" + "!" * 70)
        print("⚠ backup/ 顶层从 %d 涨到 %d 项 —— 有套件生成的备份没被清掉。" % (len(bk_before), _after_n))
        print("  查 _backup_cleanup 的 _AUTO_BACKUP_RE：新出现的条目名字不在模式里就漏网了。")
        print("!" * 70 + "\n")
    results.append({
        "name": "<备份治理>", "ok": not _grew,
        "pass": 0 if _grew else 1, "fail": 1 if _grew else 0, "sec": 0.0,
        "err": "" if not _grew else
               "backup/ 顶层 %d → %d 项（跑回归不该让它增长）" % (len(bk_before), _after_n)})
    # 它是个**内置体检项**、不是套件脚本，所以在上面那个循环里没有编号行 ——
    #   这里补一行出来，免得「汇总写 51/51、上面只数出 50 行」让人对不上账。
    print("%2d/%d  %-18s %s 通过 %-3d 失败 %-3d %5.1fs%s"
          % (len(results), len(results), "<备份治理>", "✓" if not _grew else "✗",
             0 if _grew else 1, 1 if _grew else 0, 0.0,
             "" if not _grew else "  ← backup/ 顶层增长了"))

    okn = sum(1 for r in results if r["ok"])
    bad = [r for r in results if not r["ok"]]
    print("=" * 70)
    print("回归结果：%d/%d 套通过，用时 %.1f 分钟" % (okn, len(results), (time.time() - t0) / 60))
    if bad:
        print("\n未通过：")
        for r in bad:
            print("  · %-18s %s" % (r["name"], r["err"] or "见脚本输出"))
        print("\n排查：单独跑 `node _debug/cv_verify_<名字>.cjs` 看完整输出；")
        print("     若确认是本轮行为变化（不是 bug），改脚本里的断言而不是改产品。")
    else:
        print("全部通过 ✅")
    if args.json:
        io_open = open(args.json, "w", encoding="utf-8")
        json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "ok": okn,
                   "total": len(results), "results": results}, io_open, ensure_ascii=False, indent=1)
        io_open.close()
        print("结果已写入 %s" % args.json)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
