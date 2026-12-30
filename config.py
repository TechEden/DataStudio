# -*- coding: utf-8 -*-
"""
全局配置中心
- 默认配置：从 notebook「全局配置」单元格迁移而来。
- 用户覆盖：configs/config.json 中保存的局部覆盖，优先于默认值。
- 路径统一：FILE_CONFIG 一律存【相对 BASE_PATH + 无后缀】的前缀，
  读取时由 utils.read_or_convert 自动探测 `.xlsx/.xls` 或已缓存的 `.csv`；
  前端展示时用 resolved_path 拼成完整绝对路径。这样既统一又不怕缺扩展名。
- 保存覆盖前会自动备份旧配置。
"""
import os
import re
import sys
import json
from pathlib import Path

import pandas as pd

pd.set_option("display.float_format", lambda x: "%.2f" % x)
pd.set_option("display.max_columns", None)
pd.set_option("display.width", 200)

PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "configs" / "config.json"


# ────────────────────────── 路径配置 ──────────────────────────
# 🔴 IT-345（2026-09-22）：数据根目录 = **「本地数据文件」这一层**。
#   用户原话：「路径统一按本地数据文件来改，统一按这个改过来吧」
#   → 所有表的数据都收进同一份「本地数据文件」，FILE_CONFIG 里的相对路径**不再重复写
#     「本地数据文件/」前缀**（否则会拼成 本地数据文件/本地数据文件/…）。
#   探测顺序：① 程序同级的 本地数据文件 → ② 程序目录内的 本地数据文件 → ③ 老的同步盘
#   （还没搬数据的机器照旧能用；一个都探不到时落在「程序同级/本地数据文件」这个**预期位置**，
#     界面会明确提示「数据根路径不存在」并引导用户自己选目录）。
#
# 🔴 IT-424（2026-09-30）：Windows 专属兜底 `D:/职能部-战客/` **已删除**。
#   用户原话：「唯一的硬编码 D:/职能部-战客/ 也别兜底了，都改成用户自己选择吧」。
#   来历：v599 修过「统信等 Linux 落到 Windows 盘符」→ 改三分支；IT-328 又把 Windows 从
#     「写死 D:/」改成「先探测、探不到才退回 D:/」——但那个 D:/ 依然是**写死的盘符**：
#     数据装在别的盘 / 别的目录、或那台机器压根没有 D 盘时，程序会指着一个不存在的地方，
#     用户只看到「找不到文件」，不知道是根目录指错了。
#   现在：**三个平台完全同一套逻辑，代码里没有任何写死的盘符**。探不到就落在预期位置，
#     由界面引导用户自己选（「1 数据源 → ⚙ 全局设置 → 机器相关 → 数据根目录 · 修改…」）。
#   ⚠ 老用户不受影响：保存过配置的机器，`configs/config.json` 里的 BASE_PATH **优先于**本文件
#     的默认值（app.py 合并配置时以 config.json 为准），升级后照旧指向他们原来的目录。
_DATA_DIR_NAME = "本地数据文件"
_SYNC_DIRS = (_DATA_DIR_NAME, "同步盘_2", "同步盘")


def _pick_base_dir():
    """按上面顺序挑一个**真实存在**的根目录；一个都没有时返回 本地数据文件（界面会提示换机器选目录）。"""
    for d in _SYNC_DIRS:
        for cand in (PROJECT_DIR.parent / d, PROJECT_DIR / d):
            if cand.is_dir():
                return str(cand)
    return str(PROJECT_DIR.parent / _DATA_DIR_NAME)


BASE_PATH = _pick_base_dir().rstrip("/") + "/"
# 历史遗留（IT-424 降级为「只读老配置用」）：老 Windows 机器上配置写死过这个位置。
#   **唯一用途**：norm_rel_path() 把老配置里形如 `D:/职能部-战客/客户表/xxx` 的绝对路径
#   剥成相对路径，迁移过来的机器不用手改那堆表路径。
#   ⚠ 它**不再是任何默认值** —— 别再拿它给 BASE_PATH 兜底；代码里也不含任何写死的盘符。
_LEGACY_WIN_BASE = "D:/职能部-战客/"
OUTPUT_BASE = str(PROJECT_DIR / "output")

# 缓存策略：True = 源 Excel 比缓存新就自动重读（原地编辑也能拿到最新数据）；
# False = 只认文件是否已存在缓存，只要存在就直接用缓存。页面上可临时「强制刷新」。
AUTO_REFRESH_CACHE = True
# IT-269：派生分析（pipeline.derive_all 生成的 7 张派生表）开关。
#   默认关闭——新用户拿到项目时表结构/列名都不匹配，强跑只会报错；
#   需要的派生结果改为用「工具 → 脚本」自己生成。老用户可在配置中心把它打开。
def _profile_derived_enabled():
    """任一口径包 derived_enabled=true → 打开派生分析（IT-269）。
    老用户把自己口径包里的 derived_enabled 改成 true 即可；新用户空白包默认关。"""
    try:
        import glob as _glob
        pdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "configs", "profiles")
        for f in _glob.glob(os.path.join(pdir, "*.json")):
            with open(f, encoding="utf-8") as fh:
                if (json.load(fh) or {}).get("derived_enabled"):
                    return True
    except Exception:
        pass
    return False


DERIVED_ENABLED = _profile_derived_enabled()

# 缓存格式（读取速度与占用空间的最大开关，详见 utils.py 头部实测数据）：
#   pickle → 默认。回读比 CSV 快 5~9 倍，体积约为 CSV 的 1/10（自动 gzip 压一层），
#            且 dtype 与值逐格保真（日期列不会退化成字符串）
#   csv    → 缓存文件可直接用 Excel 打开检查，但慢，且长数字/日期列会有类型失真
#   both   → 两种都写；读时优先 pickle。磁盘与写盘耗时翻倍
# 老 .csv 缓存升级后仍能被读到（读到时会顺手转存成新格式），不必手工清理。
CACHE_FORMAT = "pickle"

# ────────────────────────── 缓存落地位置（IT-310） ──────────────────────────
# central（默认）→ 所有缓存集中到项目下的 cache/readcache/，镜像源文件的相对目录结构；
#                 好处：缓存不撒在同步盘里跟源文件混在一起（那些目录同时被 Jupyter 脚本
#                 读写，谁生成的缓存分不清），一眼看得出哪些是本程序产的，整体清理/备份排除都方便。
# alongside      → 老行为：缓存写在源文件同目录（xxx.pkl 挨着 xxx.xlsx）。
#   ⚠ 改成 central 后，第一次加载会**全量重读一次源文件**重建缓存（约几分钟）；
#     同步盘里那些老 .pkl 不会被删（同步盘 sublime_py 下的 Jupyter 脚本还在用它们）。
CACHE_DIR_MODE = "central"
# 集中缓存根目录（相对项目根）
CACHE_CENTRAL_DIR = "cache/readcache"

# 换缓存格式后，是否顺手清掉同一张表的旧格式缓存。
# 默认 False（保守）：同步盘 sublime_py/ 下的老 Jupyter 脚本用的是**同一套 .csv 缓存命名**，
#   程序无法区分某个 .csv 是自己写的、还是那些脚本写的，不该替别人删文件。
# 想让程序回收旧缓存（几个大表合计约 730MB，且会被云盘反复上传），把它改成 True 即可；
# 「数据源本身就是 csv」的表会被自动保护，不会误删。
CACHE_CLEAN_OLD = False


def norm_rel_path(p):
    """把任意写法（绝对/相对、带/不带后缀）规范成：相对 BASE_PATH + 无后缀前缀。"""
    s = str(p or "").strip().replace("\\", "/")
    for ext in (".xlsx", ".xls", ".csv"):
        if s.lower().endswith(ext):
            s = s[: -len(ext)]
            break
    # ⚠ IT-424：判据要**显式认盘符**。原来只写 `os.path.isabs(s)` —— 而 `D:/xx` 在
    #   macOS / Linux 上**不算**绝对路径（`os.path.isabs` 走的是本机平台的规则），
    #   于是「在 Mac 上导入 Windows 老机的配置包」时，那堆 `D:/职能部-战客/…` 剥不掉，
    #   会整串当成相对路径存进配置 → 换机后大面积找不到文件。加上盘符判据后跨平台一致。
    if os.path.isabs(s) or s.startswith("/") or re.match(r"^[A-Za-z]:/", s):
        s = s.lstrip("/")
        # 剥掉「本机数据根目录」与「老配置里的 Windows 盘符」两个前缀
        #   （注意 base 带前导 /，lstrip 后长度少 1，切片须用 lstrip 后的长度）
        for base in (BASE_PATH, _LEGACY_WIN_BASE, str(PROJECT_DIR.parent) + "/"):
            b = base.lstrip("/")
            if s.startswith(b):
                s = s[len(b):]
                break
    s = s.strip("/")
    return s


def _resolve_for_display(p, key=None):
    """给界面看的「解析路径」。

    含通配（* ? [）时不能用 resolved_path —— 那会把 `2026年*月信收终表(BI口径)` 原样当成
    路径显示出来，看着像个假路径。改走 glob 取实际命中那一份。

    ⚠ 收入表要**用 income_file 的口径**（当期最新月 / 对比年与当期同期同月），
    不能直接用 resolve_files（那是"一律取最新月"，25 年会显示成 12 月，
    而 loader 实际读的是 8 月 —— 显示与实际不一致比不显示更误导人）。
    """
    s = str(p or "")
    if any(ch in s for ch in "*?["):
        m = _INCOME_KEY_RE.match(str(key or ""))
        if m:
            try:
                f = income_file(m.group(1))
                if f is not None:
                    return str(f)
            except Exception:
                pass
        try:
            import datasrc
            hits = datasrc.resolve_files(s, BASE_PATH)
            if hits:
                return str(hits[0])
        except Exception:
            pass
    return resolved_path(p)


# ────────────── IT-345：配置的那份找不到时 → 同目录里取「最新日期」的那份 ──────────────
#   用户原话：「如果数据没有了，就读最新日期的。」
#   场景：配置写 `客户表/8月客户表`，下个月目录里变成「9月客户表」→ 老路径找不到；
#   这时别直接报"文件不存在"，在同目录里按**文件名里的日期**挑最新那份
#   （2026年8月 > 2026年7月 > 260831 > 8月；文件名里没有日期就看文件修改时间）。
#   ⚠ 只在「按配置找不到」时才启用，不会盖掉正常命中；界面上会把「实际读的是哪一份」标出来。
_EXT_TRY = (".xlsx", ".xlsm", ".xls", ".csv")
_DATE_PATS = (
    (re.compile(r"(20\d{2})[-_年/.](\d{1,2})[-_月/.](\d{1,2})"), lambda m: (int(m.group(1)), int(m.group(2)), int(m.group(3)))),  # 2026-08-31 / 2026年8月31日
    (re.compile(r"(20\d{2})[-_年/.](\d{1,2})月?"), lambda m: (int(m.group(1)), int(m.group(2)), 0)),                             # 2026年8月
    (re.compile(r"(?<!\d)(\d{2})年(\d{1,2})月"), lambda m: (2000 + int(m.group(1)), int(m.group(2)), 0)),                       # 26年7月
    (re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)"), lambda m: (2000 + int(m.group(1)), int(m.group(2)), int(m.group(3)))),  # 260831
    (re.compile(r"(?<!\d)(\d{2})(\d{2})(?!\d)"), lambda m: (2000 + int(m.group(1)), int(m.group(2)), 0)),                       # 2608
    (re.compile(r"(?<!\d)(\d{2})年"), lambda m: (2000 + int(m.group(1)), 0, 0)),                                                # 26年日志全量
    (re.compile(r"(?<!\d)(\d{1,2})月"), lambda m: (0, int(m.group(1)), 0)),                                                     # 8月
)


def _date_key(name):
    """从文件名里抠出可比较的日期 → (年, 月, 日)；抠不到返回 None。取各写法里最大的那个。"""
    s = str(name)
    best = None
    for pat, fn in _DATE_PATS:
        m = pat.search(s)
        if not m:
            continue
        try:
            v = fn(m)
        except Exception:
            continue
        if best is None or v > best:
            best = v
        if best and best[0] >= 2000:            # 已经认到四位年份，够准了
            break
    return best


def _norm_cmp(s):
    """「同一类文件」的归一化：去掉所有数字 + 年/月/日 三个字，只留词骨架。

    ⚠ 故意**不区分**「量词的年月日」与「词里的年月日」：只要比较的**两边用同一套**归一化，
    结果就一致 —— 曾试过"只吃数字后面的量词"，结果把「日**志**全量」的"日"当成量词吃掉
    （`260831日志全量` 归一成 `志全量`，一个候选都匹配不上）。
    """
    return re.sub(r"[\d年月日]", "", str(s))


def pick_latest(path_no_ext):
    """在 path_no_ext 所在目录里挑**最新的同类文件** → (绝对路径, 说明)；没命中返回 (None, "")。"""
    d = os.path.dirname(str(path_no_ext))
    base = re.sub(r"\.(xlsx|xlsm|xls|csv)$", "", os.path.basename(str(path_no_ext)), flags=re.I)
    if not d or not os.path.isdir(d) or not base:
        return None, ""
    tgt = _norm_cmp(base)
    if not tgt:
        return None, ""
    cands = []
    try:
        for fn in os.listdir(d):
            if fn.startswith("~$") or fn.startswith("."):
                continue                                    # Excel 打开时的临时文件 / 隐藏文件
            stem, ext = os.path.splitext(fn)
            if ext.lower() not in _EXT_TRY:
                continue
            if _norm_cmp(stem) == tgt:
                cands.append(os.path.join(d, fn))
    except Exception:
        return None, ""
    if not cands:
        return None, ""

    def key(p):
        try:
            mt = os.path.getmtime(p)
        except Exception:
            mt = 0
        return (_date_key(os.path.basename(p)) or (-1, -1, -1), mt)

    cands.sort(key=key, reverse=True)
    best = cands[0]
    return best, "配置的那份不在了 → 同目录按日期取最新：{}".format(os.path.basename(best))


def resolve_note(p):
    """界面用：这份配置是不是走了「取最新」回退？返回一句说明（正常命中返回空串）。"""
    s = str(p or "")
    if not s or any(ch in s for ch in "*?["):               # 通配的走 income/datasrc 那套，不在这管
        return ""
    full = s if os.path.isabs(s) else os.path.join(BASE_PATH, s.lstrip("/"))
    if os.path.exists(full):
        return ""
    for ext in _EXT_TRY:
        if os.path.exists(full + ext):
            return ""
    _latest, note = pick_latest(full)
    return note


def resolved_path(p):
    """相对前缀 → 实际可读的绝对文件路径（自动补 .xlsx/.xls；有 .csv 缓存则指回缓存）。

    IT-345：全都找不到时 → 同目录里按文件名日期**取最新那份**（"数据没了就读最新日期的"），
    所以「8月客户表」在目录里改名成「9月客户表」后，配置不用动也能继续跑。
    """
    if os.path.isabs(p):
        full = p
    else:
        full = os.path.join(BASE_PATH, str(p).lstrip("/"))
    if os.path.exists(full):
        return full
    for ext in (".xlsx", ".xlsm", ".xls"):
        if os.path.exists(full + ext):
            return full + ext
    if os.path.exists(full + ".csv"):
        return full + ".csv"
    latest, _note = pick_latest(full)
    return latest or full


# ────────────────────────── 日期配置 ──────────────────────────
# 🔴 IT-344：这里原来有 「income_table_26: "2608" / income_table_25: "2508"」两个**手填月份变量**。
#   用户 2026-09-22：「收入这种，我就不用那个变量去读取了…我只想直接读取这个文件的目录」
#   → 收入表读哪个月**只由数据源里登记的目录/文件名决定**（登记表 file 写通配 `2026年*月信收终表(BI口径)`，
#     `income_month()` 从真实文件名里认：当期年取最新月、对比年取同期同月）。
#   ⚠ 名字上要分清：`income_table_26` **同时**是「内存里的数据表名」（pipeline/reporter 都在用它），
#     所以下面「数据表名」相关的地方一个字都不能删；这里删的只是 DATE_CONFIG 里的**月份手填项**。
_default_date_config = {
    "visit_start": "2026-01-01",
    "visit_end": "2026-08-31",
    "effecti_visit_start": "2026-01-01",
    "effecti_visit_end": "2026-08-31",
    "opportunity_start": "2025-01-01",
    "opportunity_end": "2026-08-30",
    "public_tender_25_start": "2025-01-01",
    "public_tender_25_end": "2025-12-31",
    "public_tender_26_start": "2026-01-01",
    "public_tender_26_end": "2026-08-30",
}

# ────────────────────────── 文件配置（统一相对无后缀） ──────────────────────────
# 🔴 IT-345：路径**统一相对「本地数据文件」**，所以这里不再写「本地数据文件/」前缀。
#   顺带修正三张原来指向同步盘其它目录的表（数据都已在 本地数据文件 里找到）：
#     · 139 四类台账 → 战客清单/139四级清单/139四类清单整体数据
#     · 街乡工作     → 街乡工作/街乡（同目录有 街乡_9月出8月生经会数据 等更新版，找不到时按日期取最新）
#     · 五小/TOP20   → 五小及TOP20/五小+TOP20反馈清单（原来写「网格工作/」，那份在同步盘顶层）
# 都是相对路径、不带扩展名；改这里只影响「默认值」，页面改过就会存进 configs/config.json 覆盖掉。
_default_file_config = {
    "customer_table": "客户表/8月客户表",
    "high_level_visit": "日志信息/高质量拜访/拜访计划信息_260910",
    "visit_log_2025": "日志信息/25年日志全量",
    "visit_log_2026": "日志信息/260831日志全量",
    "classify_title": "日志信息/拜访层级/2607职务关系",
    "core_business_info": "收入表/BI口径产品和三大主业对应关系/更新至6月信收产品-BI口径产品和三大主业对应关系",
    # IT-346：商机清单原来是「**一条**配置 + outputs 两个 sheet」，用户 2026-09-22 要求
    #   「每个 sheet 单独做一次配置…相当于一张表一个配置，就不要写这种叠加的内容了」→ 拆成两条。
    "opportunity_cb": "商机清单/AllParamsExport_20260901091335",
    "opportunity_jf": "商机清单/AllParamsExport_20260901091335",
    "public_tender_25": "中标客户清单/2025全量中标",
    "public_tender_26": "中标客户清单/中标数据-260830",
    "major_customer_2025": "战客清单/2025年战客清单/20250530【战客清单】带P码全量战客清单-0918更新下发版（出）",
    "major_customer_2026": "战客清单/2026年要客清单/【要客清单】-更新版-下发0430（出）",
    "major_customer_139": "战客清单/139四级清单/139四类清单整体数据",
    "customer_grid": "客户表/26年7月网格集团客户",
    "business_manager": "楼宇经理信息/截止7月网格人员-0811",
    "account_manager": "客户经理信息/7月客户经理简表",
    "street_town": "街乡工作/街乡",
    "five_small": "五小及TOP20/五小+TOP20反馈清单",
    "grid_top20": "五小及TOP20/五小+TOP20反馈清单",
    # ── IT-340 / IT-345：收入表是**普通登记表**，配置里直接写「读哪一份」 ──
    #   🔴 用户 2026-09-22 明确：「收入表，我的意思是直接读这个表名，直接读这个表的名字，
    #     那个什么2508、2608就都不要了…而且表的配置里面还是带星号的」
    #   → 配置改成**具体文件名（不带 `*`）**，读哪份一眼可见；界面上也不再显示 2508/2608 那两个数字。
    #   ⚠ 换月怎么办：把新月份的文件放进 `收入表/` 目录即可 —— 旧的这份**不在了**时，
    #     `resolved_path` 会自动在同目录里按日期取最新（IT-345 的回退），不必改配置。
    #     若要立刻切到某个月，把配置里的文件名改成那一份（或在单表表单点「⌚ 用最新的」）。
    #   ⚠ `income_month()` 仍会从**实际文件名**里解析月份（工具库脚本要用它拼列名），所以别去掉年月。
    "income_table_26": "收入表/2026年8月信收终表(BI口径)",
    "income_table_25": "收入表/2025年8月信收终表(BI口径)",
}

# ────────────────────────── 拜访处理默认输入（配置中心可改，不写死） ──────────────────────────
# 脚本页「拜访处理」的默认输入：input_dir 为默认输入目录（相对系统根「可视化分析系统」，也可填绝对路径），
# visit_file / target_file 为默认文件名。页面「输入数据目录」留空时使用这里的默认值；
# 可在配置中心「拜访处理」Tab 修改。
_default_visit_config = {
    "input_dir": "input/拜访处理",
    "visit_file": "拜访计划信息7.1-8.25.xlsx",
    "target_file": "139四类清单.xlsx",
    # 月均拜访分类(get_month_out_new)是否把「其他联系人职务」计入深度口径。
    # True=计入（默认，推荐：该列非空率 75%，是深度层级主力列）；False=分场景排除时用。
    # 调用月均拜访分类口径(scripts/lib/月均拜访分类.py)时显式传 include_other_title
    # 参数可临时覆盖这里的配置。
    "month_out_include_other_title": True,
}

# ────────────────────────── 部门列表 ──────────────────────────
SALES_DEPT = [
    "数字政府客户中心", "重要行业客户中心", "互联网客户中心",
    "中区分公司", "朝阳分公司", "海淀分公司", "丰台分公司", "石门分公司", "房山分公司",
    "通州分公司", "顺义分公司", "昌平分公司", "大兴分公司", "经开分公司",
    "怀柔分公司", "平谷分公司", "密云分公司", "延庆分公司",
]
sales_dept = [
    "数字政府", "重要行业", "互联网",
    "中区", "朝阳", "海淀", "丰台", "石门", "房山",
    "通州", "顺义", "昌平", "大兴", "经开",
    "怀柔", "平谷", "密云", "延庆",
]

_default_dept_order = {
    "责任部门": "sales_dept",
    "二级单位": "SALES_DEPT",
    "要客层级": ["1390级", "139集团级", "省级直管", "地市直管", "区县直管", "其他"],
}

# ────────────────────────── 自定义排序清单（「清单排序」方法的取值顺序来源） ──────────────────────────
# 用途：整合页方法库「清单排序」（原「自定义排序」）里，除内置「二级单位」外，可在这里维护
#       多份带名字的顺序清单（如 客户等级: 高/中/低），节点里下拉选中一键填充。
# 格式：{清单名: [按顺序的取值, ...]}；配置中心「排序清单」卡片可视化编辑，保存即落 config.json。
SORT_LISTS = {}

# ────────────────────────── 各表读取配置（Sheet / 跳过行数 / 读取列） ──────────────────────────
# 来源：原 loader.py 各 _load_* 里写死的 sheet 名、skiprows、usecols/取列清单，整体迁到这里做默认值，
#       配置中心「数据从哪来 → 列/Sheet」可视化编辑后落 config.json 覆盖。
# 语义：某表未出现在配置里 = 用下面的默认值；usecols 为空/缺省 = 用默认列清单；sheet 清空 = 用默认 sheet。
# 缓存：改 sheet/skiprows 后由前端自动对受影响表触发 /api/reload（force 重读源文件并刷新缓存），不会串旧数据。
TABLE_READ_DEFAULT = {
    # ── 拜访日志（Sheet 名写死 → 可配） ──
    "visit_log_2025":      {"sheet": "25全年清单"},
    "visit_log_2026":      {"sheet": "客户日志明细导出"},
    "high_level_visit_2026": {},
    "classify_title_dict": {},
    # ── 人员信息 ──
    "account_manager":     {},   # 4A/C工号/C全工号 为派生列逻辑，不属于读取列
    "business_manager":    {"sheet": "商客经理清单", "usecols": [
        "员工MIS编码（11位）", "员工MIS编码（8位）", "4A", "姓名", "手机号", "二级部门",
        "三级部门", "经营网格", "经分网格", "人员类型", "人员岗位", "C工号"]},
    # ── 客户表（读全表后取列） ──
    "customer_table":      {"usecols": [
        "二级单位", "集团名称", "客户编号", "客户服务编号", "重要程度", "客户经理名称", "P_CODE"]},
    "major_customer_all":  {},   # 列名走 _MAJOR_CUSTOMER_ALIASES 别名机制，不在此配
    "major_customer_139":  {"sheet": "台账完整度", "skiprows": 1, "usecols": [
        "CUST_ID", "P码", "企业名称", "集团客户直属类别", "责任部门", "客户编码",
        "信息化预算金额（万元）", "缺少六口中的具体明细"]},
    "customer_grid":       {"sheet": "Sheet1", "usecols": [
        "CO编码", "分公司名称", "经营网格id", "经营网格名称", "经分网格id", "经分网格名称", "客户经理id",
        "客户经理名称", "4a账号", "11位工号", "姓名", "职位", "立户时间", "角色名称", "三级部门"]},
    # ── 街乡/五小/TOP20 ──
    "street_town":         {"sheet": "街乡新", "usecols": [
        "所属部门", "CO编号", "客户名称", "139工程四级清单客户直属类别", "看管人员姓名", "是否客户经理看管"]},
    "five_small":          {"sheet": "各分公司上报-五小", "usecols": [
        "是否立户", "所属部门", "所属网格-上报", "网格经理", "客户名称", "立户CO", "五小备注"]},
    "grid_top20":          {"sheet": "各分公司上报-TOP20", "usecols": [
        "所属部门", "客户名称", "立户CO", "所属街乡", "网格经理", "所属网格"]},
    # ── 商机/公开市场 ──
    "opportunity_cb":      {"sheet": "储备", "usecols": [
        "所属单位", "客户名称", "CO编号", "所属行业", "预估计合同年收入(万元)", "创建时间"]},
    "opportunity_jf":      {"sheet": "交付", "usecols": [
        "所属单位", "客户名称", "CO编号", "所属行业", "预估计合同年收入(万元)", "交付完成时间"]},
    "public_tender_25":    {"usecols": [
        "CO编号", "负责部门", "发布时间", "招标商", "中标商",
        "中标金额（万元）", "中国电信（万元）", "中国移动（万元）", "中国联通（万元）", "中国广电（万元）", "非运营商（万元）"]},
    "public_tender_26":    {"usecols": [
        "CO编号", "负责部门", "发布时间", "招标商", "中标商",
        "中标金额（万元）", "中国电信（万元）", "中国移动（万元）", "中国联通（万元）", "中国广电（万元）", "非运营商（万元）"]},
    # ── 收入/分类映射（income 路径按月份动态拼，暂只支持全读） ──
    "income_table_25":     {},
    "income_table_26":     {},
    "core_business_info":  {},
}

def _norm_table_read(d):
    """归一化 TABLE_READ：{key: {sheet, skiprows, usecols}}；空 sheet/空列清单 → 移除该键（= 用默认）。"""
    out = {}
    if not isinstance(d, dict):
        return out
    for k, v in d.items():
        kk = str(k).strip()
        if not kk or not isinstance(v, dict):
            continue
        item = {}
        sheet = str(v.get("sheet") or "").strip()
        if sheet:
            item["sheet"] = sheet
        sr = v.get("skiprows")
        try:
            sr = int(sr) if sr not in (None, "") else None
        except (TypeError, ValueError):
            sr = None
        if sr:
            item["skiprows"] = sr
        uc = v.get("usecols")
        if isinstance(uc, list):
            uc = [str(x).strip() for x in uc if str(x).strip()]
            if uc:
                item["usecols"] = uc
        if item:
            out[kk] = item
    return out



# ────────────────────────── 六口联系人部门归并表（客户侧部门 → 6 大类） ──────────────────────────
# 来源：用户主用脚本 20260908-战客数据整理.ipynb「1.2 全局配置」的 dept_mapping（71 条，逐条照搬）。
# 用途：get_month_out_new 里把拜访记录的「六口联系人部门」原始写法（如"财务部""科信处""电信"）
#       归并到 6 个标准大类，产出「广度_客户经理拜访联系人六口部门 / 六口部门个数」——
#       这是 L1-L6 客情评价体系的【广度】维度口径（深度看职务层级，广度看部门覆盖面）。
# 改法：以后遇到新写法，在配置中心加一条「原写法 → 标准大类」即可，不用动任何业务代码。
# 注：值是标准大类，必须落在下面 6 个里，否则广度统计会多出杂类。
DEPT_MAPPING_TARGETS = [
    "财务部门", "采购部门", "公司领导", "信息技术部门", "行政综合部门", "业务运营或销售部门",
]
_default_dept_mapping = {
    # 财务部门
    "财务部门": "财务部门",
    "财务部": "财务部门",
    # 采购部门
    "采购部门": "采购部门",
    "采购部": "采购部门",
    # 公司领导
    "公司领导": "公司领导",
    "领导": "公司领导",
    "院长": "公司领导",
    "部门领导": "公司领导",
    "副科长": "公司领导",
    "科普负责人": "公司领导",
    "科普中心": "公司领导",
    "副总经理": "公司领导",
    "领导人": "公司领导",
    # 信息技术部门
    "信息技术部门": "信息技术部门",
    "信息部": "信息技术部门",
    "信息化竞争信息": "信息技术部门",
    "信息化部门": "信息技术部门",
    "电子信息科": "信息技术部门",
    "IT业务部门": "信息技术部门",
    "信息部门": "信息技术部门",
    "信息技术部": "信息技术部门",
    "信息科": "信息技术部门",
    "科信处": "信息技术部门",
    "运维中心": "信息技术部门",
    "集团网信处": "信息技术部门",
    "矿冶集团网信处": "信息技术部门",
    "网络研究院": "信息技术部门",
    "保障中心": "信息技术部门",
    "指挥中心": "信息技术部门",
    # 行政综合部门
    "行政综合部门": "行政综合部门",
    "行政部门": "行政综合部门",
    "行政": "行政综合部门",
    "行政部": "行政综合部门",
    "行政办公室": "行政综合部门",
    "办公室": "行政综合部门",
    "综合部": "行政综合部门",
    "院办": "行政综合部门",
    "机关": "行政综合部门",
    "工会": "行政综合部门",
    "基建处": "行政综合部门",
    "保卫处": "行政综合部门",
    "街道办事处": "行政综合部门",
    "人力部门": "行政综合部门",
    "服务保障处": "行政综合部门",
    "医务处": "行政综合部门",
    "综合": "行政综合部门",
    # 业务运营或销售部门
    "电信": "业务运营或销售部门",
    "联通": "业务运营或销售部门",
    "歌华": "业务运营或销售部门",
    "其他运营商": "业务运营或销售部门",
    "中国电信": "业务运营或销售部门",
    "中国联通": "业务运营或销售部门",
    "中国移动": "业务运营或销售部门",
    "移动": "业务运营或销售部门",
    "广电": "业务运营或销售部门",
    "歌华有线": "业务运营或销售部门",
    "业务运营或销售部门": "业务运营或销售部门",
    "业务管理部门": "业务运营或销售部门",
    "招投标信息": "业务运营或销售部门",
    "国际业务": "业务运营或销售部门",
    "国际业务部": "业务运营或销售部门",
    "体系运营": "业务运营或销售部门",
    "技术创新部": "业务运营或销售部门",
    "工程部门": "业务运营或销售部门",
    "玄蓝科技": "业务运营或销售部门",
    "员工": "业务运营或销售部门",
    "其他": "业务运营或销售部门",
    "蔡哲": "业务运营或销售部门",
    "张宇蕾": "业务运营或销售部门",
    "暂无竞争信息": "业务运营或销售部门",
    "成员竞争信息": "业务运营或销售部门",
}


def dept_map_value(raw, mapping=None):
    """把单个部门写法归并到 6 大类；命中不到（或无写法）原样返回。

    与脚本口径一致：先 strip，再查表，未命中回退原值（不是空串）。
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    if mapping is None:
        mapping = globals().get("DEPT_MAPPING") or _default_dept_mapping
    return mapping.get(s, s)

# ────────────────────────── 中文 ↔ 后台变量映射 ──────────────────────────
# 配置中心的路径 key → 中文名
FILE_TABLE_NAMES = {
    "core_business_info": "核心产品分类",
    "customer_table": "客户基本信息表",
    "high_level_visit": "高质量拜访计划",
    "visit_log_2025": "25年拜访日志",
    "visit_log_2026": "26年拜访日志",
    "classify_title": "拜访层级字典",
    "opportunity_cb": "商机清单·储备",
    "opportunity_jf": "商机清单·交付",
    "public_tender_25": "公开市场中标·25年",
    "public_tender_26": "公开市场中标·26年",
    "major_customer_2025": "25年战客清单",
    "major_customer_2026": "26年要客全量清单",
    "major_customer_139": "139四类台账清单",
    "customer_grid": "网格集团客户",
    "business_manager": "楼宇经理信息",
    "account_manager": "客户经理信息",
    "street_town": "街乡工作",
    "five_small": "五小客户",
    "grid_top20": "网格TOP20",
    # IT-340：收入表登记为普通表（路径在数据源工作台里选，月份自动识别）
    "income_table_26": "26年收入明细",
    "income_table_25": "25年收入明细",
}
# IT-349：同上 —— 老键 `xxx_path` 留别名（这两个是静态常量，模块加载时补一次即可）
for _k, _v in list(FILE_TABLE_NAMES.items()):
    FILE_TABLE_NAMES.setdefault(str(_k) + "_path", _v)


# ────────────────────────── 表业务分类（配置中心可改，加载页按此展示） ──────────────────────────
# 类别 → 该类别包含的 data 表（data_key）。加载后「1 数据源」页会按类别分组展示。
DEFAULT_TABLE_CATEGORY = {
    "客户档案": [
        "major_customer_2025", "major_customer_all", "major_customer_2026",
        "major_customer_139", "customer_table", "customer_grid",
    ],
    "经营收入": [
        "core_business_info", "income_table_25", "income_table_25_group",
        "income_table_26", "income_table_26_group",
    ],
    "拜访活动": [
        "visit_log_2025", "visit_log_25", "visit_log_2026", "visit_log_26",
        "high_level_visit_2026", "classify_title_dict",
    ],
    "商机 · 公开市场": ["opportunity_cb", "opportunity_jf", "public_tender_25", "public_tender_26"],
    "人员 · 组织": ["account_manager", "business_manager", "account_dict", "business_dict"],
    "拓展 · 专项": ["street_town", "five_small", "grid_top20"],
}
CATEGORY_ORDER = list(DEFAULT_TABLE_CATEGORY.keys())
CATEGORY_EXTRA_DEFAULT = []   # 用户在配置中心手动追加的自定义分类（存 config.json 的 CATEGORY_EXTRA）

# 用户在配置中心「数据源路径」手动新增的原始表（存 config.json 的 USER_SOURCES）。
# 每项规范形如 {data_key, name, path, category}；读取原样，作为一个独立 data 表供加载/整合/拆分。
USER_SOURCE_DEFAULT = []


def _norm_user_source(s):
    """规范化单个自定义数据源；非法项返回 None。以 name 为身份，data_key 由 name 稳定推导。"""
    if not isinstance(s, dict):
        return None
    name = str(s.get("name") or "").strip()
    path = str(s.get("path") or "").strip()
    category = str(s.get("category") or "").strip()
    data_key = str(s.get("data_key") or "").strip()
    if not name or not path:
        return None
    if not data_key:
        import re as _re
        base = _re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff_]", "_", name).strip("_")[:24] or "user_table"
        data_key = "custom_" + base
    if not data_key.startswith("custom_"):
        data_key = "custom_" + data_key
    # IT-229：可选 Sheet（同一文件加多条、各选不同 Sheet、各起变量名，互不干扰）
    sheet = str(s.get("sheet") or "").strip()
    return {"data_key": data_key, "name": name, "path": path, "category": category, "sheet": sheet}

# 配置中心的「数据源路径」文件 → 该文件加载后归属的 data 表（用于「类别」下拉与 data 分类联动）
FILE_KEY_TO_DATA = {
    "core_business_info": ["core_business_info"],
    "customer_table": ["customer_table"],
    "high_level_visit": ["high_level_visit_2026"],
    "visit_log_2025": ["visit_log_2025", "visit_log_25"],
    "visit_log_2026": ["visit_log_2026", "visit_log_26"],
    "classify_title": ["classify_title_dict"],
    # IT-346：拆成两条独立配置（一个 sheet 一条），不再"一文件多表"叠在一条里
    "opportunity_cb": ["opportunity_cb"],
    "opportunity_jf": ["opportunity_jf"],
    "public_tender_25": ["public_tender_25"],
    "public_tender_26": ["public_tender_26"],
    "major_customer_2025": ["major_customer_2025", "major_customer_all"],
    "major_customer_2026": ["major_customer_2026", "major_customer_all"],
    "major_customer_139": ["major_customer_139"],
    "customer_grid": ["customer_grid"],
    "business_manager": ["business_manager", "business_dict"],
    "account_manager": ["account_manager", "account_dict"],
    "street_town": ["street_town"],
    "five_small": ["five_small"],
    "grid_top20": ["grid_top20"],
}
# IT-349：同上 —— 老键 `xxx_path` 留别名（这两个是静态常量，模块加载时补一次即可）
for _k, _v in list(FILE_KEY_TO_DATA.items()):
    FILE_KEY_TO_DATA.setdefault(str(_k) + "_path", _v)


def default_category_map():
    """data_key → 类别 的展开映射（默认全量）。"""
    return {k: cat for cat, keys in DEFAULT_TABLE_CATEGORY.items() for k in keys}

# 数据表 data_key → 中文名（加载清单 / 预览 / 拼接 / 拆分都可用）
DATA_TABLE_NAMES = {
    "core_business_info": "核心产品分类",
    "income_table_26": "26年收入明细",
    "income_table_25": "25年收入明细",
    "income_table_25_group": "25年收入聚合",
    "income_table_26_group": "26年收入聚合",
    "visit_log_2025": "25年拜访日志",
    "visit_log_2026": "26年拜访日志",
    "visit_log_25": "25年拜访清洗",
    "visit_log_26": "26年拜访清洗",
    "high_level_visit_2026": "高质量拜访计划",
    "classify_title_dict": "拜访层级字典",
    "account_manager": "客户经理信息",
    "business_manager": "楼宇经理信息",
    "account_dict": "客户经理字典",
    "business_dict": "楼宇经理字典",
    "customer_table": "客户基本信息",
    "major_customer_all": "26年要客全量清单",
    "major_customer_2026": "26年要客全量清单",
    "major_customer_139": "139四类台账清单",
    "customer_grid": "网格集团客户",
    "street_town": "街乡工作",
    "five_small": "五小客户",
    "grid_top20": "网格TOP20",
    "public_tender_25": "公开市场中标·25年",
    "public_tender_26": "公开市场中标·26年",
    "opportunity_cb": "商机-储备",
    "opportunity_jf": "商机-交付",
}

# DATE_CONFIG 键 → 中文名（配置中心「② 怎么算 → 统计区间」展示用；此前无映射，
# 界面上键名被当成中文名重复显示一次，看着像旧版）
DATE_TABLE_NAMES = {
    "income_table_26": "收入月份 · 26年",
    "income_table_25": "收入月份 · 25年",
    "visit_start": "拜访统计 开始日",
    "visit_end": "拜访统计 结束日",
    "effecti_visit_start": "有效拜访 开始日",
    "effecti_visit_end": "有效拜访 结束日",
    "opportunity_start": "商机统计 开始日",
    "opportunity_end": "商机统计 结束日",
    "public_tender_25_start": "公开市场25 开始日",
    "public_tender_25_end": "公开市场25 结束日",
    "public_tender_26_start": "公开市场26 开始日",
    "public_tender_26_end": "公开市场26 结束日",
}


# ══════════════════ IT-340：收入表「实际用的月份」自动识别 ══════════════════
# 背景：收入表是「每月一个文件」的快照（本地数据文件/收入表/2026年3月…8月信收终表(BI口径)），
#   所以「读哪个月」本质上 = 「指到哪一份文件」。老做法是让 loader 拿「收入月份」参数去**拼**文件名：
#       file_prefix = f"本地数据文件/收入表/20{month[:2]}年{int(month[-2:])}月信收终表(BI口径)"
#   于是"收入表读哪个月"只能靠口径页填月份 —— 用户 2026-09-21 指出：
#       「这个表为自己选择路径，读取本地表格吧」。
# 现在：这两张表改成**普通登记表**（数据源工作台里选文件，写通配取最新月），
#   月份从这里反推出来，不用再手填。优先级：
#   ① 登记表解析到的**文件名**里的「20XX年X月」—— 最可靠，文件换了月份自动跟着变
#   ② 兜底 DATE_CONFIG 里手填的值（没登记收入表时仍然照老样跑）
_INCOME_MONTH_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月")
# 登记表 key 的形状：income_table_{yy}_path（yy = 26 / 25）
_INCOME_KEY_RE = re.compile(r"^income_table_(\d{2})_path$")


def _income_patterns():
    """从生效的 FILE_CONFIG 里找出所有**登记过的**收入表 → {yy: 通配/路径}。"""
    out = {}
    for k, v in (FILE_CONFIG or {}).items():
        m = _INCOME_KEY_RE.match(str(k))
        if m and v:
            out[m.group(1)] = v
    return out


def _income_pick(yy, patterns, want_month=None):
    """挑某一年的收入表文件 → (Path, 年, 月) 或 None。

    want_month 给定时优先挑「那个月」（同比同期用）；该月不存在则退回这一年最新月。
    """
    import datasrc
    cands = datasrc.monthly_files(patterns[yy], BASE_PATH)
    if not cands:
        return None
    if want_month is not None:
        for (y, m, p) in cands:
            if m == want_month:
                return (p, y, m)
    y, m, p = cands[-1]
    return (p, y, m)


def income_month(year):
    """收入表实际用的是哪个月 → (月份, 来源说明)。月份形如 "2608"。

    🔴 **当期年与对比年的口径不一样**（这是踩过的坑，别改成一律取最新月）：
      · **当期年**（登记表里年份数字最大的那张，现在是 26 年）→ 取目录里**最新月**
      · **对比年**（25 年那张）→ 取**与当期同期同月**，保证同比口径一致
        —— 否则 25 年目录是整年（有 12 月），会被取成 12 月，而 26 年只到 8 月，
        两边不是同期，同比就错了。同月那份不存在时才退回该年最新月。
    · 一张收入表都没登记（或解析不到文件）→ 退回 DATE_CONFIG 里手填的月份（老行为）。
    """
    yy = str(year).strip()[-2:]                       # "26" / "2026" 都收
    patterns = _income_patterns()
    try:
        if yy in patterns:
            cur = max(patterns)                       # 年份数字最大的 = 当期
            base = _income_pick(cur, patterns) if cur else None
            if yy == cur:
                got, note_extra = _income_pick(yy, patterns), ""
            else:
                got = _income_pick(yy, patterns, want_month=(base[2] if base else None))
                note_extra = "" if not base else "（与 {} 年同期同月）".format(cur)
            if got:
                p, y, m = got
                return "{:02d}{:02d}".format(y % 100, m), \
                       "按文件名识别：{}{}".format(p.name, note_extra)
    except Exception:
        pass
    # 🔴 IT-344：手填的月份变量已撤（用户要求「只读文件目录，不用变量」）。
    #   走到这里 = 收入表还没在数据源里登记（或登记的目录下一个文件都没匹配到）——
    #   那就**如实说没识别到**，不再造一个假月份出来（老版本这里会回退到 DATE_CONFIG 手填值 /
    #   内置的 "2608"、"2508"，那种"看着有值其实没读到文件"最容易骗人）。
    return "", "未识别：收入表还没在数据源里登记（或登记的目录下没有匹配的文件）"


def income_file(year):
    """收入表实际要读的那个文件 → Path 或 None。

    ⚠ 必须和 `income_month` 用**同一套**挑选规则：loader 读这个文件、工具库脚本用它推月份拼列名，
    两边一旦不一致，就会出现「读的是 12 月、列名写 08 月」这种口径错位。
    """
    yy = str(year).strip()[-2:]
    patterns = _income_patterns()
    if yy not in patterns:
        return None
    try:
        cur = max(patterns)
        base = _income_pick(cur, patterns) if cur else None
        got = _income_pick(yy, patterns) if yy == cur \
            else _income_pick(yy, patterns, want_month=(base[2] if base else None))
        return got[0] if got else None
    except Exception:
        return None

# 英文列名 → 中文（预览/导出时展示用，不改动数据本体）
COLUMN_NAMES = {
    "CUST_ID": "客户ID", "P码": "P码", "P_CODE": "P码",
    "企业名称": "企业名称", "集团名称": "集团名称",
    "集团客户直属类别": "集团直属类别", "集团客户直属类别": "集团直属类别",
    "责任部门": "责任部门", "二级单位": "二级单位",
    "立户CO": "立户账号", "CO编码": "CO编码",
    "客户编号": "客户编号", "客户服务编号": "客户服务编号",
    "重要程度": "重要程度", "客户经理名称": "客户经理",
    "信息化预算金额（万元）": "信息化预算(万元)",
    "缺少六口中的具体明细": "基本信息缺失说明",
    "数据生成时间": "数据生成时间",
}


def tbl_cn(key):
    if key in _NAME_OVERRIDES.get("data", {}):       # 配置中心自定义变量名优先
        return _NAME_OVERRIDES["data"][key]
    if key in DATA_TABLE_NAMES:
        return DATA_TABLE_NAMES[key]
    if key in _RUNTIME_TABLE_NAMES:
        return _RUNTIME_TABLE_NAMES[key]           # 运行期动态产出表（派生附表/导入等）
    for s in get_user_sources():     # 自定义数据源也能显示中文名
        if s["data_key"] == key:
            return s["name"]
    return key


def file_cn(fk):
    """数据源路径 key → 中文名（配置中心可自定义覆盖）。"""
    if fk in _NAME_OVERRIDES.get("file", {}):
        return _NAME_OVERRIDES["file"][fk]
    return FILE_TABLE_NAMES.get(fk, fk)


_RUNTIME_TABLE_NAMES = {}
# 配置中心「中文↔变量」自定义的变量名覆盖：{"data": {data_key: 中文名}, "file": {file_key: 中文名}}
_NAME_OVERRIDES = {"data": {}, "file": {}}


def register_table_name(key, cn):
    """为运行期产出的新表（如派生方法生成的附表）注册中文显示名。"""
    if key and cn:
        _RUNTIME_TABLE_NAMES[key] = str(cn)


def col_cn(col):
    """列名展示：一律返回源文件里的原始列名（v659 起取消中文映射）。

    历史原因：COLUMN_NAMES 曾把 CUST_ID / 客户经理名称 这类列在**展示层**换成短中文名，
    结果界面上看到的列名与用户源表头对不上（筛选/公式/拼接时要靠猜）。现已全站还原原始列名；
    COLUMN_NAMES 字典保留仅作历史对照，不再参与展示。
    """
    return str(col)


def col_cn_list(cols):
    return [str(c) for c in cols]


# ────────────────────────── 覆盖值的读写 ──────────────────────────
def _load_user_config():
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _apply_datasrc_table_read(tr: dict) -> dict:
    """把「数据源工作台」里的读取口径（Sheet / 跳过行 / 取哪几列）叠到 TABLE_READ 上（IT-313）。

    优先顺序：**工作台 > 老配置中心（config.json 的 TABLE_READ）> 内置默认**。
    理由是用户现在改口径的地方就是工作台 —— 若 config.json 里还留着老值把它盖回去，
    就会出现「工作台里明明写着 Sheet=台账完整度，加载却读第 1 个 Sheet」这种最伤人的不一致。

    只覆盖"有值"的字段：工作台里没填的项，继续沿用默认值（不会把默认值抹成空）。
    """
    try:
        import datasrc
        m = datasrc.table_read_map()
    except Exception:
        return tr
    if not m:
        return tr
    out = {k: dict(v) for k, v in (tr or {}).items()}
    for k, v in m.items():
        clean = {kk: vv for kk, vv in (v or {}).items() if vv not in (None, "", [], {})}
        if not clean:
            continue
        out.setdefault(k, {})
        out[k].update(clean)
    return out


def _file_config_effective():
    """FILE_CONFIG 的取值来源（IT-310）。

    优先取「数据源工作台」维护的 configs/datasource.json（key → 相对路径）；
    读不到 / 解析失败 / 里面一张表都没有 → 回退本模块内置的 _default_file_config。

    这样做的好处：
      · loader / pipeline 一行都不用改 —— 它们照旧读 FILE_CONFIG[key]；
      · 把 datasource.json 删掉 = 恢复出厂设置，系统照样能启动（不会因为少一个文件起不来）；
      · 工作台里改完表路径，save 之后 apply_effective() 会把它同步进各模块全局。
    """
    def _with_alias(d):
        """IT-349：key 去掉 `_path` 后缀后，老配置 / 老加载方案 / 老画布模板里存的
        `xxx_path` 也要能查到（它们不一定跟着更新）。给每个键补一个 `<key>_path` 别名，
        指向同一个值 —— **只加不改**，零风险；新键是唯一"正式"写法。
        """
        out = dict(d)
        for k, v in list(d.items()):
            if not str(k).endswith("_path"):
                out.setdefault(str(k) + "_path", v)
        return out

    try:
        import datasrc
        fc = datasrc.file_config_from_cfg()
        if fc:
            fc = {k: norm_rel_path(v) for k, v in fc.items()}
            # IT-357：老派生链（loader._load_core_business_info / pipeline）硬编码
            # `core_business_info` 这个 key。工作台把它拆成 zk/yg（IT-356 用户配置）后，
            # 老 key 会从 FILE_CONFIG 里消失 → 收入按三大主业归组退化为「全按未知」。
            # zk（更新至N月信收产品-BI口径产品和三大主业对应关系）与老表列结构一致，
            # 这里用 zk 补上老 key —— 两台机器、以后再导包都不用再手工补兼容表。
            if "core_business_info" not in fc and "core_business_info_zk" in fc:
                fc["core_business_info"] = fc["core_business_info_zk"]
            return _with_alias(fc)
    except Exception:
        pass
    return _with_alias({k: norm_rel_path(v) for k, v in _default_file_config.items()})


def _effective():
    data = {
        "BASE_PATH": BASE_PATH,
        "OUTPUT_BASE": OUTPUT_BASE,
        "AUTO_REFRESH_CACHE": AUTO_REFRESH_CACHE,
        "CACHE_FORMAT": CACHE_FORMAT,
        "CACHE_CLEAN_OLD": CACHE_CLEAN_OLD,
        "CACHE_DIR_MODE": CACHE_DIR_MODE,
        "CACHE_CENTRAL_DIR": CACHE_CENTRAL_DIR,
        "DATE_CONFIG": dict(_default_date_config),
        "FILE_CONFIG": _file_config_effective(),
        "DEPT_ORDER": {k: (list(v) if isinstance(v, list) else v) for k, v in _default_dept_order.items()},
        "DEPT_MAPPING": dict(_default_dept_mapping),
        "DEPT_MAPPING_TARGETS": list(DEPT_MAPPING_TARGETS),
        "TABLE_CATEGORY": default_category_map(),
        "CATEGORY_EXTRA": list(CATEGORY_EXTRA_DEFAULT),
        "USER_SOURCES": list(USER_SOURCE_DEFAULT),
        "VISIT_CONFIG": dict(_default_visit_config),
        "SALES_DEPT": list(SALES_DEPT),
        "SORT_LISTS": {str(k): (list(v) if isinstance(v, list) else v) for k, v in SORT_LISTS.items()},
        "TABLE_READ": _apply_datasrc_table_read({k: dict(v) for k, v in TABLE_READ_DEFAULT.items()}),
        "TABLE_NAME_OVERRIDES": {},
        "FILE_NAME_OVERRIDES": {},
        "DERIVED_ENABLED": bool(DERIVED_ENABLED),
    }
    over = _load_user_config()
    if isinstance(over.get("CATEGORY_EXTRA"), list):   # 先应用自定义分类，再应用别的覆盖
        data["CATEGORY_EXTRA"] = [x for x in over["CATEGORY_EXTRA"] if isinstance(x, str) and x.strip()]
    if isinstance(over.get("USER_SOURCES"), list):
        data["USER_SOURCES"] = [_norm_user_source(s) for s in over["USER_SOURCES"]]
        data["USER_SOURCES"] = [s for s in data["USER_SOURCES"] if s]
    if isinstance(over.get("TABLE_NAME_OVERRIDES"), dict):
        data["TABLE_NAME_OVERRIDES"] = {str(k): str(v).strip() for k, v in over["TABLE_NAME_OVERRIDES"].items() if str(v).strip()}
    if isinstance(over.get("FILE_NAME_OVERRIDES"), dict):
        data["FILE_NAME_OVERRIDES"] = {str(k): str(v).strip() for k, v in over["FILE_NAME_OVERRIDES"].items() if str(v).strip()}
    for section, values in over.items():
        if section in ("BASE_PATH", "OUTPUT_BASE") and isinstance(values, str):
            data[section] = values
        elif section == "AUTO_REFRESH_CACHE":
            data[section] = str(values).strip().lower() in ("1", "true", "yes", "on", "auto")
        elif section == "CACHE_FORMAT":
            _v = str(values).strip().lower()
            data[section] = _v if _v in ("pickle", "csv", "both") else CACHE_FORMAT
        elif section == "CACHE_CLEAN_OLD":
            data[section] = str(values).strip().lower() in ("1", "true", "yes", "on")
        elif section == "FILE_CONFIG":
            # ⚠ IT-356：**不再接受 config.json 里的 FILE_CONFIG**。
            #   表路径自 IT-310 起已归 `configs/datasource.json` 管（前端早就"有意不含"这一段了），
            #   但这条覆盖一直留着 —— 2026-09-23 就出过一次：
            #   用户从另一台机器搬来新配置（datasource.json 里是新目录 `企业市场/…`），
            #   却被 config.json 里残留的 21 条**老路径**逐键盖回去 →
            #   **24 张表里有 11 张实际找不到源文件**。
            #   更坑的是它"伪装得很好"：表数对、datasource.json 全对、界面上一切正常，
            #   因为读表命中缓存、根本不碰源文件 —— 只有**清掉缓存**才暴露。
            #   兼容性：老用户若没有 datasource.json，`_file_config_effective()` 会回退内置默认，照样能跑。
            pass
        elif section == "DEPT_MAPPING" and isinstance(values, dict):
            # 页面「（删除这条）」传空值 = 取消该条归并；非空 = 新增或改写映射
            for k, v in values.items():
                kk, vv = str(k).strip(), str(v or "").strip()
                if not kk:
                    continue
                if vv:
                    data["DEPT_MAPPING"][kk] = vv
                else:
                    data["DEPT_MAPPING"].pop(kk, None)
        elif section == "SALES_DEPT" and isinstance(values, list):
            # 二级单位（18 个销售部门）清单：页面逐行编辑，保存即生效
            data["SALES_DEPT"] = [str(x).strip() for x in values if str(x).strip()]
        elif section == "SORT_LISTS" and isinstance(values, dict):
            # 自定义排序清单 {清单名: [顺序取值]}：值兼容 数组 / 逗号顿号分隔文本；空名或空清单丢弃
            _sl = {}
            for _k, _v in values.items():
                _kk = str(_k).strip()
                if not _kk:
                    continue
                if isinstance(_v, list):
                    _arr = [str(x).strip() for x in _v]
                else:
                    _arr = [x.strip() for x in str(_v).replace("，", ",").replace("、", ",").replace("\n", ",").split(",")]
                _arr = [x for x in _arr if x]
                if _arr:
                    _sl[_kk] = _arr
            data["SORT_LISTS"] = _sl
        elif section == "TABLE_READ" and isinstance(values, dict):
            # 各表读取配置 {data_key: {sheet, skiprows, usecols}}：按 key 覆盖默认值；
            # 某 key 提交空对象/全空字段 = 该 key 回落默认值（合并基数是默认表，天然支持「恢复默认」）
            data["TABLE_READ"] = _apply_datasrc_table_read(
                {**TABLE_READ_DEFAULT, **_norm_table_read(values)})
        elif section == "DEPT_MAPPING_TARGETS":
            # 🔴 IT-344：这条原来**漏了** —— 下面的 `elif section in data and isinstance(values, dict)`
            #   只认字典，数组型的 DEPT_MAPPING_TARGETS 被整条跳过 → **配置文件里改了也不生效**
            #   （一直回落到内置默认 6 项）。原来因为保存侧会 500、根本写不进来，所以从没露出来；
            #   修掉 500 之后就立刻显形了（实测：提交 2 项，config.json 存的是 2 项，
            #   但界面拿到的还是内置 6 项）。空数组 = 回落到内置默认（与"键删掉回默认"的约定一致）。
            if isinstance(values, (list, tuple)):
                _arr = [str(x).strip() for x in values if str(x).strip()]
                if _arr:
                    data["DEPT_MAPPING_TARGETS"] = _arr
        elif section in data and isinstance(values, dict):
            data[section].update(values)
    return data


def get_effective():
    eff = _effective()
    eff["USER_SOURCES"] = get_user_sources()
    eff["FILE_RESOLVED"] = {k: _resolve_for_display(v, k) for k, v in eff["FILE_CONFIG"].items()}
    extra = [x for x in eff.get("CATEGORY_EXTRA", []) if x not in CATEGORY_ORDER]
    eff["CATEGORY_ORDER"] = list(CATEGORY_ORDER) + extra
    eff["CATEGORY_EXTRA"] = extra
    cat = eff["TABLE_CATEGORY"]
    eff["CATEGORIES"] = {k: cat.get(k, "") for k in cat}                                   # data_key → 类别
    eff["FILE_CATEGORY"] = {fk: next((cat.get(dk, "") for dk in dks if cat.get(dk)), "")
                            for fk, dks in FILE_KEY_TO_DATA.items()}
    eff["TABLE_NAME_OVERRIDES"] = eff.get("TABLE_NAME_OVERRIDES", {})
    eff["FILE_NAME_OVERRIDES"] = eff.get("FILE_NAME_OVERRIDES", {})
    return eff


def get_user_sources():
    """返回规范化的自定义数据源列表（data_key 去重且唯一）。供 loader 动态加载、前端/API 展示。"""
    eff = _effective()
    seen, out = set(), []
    for s in eff.get("USER_SOURCES") or []:
        n = _norm_user_source(s)
        if not n:
            continue
        dk = n["data_key"]
        while dk in seen:
            dk += "_"   # data_key 去重冲突时追加后缀，保证唯一
        if dk != n["data_key"]:
            n["data_key"] = dk
        seen.add(n["data_key"])
        out.append(n)
    return out


def save_user_config(update_sections):
    """把 {section: {key: value}} 写回 config.json（统一规范后存储）。"""
    over = _load_user_config()
    for section, values in update_sections.items():
        if section in ("BASE_PATH", "OUTPUT_BASE"):
            over[section] = values
        elif section == "AUTO_REFRESH_CACHE":
            over[section] = str(values).strip().lower() in ("1", "true", "yes", "on", "auto")
        elif section == "FILE_CONFIG":
            d = dict(over.get(section, {}))
            for k, v in values.items():
                d[k] = norm_rel_path(v)
            over[section] = d
        elif section == "TABLE_CATEGORY":
            # 配置中心传的是 file_key → 类别，展开成 data_key → 类别 存覆盖
            d = dict(over.get(section, {}))
            for fk, cat in values.items():
                for dk in FILE_KEY_TO_DATA.get(fk, []):
                    d[dk] = cat
            over[section] = d
        elif section == "CATEGORY_EXTRA":
            # 配置中心传的是自定义分类名单（纯字符串列表）
            over[section] = [x for x in values if isinstance(x, str) and x.strip()] \
                if isinstance(values, (list, tuple)) else values
        elif section == "USER_SOURCES":
            # 自定义原始表清单；以 name+path 为身份整体覆盖，去非法项
            over[section] = []
            for s in (values if isinstance(values, list) else []):
                n = _norm_user_source(s)
                if n:
                    over[section].append(n)
        elif section == "DEPT_MAPPING":
            # 部门归并表：空字符串表示「删除这条」，非空表示新增/改写
            d = dict(over.get(section, {}))
            for k, v in (values.items() if isinstance(values, dict) else []):
                kk = str(k).strip()
                if kk:
                    d[kk] = str(v or "").strip()
            over[section] = d
        elif section == "SALES_DEPT":
            # 二级单位（18 个销售部门）清单：逐行编辑，整列表覆盖
            over[section] = [str(x).strip() for x in values if str(x).strip()] \
                if isinstance(values, (list, tuple)) else list(SALES_DEPT)
        elif section == "SORT_LISTS":
            # 自定义排序清单：**整体替换**，不是合并。
            #   ⚠ IT-340 修的真 bug：原来它落进最后的 else 分支做 `d.update(values)`，
            #   于是「提交里没有这份清单」≠「把这份清单删掉」—— 键被合并留下来，永远删不掉。
            #   界面上那句「清空内容保存 = 删除该清单」（表单）与
            #   「数据结构里删掉这个键」（JSON）**都一直没兑现**（单测实测：删掉后重启仍在）。
            #   归一化规则与 `apply()` 里那份保持一致：接受数组 / 逗号顿号换行分隔文本，空名空清单丢弃。
            _sl = {}
            for _k, _v in (values.items() if isinstance(values, dict) else []):
                _kk = str(_k).strip()
                if not _kk:
                    continue
                if isinstance(_v, list):
                    _arr = [str(x).strip() for x in _v]
                else:
                    _arr = [x.strip() for x in str(_v).replace("，", ",").replace("、", ",")
                            .replace("\n", ",").split(",")]
                _arr = [x for x in _arr if x]
                if _arr:
                    _sl[_kk] = _arr
            over[section] = _sl
        elif section == "DEPT_MAPPING_TARGETS":
            # 🔴 IT-344 修 500：这是**数组**（目标部门清单），原来它落进最后的 else 分支做
            #   `d.update(values)` → `ValueError: dictionary update sequence element #0 has length 4;
            #   2 is required`（Python 把数组当"键值对序列"解析，字符串长度不是 2 就崩）。
            #   用户实测：「数据结构 → 全局口径」改完点保存 → 500，配置一个字都没写进去
            #   （该处保存会**整份提交**，必然包含这个键 → 也就是**每次都 500**）。
            #   这里明确成「整列表覆盖」，去空、去重、保持原顺序。
            if isinstance(values, (list, tuple)):
                _seen, _arr = set(), []
                for _x in values:
                    _s = str(_x).strip()
                    if _s and _s not in _seen:
                        _seen.add(_s)
                        _arr.append(_s)
                over[section] = _arr
            else:
                over[section] = list(over.get(section, DEPT_MAPPING_TARGETS))
        elif section in ("TABLE_NAME_OVERRIDES", "FILE_NAME_OVERRIDES"):
            # 配置中心「中文↔变量」自定义变量名：只保留非空覆盖
            d = {}
            for k, v in (values.items() if isinstance(values, dict) else []):
                vv = str(v).strip()
                if vv:
                    d[str(k)] = vv
            over[section] = d
        else:
            # 🔴 IT-344 加固：这里是「按字典合并」的语义（键→值），**不能无条件 update**。
            #   数组型 / 标量型的键走到这里会让整个保存请求 500（见上面 DEPT_MAPPING_TARGETS 那条）。
            #   规则：字典 → 与旧值合并（保留没提交的键）；其余类型 → 整体覆盖。
            if isinstance(values, dict):
                d = dict(over.get(section, {}))
                d.update(values)
                over[section] = d
            else:
                over[section] = values
    # IT-317：父目录已存在时 mkdir(exist_ok=True) 在 Python 3.13 下会抛 EEXIST → 先判一下
    if not CONFIG_PATH.parent.is_dir():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(over, ensure_ascii=False, indent=2), encoding="utf-8")
    return over


# ────────────────────────── 拼接模板（分类 / 模板复用） ──────────────────────────
# IT-363：configs 分类目录化 —— 「用户数据」类挪进子目录，configs 根只留两个迁移锚点文件：
#   datasource.json（表配置）/ config.json（全局口径）。迁移两条正路（《启动说明》第四节）
#   写的就是这两个文件，位置永远不动；其余按类型归档：
#   ai/（AI 端点与密钥）· canvas/（画布模板 / 老工作台模板 / 回收站）· profiles/（口径包）· load_profiles/（加载方案）
_CANVAS_CFG_DIR = PROJECT_DIR / "configs" / "canvas"
_AI_CFG_DIR = PROJECT_DIR / "configs" / "ai"
WB_TRASH_PATH = _CANVAS_CFG_DIR / "wb_trash.json"
CV_TPL_PATH = _CANVAS_CFG_DIR / "cv_templates.json"
AI_CFG_PATH = _AI_CFG_DIR / "ai_config.json"

# 老机器升级零手工：旧位置的文件启动时自动搬进新家（幂等——新旧都在时以新家为准，旧文件原样留着不删）。
#   新装机器（发布包零配置）本来就没有旧文件，这段直接跳过。
#   ⚠ IT-364：wb_templates.json（经典工作台模板）随下线功能一并清掉，不再迁移。
for _old, _new in (
    (PROJECT_DIR / "configs" / "ai_config.json", AI_CFG_PATH),
    (PROJECT_DIR / "configs" / "cv_templates.json", CV_TPL_PATH),
    (PROJECT_DIR / "configs" / "wb_trash.json", WB_TRASH_PATH),
):
    try:
        if _old.exists() and not _new.exists():
            _new.parent.mkdir(parents=True, exist_ok=True)
            _old.replace(_new)
    except Exception:
        pass    # 搬不动不阻塞启动；下次启动再试

# IT-364：画布「内置范例模板」（清洗 · 剔空+去重 / 清洗 · 去重+取前100）已清。
#   它们原先写死在程序里、且"始终保留"——用户删了模板刷新又冒出来，跟 IT-360 出厂表清单是
#   同一类"看见的不一定是真实的"问题。现在：没存过模板就是空列表；想学怎么用看《使用说明》。
#   （历史版本里的这两条范例可从 git 找回。）


def load_cv_templates():
    """读取画布流程模板数组；文件缺失/损坏时返回**空**（不现造范例——看见即真实）。"""
    if not CV_TPL_PATH.exists():
        return []
    try:
        arr = json.loads(CV_TPL_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    return arr if isinstance(arr, list) else []


def save_cv_templates(templates):
    """整组覆盖保存画布流程模板数组。"""
    templates = [t for t in (templates or []) if isinstance(t, dict)]
    CV_TPL_PATH.parent.mkdir(parents=True, exist_ok=True)
    CV_TPL_PATH.write_text(json.dumps(templates, ensure_ascii=False, indent=2), encoding="utf-8")
    return templates


# IT-364：拼接模板（wb_templates.json / load_join_templates / save_join_templates）已随经典工作台
#   一并清掉 —— 界面（IT-354）早就没有入口了，文件里的示例模板从没人用过，留着只会让人
#   以为「配置里还有一套必须管的模板」。真要恢复从 git 历史找这一段。


# 回收站：软删除的常用配置，可恢复/彻底删除（避免误删）
def load_trash():
    """读取回收站项列表；文件缺失/损坏时返回空。"""
    if not WB_TRASH_PATH.exists():
        return []
    try:
        items = json.loads(WB_TRASH_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    return items if isinstance(items, list) else []


def save_trash(items):
    """整组覆盖保存回收站项列表。"""
    items = [i for i in (items or []) if isinstance(i, dict)]
    WB_TRASH_PATH.parent.mkdir(parents=True, exist_ok=True)
    WB_TRASH_PATH.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return items


# ────────────────────────── 生效同步 ──────────────────────────
def apply_effective(_silent=False):
    """把生效配置同步到本模块及依赖模块全局，改配置后立即生效。"""
    eff = _effective()
    base, out = eff["BASE_PATH"], eff["OUTPUT_BASE"]
    datec, filec, dept = eff["DATE_CONFIG"], eff["FILE_CONFIG"], eff["DEPT_ORDER"]
    deptmap = eff.get("DEPT_MAPPING", dict(_default_dept_mapping))
    sales = eff.get("SALES_DEPT", list(SALES_DEPT))
    trd = eff.get("TABLE_READ", {}) or {}
    globals().update(BASE_PATH=base, OUTPUT_BASE=out, AUTO_REFRESH_CACHE=bool(eff.get("AUTO_REFRESH_CACHE", True)),
                     CACHE_FORMAT=eff.get("CACHE_FORMAT", CACHE_FORMAT),
                     CACHE_CLEAN_OLD=bool(eff.get("CACHE_CLEAN_OLD", True)),
                     CACHE_DIR_MODE=str(eff.get("CACHE_DIR_MODE", CACHE_DIR_MODE) or "central"),
                     CACHE_CENTRAL_DIR=str(eff.get("CACHE_CENTRAL_DIR", CACHE_CENTRAL_DIR)),
                     DATE_CONFIG=datec, FILE_CONFIG=filec, DEPT_ORDER=dept,
                     DEPT_MAPPING=deptmap, SALES_DEPT=sales, TABLE_READ=trd)
    _NAME_OVERRIDES["data"] = dict(eff.get("TABLE_NAME_OVERRIDES", {}))
    _NAME_OVERRIDES["file"] = dict(eff.get("FILE_NAME_OVERRIDES", {}))
    for modname in ("loader", "reporter", "utils"):
        m = sys.modules.get(modname)
        if m is not None:
            m.BASE_PATH = base
            m.OUTPUT_BASE = out
            m.AUTO_REFRESH_CACHE = bool(eff.get("AUTO_REFRESH_CACHE", True))
            m.CACHE_FORMAT = eff.get("CACHE_FORMAT", CACHE_FORMAT)
            m.CACHE_CLEAN_OLD = bool(eff.get("CACHE_CLEAN_OLD", True))
            m.DATE_CONFIG = datec
            m.FILE_CONFIG = filec
            m.DEPT_ORDER = dept
            m.DEPT_MAPPING = deptmap
            m.SALES_DEPT = sales
            m.TABLE_READ = trd
    globals().update(DERIVED_ENABLED=bool(eff.get("DERIVED_ENABLED", DERIVED_ENABLED)))
    return eff



DEFAULT_CONFIG = get_effective()
apply_effective()