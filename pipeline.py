# -*- coding: utf-8 -*-
"""管线编排：加载 / 派生 / 拼接 / 分析 的 DataFrame 流转与缓存。

所有中间表（原始 data 字典、宽表 wide、明细 t、报表 report）都缓存在模块级
SESSION 里，跨请求复用，避免每次请求重算。AI 接口本期只做脱敏 + 提示词模板，
不实际调用 DeepSeek。
"""
import io
import queue as _queue
import os
import json
import math
import re
import ast
import base64
import operator
import tempfile
import urllib.request
import multiprocessing as _mp
from datetime import datetime
from pathlib import Path
import numpy as np
import pandas as pd

# IT-201：开启 Copy-on-Write（CoW，pandas≥2.0）——兼顾「节点表零拷贝省内存」与「副本独立不污染源表」。
# IT-093 当初为省内存让复制节点共享源表引用（零拷贝），但共享对象会让下游就地改动反向污染源表（静默数据错误）。
# CoW 下 df.copy() 变成惰性浅拷贝：只复制元数据不搬数据，几乎零额外内存；只有真正修改某一列时才复制该列。
# 两全其美。已全量扫描确认项目内 0 处 inplace=True，CoW 无「链式赋值静默失效」风险。
try:
    pd.options.mode.copy_on_write = True
except Exception:
    pass

import config as cfg
from config import tbl_cn, col_cn, col_cn_list
from loader import DataLoader
from reporter import Reporter
from utils import read_excel_smart
import splitter as splitter_mod

# 运行时导入的本地表（拆分页「导入本地 Excel」等）的额外中文名覆盖
EXTRA_NAMES = {}

# 正则编译缓存（regex_filter 提速）：同 pattern+flags 只编译一次，超 200 条清空防膨胀
# _get_regex/_REGEX_CACHE 已迁至 methods.py（v757 拆分）
SESSION = {
    "loader": None,
    "reporter": None,
    "data": None,       # 原始 + 派生表 字典
    "wide": None,       # build_result 拼接宽表
    "t": None,          # build_dept_report 明细表
    "report": None,     # build_dept_report 报表
    "meta": {},         # 各表形状等元信息
    "_loaded": False,   # 真实数据是否已完整加载（导入的本地表不算，避免短路跳过加载）
    "_released": set(), # 已释放、可单独重载的源表 key（前端「只重载这一张」用）
}

# 前端轮询的加载/派生逐表进度（读 Excel / 重算派生时持续更新）
LOAD_PROGRESS = {
    "active": False, "phase": "load", "current": None,
    "index": 0, "total": 0,
}

class CalculatorCancelled(Exception):
    """用户在中途取消了计算（生成宽表 / 预览等）。"""


class JoinSizeError(ValueError):
    """拼接结果偏大（关联键存在重复值），需用户确认后继续。"""
    def __init__(self, rows, left_rows, right_rows, left_on, right_on):
        self.rows = rows
        self.left_rows = left_rows
        self.right_rows = right_rows
        self.left_on = left_on
        self.right_on = right_on
        super().__init__(
            f"拼接结果较大：{rows:,} 行（主表 {left_rows:,} 行 × 附表 {right_rows:,} 行，"
            f"关联键「{left_on}＝{right_on}」存在重复值）。是否继续？"
        )


def _check_cancel(cancel):
    """在计算循环里周期性调用：检查用户是否要求取消；是则抛出 CalculatorCancelled。
    同时极小 sleep 让出 GIL，使同一进程里的轮询/取消请求能及时被响应的请求线程处理。"""
    if cancel and cancel():
        raise CalculatorCancelled("计算已由用户取消")
    try:
        import time
        time.sleep(0)
    except Exception:
        pass


# IT-154：循环逐轮进度（单用户本地产物，模块级全局足够）。前端在 loop 计算期间轮询 /api/loop/progress。
# loop_progress/breakpoints/_do_breakpoint 已迁至 methods.py（v757 拆分，经 __getattr__ 转发）

def _collect_meta(data):
    meta = {}
    for k, v in data.items():
        if isinstance(v, pd.DataFrame):
            meta[k] = {**df_info(v), "kind": _frame_kind(k)}
        elif isinstance(v, dict):
            meta[k] = {"rows": len(v), "cols": 2, "is_dict": True, "kind": _frame_kind(k)}
    return meta


# ────────────────────────── 工具：DataFrame → JSON ──────────────────────────
def _native(v):
    if pd.isna(v):
        return None
    if isinstance(v, (np.integer, int)): return int(v)
    if isinstance(v, (np.floating, float)): return None if pd.isna(v) else (round(float(v), 4))
    if isinstance(v, (np.bool_, bool)): return bool(v)
    if isinstance(v, pd.Timestamp): return v.strftime("%Y-%m-%d")
    return str(v)


def df_info(df):
    cols = list(df.columns)
    return {
        "rows": int(df.shape[0]),
        "cols": len(cols),
        "columns": cols,
        "dtypes": {str(c): str(df[c].dtype) for c in cols},
    }


def df_preview(df, n=6, max_col=40):
    cols = list(df.columns)[:max_col]
    rows = []
    for _, row in df.head(n).iterrows():
        rows.append([_native(row[c]) for c in cols])
    return {"columns": cols, "rows": rows, "sample_rows": int(min(n, len(df)))}


def wide_page(page=1, per_page=20, max_col=120):
    """读会话内宽表的一段做服务端分页，供「整合宽表结果」翻页查看全部行。"""
    df = SESSION.get("wide")
    if df is None:
        return None
    total = int(df.shape[0])
    per_page = max(1, min(int(per_page or 20), 100))
    page = max(1, int(page or 1))
    cols = list(df.columns)[:max_col]
    start = (page - 1) * per_page
    rows = [[_native(row[c]) for c in cols]
            for _, row in df.iloc[start:start + per_page].iterrows()] if start < total else []
    return {"columns": cols, "rows": rows, "page": page, "per_page": per_page,
            "total": total, "pages": max(1, -(-total // per_page)), "cols": len(cols)}


# ── 计算预览的服务端分页缓存 ──
# 预览要在服务端整表算一次（多次翻页时不该每次重算），故把算好的结果帧按 token 缓存，
# 翻页只做 iloc 切片。低配场景：只留最近 2 份，避免占过多内存。
_PREVIEW_CACHE = {}
_PREVIEW_ORDER = []
_PREVIEW_MAX = 2
_PREV_TOK = 0


def _preview_token():
    global _PREV_TOK
    _PREV_TOK += 1
    return "pv%d" % _PREV_TOK


def _preview_rows_block(df, page, per_page, max_col=40):
    cols = list(df.columns)[:max_col]
    total = int(df.shape[0])
    start = (page - 1) * per_page
    rows = [[_native(row[c]) for c in cols]
            for _, row in df.iloc[start:start + per_page].iterrows()] if start < total else []
    return cols, rows


def _cache_preview(df, cols, has_agg):
    token = _preview_token()
    _PREVIEW_CACHE[token] = {"df": df, "cols": cols, "has_agg": has_agg}
    _PREVIEW_ORDER.append(token)
    while len(_PREVIEW_ORDER) > _PREVIEW_MAX:
        _PREVIEW_CACHE.pop(_PREVIEW_ORDER.pop(0), None)
    return token


def preview_page(token, page=1, per_page=20):
    """从缓存的结果帧里取某页（不重算），供预览翻页。"""
    ent = _PREVIEW_CACHE.get(token)
    if ent is None:
        raise ValueError("预览会话已过期，请重新点击节点")
    df = ent["df"]
    per_page = max(1, min(int(per_page or 20), 100))
    page = max(1, int(page or 1))
    total = int(df.shape[0])
    pages = max(1, -(-total // per_page))
    if page > pages:
        page = pages
    _cols, rows = _preview_rows_block(df, page, per_page)
    return {"rows": rows, "page": page, "per_page": per_page,
            "total": total, "pages": pages, "columns": ent["cols"], "has_agg": ent["has_agg"]}


def _as_df(v):
    """把内存里的值统一成 DataFrame。dict（人员/楼宇字典等）转成 键/值 两列表，便于预览/浏览/拆分。"""
    if isinstance(v, pd.DataFrame):
        return v
    if isinstance(v, dict):
        return pd.DataFrame(sorted(v.items(), key=lambda x: str(x[0])),
                            columns=["键", "值"])
    if isinstance(v, (list, tuple)):
        return pd.DataFrame(v)
    raise ValueError(f"暂不支持该数据类型: {type(v).__name__}")


def _resolve_frame(key):
    """把帧 key（含带后缀的 t_明细/report_报表/wide_宽表）解析成 DataFrame。
    内存中的 dict 字典表也会被转成 键/值 表返回。"""
    FRAME_SLOTS = {"report_报表": "report", "t_明细": "t", "wide_宽表": "wide"}
    slot = FRAME_SLOTS.get(key)
    if slot is not None:
        v = SESSION.get(slot)
    else:
        v = (SESSION.get("data") or {}).get(key)
    if v is None:
        return None
    return _as_df(v)


def _frame_columns(v):
    """给定原始内存值，返回它呈现为表时的列名清单（若转换失败返回空）。"""
    try:
        return list(_as_df(v).columns)
    except Exception:
        return []


def preview_table(table_key, n=10, max_col=60):
    """按表名取预览。dict 字典表自动转 键/值 表。"""
    df = _resolve_frame(table_key)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table_key)}」({table_key})，请先加载/生成")
    info = df_info(df)
    info["name"] = tbl_cn(table_key)
    info["key"] = table_key
    info["columns_cn"] = col_cn_list(info["columns"])
    return {"info": info, "preview": df_preview(df, n=n, max_col=max_col)}


def _apply_filters(df, filters):
    """把列级筛选逐条应用到 DataFrame。ignore_invalid=True 时跳过非法/未命中列，
    返回 (过滤后的 df, 已生效条数)。"""
    txt_ops = {"=": lambda s, v: s.astype(str) == str(v),
               "!=": lambda s, v: s.astype(str) != str(v),
               "contains": lambda s, v: s.astype(str).str.contains(str(v), case=False, na=False),
               "not_contains": lambda s, v: ~s.astype(str).str.contains(str(v), case=False, na=False)}
    num_ops = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
    miss = 0
    for f in filters:
        col = str(f.get("col") or "")
        if not col or col not in df.columns:
            miss += 1
            continue
        op = f.get("op")
        s = df[col]
        if op in num_ops:
            try:
                num = float(f.get("value"))
            except (TypeError, ValueError):
                miss += 1
                continue
            num_s = pd.to_numeric(s, errors="coerce")
            keep = num_ops[op](num_s, num)
        elif op in txt_ops:
            keep = txt_ops[op](s, f.get("value"))
        elif op == "empty":
            keep = s.isna() | (s.astype(str).str.strip() == "")
        elif op == "not_empty":
            keep = ~(s.isna() | (s.astype(str).str.strip() == ""))
        else:
            miss += 1
            continue
        df = df[keep].copy()
    return df, miss


class TableNotLoaded(ValueError):
    """表「还没读进内存」—— 这是**正常状态**，不是用户把名字写错了。

    IT-333 背景：数据源页左栏一张表可能登记了多个 data_key，前端要逐个探测
    「哪个 key 这次真的在内存里」。未加载是完全预期的情况，从前一律 400，
    于是浏览器控制台每次都刷一片红色 Failed to load resource，看着像系统坏了。
    现在把它单独抛出来，路由层可以按调用方的意图回 200 + not_loaded。
    """


def browse_table(table_key, search=None, show_cols=None, sort_by=None, sort_desc=False,
                 page=0, page_size=50, search_rows=200000, filters=None, sorts=None):
    """表格浏览：支持 列级筛选(filters) / 关键字搜索(search) / 显示列选择 / 多列排序(sorts) / 分页。
    filters: [{col, op, value}]；op ∈ contains, =, !=, >, <, >=, <=, empty, not_empty。
    sorts:   [{col, asc}]，按顺序多列排序（升/降逐列指定）。
    用于在页面上对标原始数据做筛选比对。"""
    df = _resolve_frame(table_key)
    if df is None:
        raise TableNotLoaded(f"找不到表「{tbl_cn(table_key)}」({table_key})，请先加载/生成")
    total = int(df.shape[0])
    # 显示列选择（仅隐藏前端不需要看的列，不改数据本体）
    if show_cols:
        keep = [c for c in df.columns if str(c) in {str(s) for s in show_cols}]
        if keep:
            df = df[keep]
    # 列级筛选（先于关键字搜索）
    df, filter_miss = _apply_filters(df, filters or [])
    cols = list(df.columns)
    cols_cn = col_cn_list(cols)
    truncated = False
    if search:
        needle = str(search)
        text_cols = [c for c in df.columns if str(df[c].dtype) in ("object", "category")]
        if text_cols:
            window = df.head(search_rows)
            if len(window) < len(df):
                truncated = True
            mask = window[text_cols].astype(str).apply(
                lambda s: s.str.contains(needle, case=False, na=False)).any(axis=1)
            df = window[mask]
        else:
            df = df.iloc[:0]
    # 多列排序：sorts=[{col,asc}...] 逐列指定升/降；等价单列时可省略
    if sorts:
        scols, sasc = [], []
        for s in sorts:
            if isinstance(s, dict) and s.get("col") and s["col"] in df.columns:
                scols.append(s["col"]); sasc.append(bool(s.get("asc", True)))
        if scols:
            df = df.sort_values(scols, ascending=sasc, na_position="last")
    elif sort_by and sort_by in df.columns:
        df = df.sort_values(sort_by, ascending=not sort_desc, na_position="last")
    matched = int(df.shape[0])
    page_size = max(1, min(int(page_size or 50), 500))
    page = max(0, int(page or 0))
    start, end = page * page_size, (page + 1) * page_size
    rows = [[_native(v) for v in r] for _, r in df.iloc[start:end].iterrows()]
    return {
        "table": table_key, "name": tbl_cn(table_key),
        "total": total, "matched": matched, "pages": max(1, -(-matched // page_size)),
        "page": page, "page_size": page_size, "search_truncated": truncated,
        "filter_miss": filter_miss,
        "columns": cols, "columns_cn": cols_cn, "rows": rows,
    }


# ────────────────────────── 1. 加载 Load ──────────────────────────
# 最近一次 load_all 的路径：full 全量 / restore 只恢复释放表 / cache 命中缓存
LAST_LOAD_MODE = {"mode": "cache", "restored": []}


def load_all(verbose=True, force=False):
    """加载全部原始表 + 生成派生表（全链路第一步）。已加载则跳过。
    force=True 时无视 CSV 缓存，强制重读原始 Excel。
    若只释放了部分源表（_released 非空），点「开始加载」只恢复这些表，不做全量重读。
    期间持续更新 LOAD_PROGRESS 供前端轮询展示「正在读取哪张表」。"""
    if SESSION.get("_loaded") and not force:
        LAST_LOAD_MODE.update(mode="cache", restored=[])
        return SESSION["meta"]
    released = SESSION.get("_released") or set()
    if released and not force and SESSION.get("data") is not None:
        # 只释放了部分源表：点「开始加载」只恢复这些表（纯恢复路径，不强读 Excel、跳过派生重算）
        reload_tables(list(released))
        LAST_LOAD_MODE.update(mode="restore", restored=list(released))
        return SESSION["meta"]
    cfg.apply_effective()
    loader = DataLoader(cfg.BASE_PATH, force=force)
    m = loader._loader_map()
    LOAD_PROGRESS.update(active=True, phase="load", current=None, index=0, total=len(m))
    try:
        data = loader.load_all(force=force, progress=LOAD_PROGRESS)
        LOAD_PROGRESS.update(phase="derive", current="正在重算派生表", index=0,
                             total=len(_DERIVE_ORDER))
        # IT-269：派生分析（7 张派生表）默认关闭——新用户表结构/列名都不匹配，强跑只会报错；
        # 需要的派生结果改由「工具 → 脚本」自己生成。老用户在配置中心把 DERIVED_ENABLED 打开即可恢复。
        if getattr(cfg, "DERIVED_ENABLED", False):
            derive_all(data, progress=LOAD_PROGRESS, failed=getattr(loader, "failed", None))
        else:
            print("[load] 派生分析已关闭（cfg.DERIVED_ENABLED=False）——如需 7 张派生表，请在配置中心打开，或用工具脚本生成")
    finally:
        LOAD_PROGRESS.update(active=False)
    # 保留会话内导入/剪贴板的本地表（加载会重建 data，但这些表不应被冲掉）；用户主动释放过的除外
    for imp_k, imp_v in (SESSION.get("data") or {}).items():
        if str(imp_k).startswith(("import_", "clip_")) and imp_k not in data \
                and imp_k not in (SESSION.get("_freed") or set()):
            data[imp_k] = imp_v
    data = ensure_rowid_all(data)   # IT-183：加载的每张源表默认带全局 RowID
    SESSION.update(loader=loader, reporter=Reporter(data), data=data,
                   wide=None, t=None, report=None)
    SESSION["meta"] = _collect_meta(data)
    SESSION["_loaded"] = True
    SESSION["_released"] = set()   # 全量加载后，之前释放的源表都已恢复
    LAST_LOAD_MODE.update(mode="full", restored=[])
    return SESSION["meta"]


def state():
    # has_data 要按「实际有没有表」算，不能只看容器建没建过（IT-313）：
    #   _ds_register / free_tables 会把 SESSION["data"] 落成一个空字典 {}，
    #   用 `is not None` 判断就会误报「已加载」——顶栏亮绿标、加载页把欢迎态换成"已加载清单"，
    #   实际一张表都没有。空字典 == 没有数据。
    has_data = bool(SESSION["data"])
    return {
        "has_data": has_data,
        "has_wide": SESSION["wide"] is not None,
        "has_analyzed": SESSION["report"] is not None,
        "table_shape": {k: (v.get("rows"), v.get("cols")) for k, v in SESSION["meta"].items()} if has_data else {},
    }


def memory_stats():
    """内存占用看板：进程总内存 + 各表内存占用（按大小降序），供加载页释放优化参考。"""
    # Review(v665)：必须先快照。导入大文件时后台线程会往 SESSION["data"] 里写表，
    #   直接迭代原 dict 会抛 "dictionary changed size during iteration" → 顶栏内存看板偶发 500。
    data = dict(SESSION.get("data") or {})
    tables, total_tbl = [], 0.0
    for k, v in data.items():
        mb = 0.0
        if hasattr(v, "memory_usage"):
            try:
                mb = float(v.memory_usage(deep=True).sum()) / 1024 / 1024
            except Exception:
                mb = 0.0
        total_tbl += mb
        shape = getattr(v, "shape", (0, 0))
        tables.append({"key": k, "name": tbl_cn(k), "mb": round(mb, 2),
                       "rows": int(shape[0]) if shape else 0,
                       "cols": int(shape[1]) if len(shape) > 1 else 0})
    tables.sort(key=lambda x: -x["mb"])
    proc_mb = 0.0
    try:
        import psutil
        proc_mb = float(psutil.Process(os.getpid()).memory_info().rss) / 1024 / 1024
    except Exception:
        pass
    return {"process_mb": round(proc_mb, 1), "tables_mb": round(total_tbl, 1),
            "count": len(tables), "tables": tables}


# ────────────────────────── 2. 派生 Derive ──────────────────────────
# 派生表的实际生成顺序（用于逐表进度展示）
_DERIVE_ORDER = ["income_table_26_group", "income_table_25_group", "visit_log_25",
                 "visit_log_26", "high_level_visit_2026", "account_dict", "business_dict"]

# ── IT-406：派生编排从 analyzer 类搬进 pipeline（analyzer 退场最后一段）──────────────
# 口径实现都在 scripts/lib/*.py，「编排」（先算什么、依赖哪几张源表）就地放这里，
_DERIVE_NEED = ["income_table_26", "income_table_25", "visit_log_2025", "visit_log_2026",
                "high_level_visit_2026", "account_manager", "business_manager"]


def _cal_key(key, fn=None):
    """按「口径键」取工具库脚本的实现（IT-456 / v750）。

    编排里**不再写脚本文件名** —— 「键 → 脚本」的映射只住 `scripts/lib/_registry.json`，
    而「改名」功能本来就会同步注册表 ⇒ 改脚本名 / 挪脚本 / 删脚本**都不用碰代码**。
    （改前这里是「**按脚本文件名**取实现」的写法：脚本一改名，
      编排就静默失效 —— 要等重启后 py 节点口径/派生预设消失才显形。）

    key：`_registry.json` 的 `calibers` 键（如 `build_income_group`）。
    fn ：可选，覆盖注册表那条的 `impl`（默认用注册表里的 `impl`，再兜底 `_impl`）。
    取不到直接抛**中文**错误 —— 别把 None 当函数调（那样报错指不到根因）。
    """
    ent = _CAL_SCRIPT.get(key)
    if not ent:
        raise RuntimeError(
            f"取不到口径「{key}」：scripts/lib/_registry.json 里没有这条（或它对应的脚本已被删）。"
            "请在「6 工具 → 脚本库」确认脚本还在，并核对该口径的 script 字段。")
    script, impl = ent[0], (fn or ent[1] or "_impl")
    if not _reg_script_ok(script):
        raise RuntimeError(
            f"口径「{key}」对应的脚本「{script}」不在 scripts/lib/ 里了 —— 请确认它没被移走或改名。")
    import scripts_lib as _sl
    f = _sl.lib_impl(script, impl)
    if not callable(f):
        raise RuntimeError(f"脚本「{script}」里没有 {impl}()，口径「{key}」取不到实现。")
    return f


def _derive_income_group(data, year_marker):
    """收入聚合：三类主业分类映射表（core_business_info）从 data 取后传给脚本。"""
    cbi = data.get("core_business_info")
    if cbi is None:
        raise RuntimeError("未找到「核心产品分类」表（core_business_info），无法算三类主业分类")
    month = cfg.income_month(year_marker)[0] or "0000"
    return _cal_key("build_income_group")(data[f"income_table_{year_marker}"], month, cbi)


def _derive_dicts(data):
    """重建客户经理 / 楼宇经理字典（C全工号 → 4A 账号）。"""
    data["account_dict"] = data["account_manager"].set_index("C全工号")["4A"].to_dict()
    data["business_dict"] = data["business_manager"].set_index("C全工号")["4A"].to_dict()


def derive_all(data, progress=None, failed=None):
    """一次性生成所有派生数据（原 CustomerAnalyzer.process_all，IT-406 搬进 pipeline）。
    progress：可选 dict，每生成一个派生表前写入 {current, index, total}。
    failed：可选 dict（loader.failed），派生所需源表缺失时用它给出「为什么没读到」的原因。"""
    # 派生依赖的源表：缺任何一张都算不出来 —— 提前给出可读报错，别再抛裸 KeyError（IT-247）
    _miss = [k for k in _DERIVE_NEED if k not in data]
    if _miss:
        _lines = [f"{k}：{(failed or {}).get(k, '未加载（不在本次已加载表内）')}" for k in _miss]
        raise ValueError("派生所需源表没读到，已中止加载（其余表不受影响）：\n"
                         + "\n".join("· " + x for x in _lines)
                         + "\n→ 到「配置中心 → 数据源路径」核对这些表的路径 / 文件名（点右侧「解析路径」看实际找的是哪个文件），改完再点「开始加载」。")
    print("=" * 50)
    print("开始处理派生数据...")
    steps = ["income_table_26_group", "income_table_25_group", "visit_log_25",
             "visit_log_26", "high_level_visit_2026", "account_dict", "business_dict"]

    def _tick(name):
        if progress:
            progress.update(phase="derive", current=name,
                            index=steps.index(name) + 1, total=len(steps))

    # 1/7 收入聚合表：把收入明细按集团编号聚合，算各类收入合计
    #   IT-344：月份来自 income_month()（按登记的文件名认，当期最新月 / 对比年同期同月）。
    _tick("income_table_26_group")
    print("  [1/7] 收入聚合表...")
    data["income_table_26_group"] = _derive_income_group(data, "26")
    print(f"        → income_table_26_group: {len(data['income_table_26_group'])}行")
    data["income_table_25_group"] = _derive_income_group(data, "25")
    print(f"        → income_table_25_group: {len(data['income_table_25_group'])}行")

    # 2/7 拜访日志清洗：提取关键字段、计算总监陪访等
    _tick("visit_log_25")
    print("  [2/7] 拜访日志清洗（2025）...")
    data["visit_log_25"] = _cal_key("process_visit_log")(data["visit_log_2025"])
    print(f"        → visit_log_25: {len(data['visit_log_25'])}行")
    _tick("visit_log_26")
    print("  [3/7] 拜访日志清洗（2026）...")
    data["visit_log_26"] = _cal_key("process_visit_log")(data["visit_log_2026"])
    print(f"        → visit_log_26: {len(data['visit_log_26'])}行")

    # 4/6 高质量拜访原地清洗（直接覆盖原始表）
    _tick("high_level_visit_2026")
    print("  [4/6] 高质量拜访清洗...")
    data["high_level_visit_2026"] = _cal_key("process_visit_log_new")(data["high_level_visit_2026"])
    print(f"        → high_level_visit_2026: {len(data['high_level_visit_2026'])}行")

    # 5~6/6 人员字典（C全工号 → 4A账号）
    _tick("account_dict")
    print("  [5/6] 客户经理字典...")
    data["account_dict"] = data["account_manager"].set_index("C全工号")["4A"].to_dict()
    print(f"        → account_dict: {len(data['account_dict'])}条")
    _tick("business_dict")
    print("  [6/6] 楼宇经理字典...")
    data["business_dict"] = data["business_manager"].set_index("C全工号")["4A"].to_dict()
    print(f"        → business_dict: {len(data['business_dict'])}条")

    print("=" * 50)
    print("派生数据处理完成")
    return data


def derive_some(data, *data_keys, progress=None):
    """改了某个原始表后，只重算受影响的派生数据（原 CustomerAnalyzer.process，IT-406 搬进 pipeline）。
    用法：loader.reload("income_table_26") 之后调 derive_some(data, "income_table_26")"""
    total = len(data_keys)
    for i, key in enumerate(data_keys, 1):
        if progress:
            progress.update(phase="derive", current=f"派生·{key}", index=i, total=total)

        if key == "income_table_26":
            data["income_table_26_group"] = _derive_income_group(data, "26")
            print(f"  ✅ {key} → income_table_26_group（{len(data['income_table_26_group'])}行）")

        elif key == "income_table_25":
            data["income_table_25_group"] = _derive_income_group(data, "25")
            print(f"  ✅ {key} → income_table_25_group（{len(data['income_table_25_group'])}行）")

        # 产品分类表变了 → 两张收入聚合表都要重算
        elif key == "core_business_info":
            data["income_table_26_group"] = _derive_income_group(data, "26")
            data["income_table_25_group"] = _derive_income_group(data, "25")
            print(f"  ✅ {key} → income_table_26_group（{len(data['income_table_26_group'])}行）")
            print(f"  ✅ {key} → income_table_25_group（{len(data['income_table_25_group'])}行）")

        elif key == "visit_log_2025":
            data["visit_log_25"] = _cal_key("process_visit_log")(data["visit_log_2025"])
            print(f"  ✅ {key} → visit_log_25（{len(data['visit_log_25'])}行）")

        elif key == "visit_log_2026":
            data["visit_log_26"] = _cal_key("process_visit_log")(data["visit_log_2026"])
            print(f"  ✅ {key} → visit_log_26（{len(data['visit_log_26'])}行）")

        elif key == "high_level_visit_2026":
            data["high_level_visit_2026"] = _cal_key("process_visit_log_new")(data["high_level_visit_2026"])
            print(f"  ✅ {key} → high_level_visit_2026（{len(data['high_level_visit_2026'])}行）")

        # 人员表变了 → 重建字典
        elif key == "account_manager":
            _derive_dicts(data)
            print(f"  ✅ {key} → account_dict（{len(data['account_dict'])}条）")
            print(f"  ✅ {key} → business_dict（{len(data['business_dict'])}条）")

        elif key == "business_manager":
            data["business_dict"] = data["business_manager"].set_index("C全工号")["4A"].to_dict()
            print(f"  ✅ {key} → business_dict（{len(data['business_dict'])}条）")

        else:
            print(f"  ⏭️ {key} 无派生数据，跳过")

    print(f"process 完成：{data_keys}")
    return data


def _frame_kind(key):
    """表类型标记：source 原始数据 / derive 派生表 / import 本地导入 / clip 剪贴板 /
    ana 分析表 / wide 宽表 / report 报表明细 / tool 工具生成表（客情、拜访处理等）。"""
    k = str(key)
    if k in _DERIVE_ORDER or k.startswith("derive_"):
        return "derive"
    if k.startswith("import_"):
        return "import"
    if k.startswith("clip_"):
        return "clip"
    if k.startswith("ana_"):
        return "ana"
    if k == "wide_宽表":
        return "wide"
    if k in ("report_报表", "t_明细"):
        return "report"
    if k.startswith("kq_") or k.startswith("visit_表"):
        return "tool"
    # IT-166 节点生成表：画布 JOIN / 物化 / Python 脚本节点的结果独立归组
    #（join_/wf_/py_result 兼容历史，node_<id> 为节点稳定 key 的主格式）
    if k.startswith(("join_", "wf_", "py_result", "node_")):
        return "node"
    return "source"

DERIVE_REGISTRY = [
    {"key": "process_all", "name": "全量派生", "desc": "一键重算收入聚合、拜访清洗、人员字典等全部派生表"},
    {"key": "income_table_26_group", "name": "26年收入聚合", "desc": "收入明细→按集团编号聚合（业务种类 + 各类收入合计）"},
    {"key": "income_table_25_group", "name": "25年收入聚合", "desc": "收入明细→按集团编号聚合"},
    {"key": "visit_log_25", "name": "25年拜访清洗", "desc": "普通拜访日志清洗（总监协访、脱敏）"},
    {"key": "visit_log_26", "name": "26年拜访清洗", "desc": "普通拜访日志清洗"},
    {"key": "high_level_visit_2026", "name": "26年高质量拜访清洗", "desc": "高质量拜访计划清洗（领导参与）"},
    {"key": "account_dict", "name": "客户经理字典", "desc": "C全工号→4A 映射"},
    {"key": "business_dict", "name": "楼宇经理字典", "desc": "C全工号→4A 映射"},
]


def derive_run(keys=None):
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    targets = list(keys) if keys else list(_DERIVE_ORDER)
    LOAD_PROGRESS.update(active=True, phase="derive", current=None, index=0, total=len(targets))
    try:
        if not keys:
            derive_all(data, progress=LOAD_PROGRESS)
        else:
            derive_some(data, *keys, progress=LOAD_PROGRESS)
    finally:
        LOAD_PROGRESS.update(active=False)
    SESSION["meta"] = _collect_meta(data)
    return {"derived": [k for k in data if k.startswith(("income", "visit_", "high_"))]}


def load_progress():
    """返回当前加载/派生进度，供前端轮询。"""
    return dict(LOAD_PROGRESS)


def reload_tables(data_keys):
    """单表增量刷新（对应 jupyter 的 refresh()）：只重读个别原始表并按需联动派生。
    与 load_all 不同，不重新加载全部 Excel。返回刷新后的 meta。"""
    if SESSION["data"] is None:
        raise RuntimeError("请先加载数据（Load）后再刷新单表")
    if not data_keys:
        raise ValueError("未指定要刷新的表")
    loader = SESSION["loader"] or DataLoader(cfg.BASE_PATH)
    data = SESSION["data"]
    total = len(data_keys)
    LOAD_PROGRESS.update(active=True, phase="reload", current=None, index=0, total=total)
    try:
        old_force = loader.force
        # 纯恢复「已释放」的源表：派生表仍在内存且未变，跳过重算避免依赖缺失报错；
        # 且不强读 Excel（源文件可能只有 CSV 缓存），用缓存即可
        released = SESSION.get("_released") or set()
        restoring = bool(released & set(data_keys))
        if not restoring:
            loader.force = True          # 单表刷新 = 强制重读该表真实 Excel，拿到最新文件
        try:
            loader.reload(*data_keys)
        finally:
            loader.force = old_force
        if not restoring:
            derive_all(data, progress=LOAD_PROGRESS)
    finally:
        LOAD_PROGRESS.update(active=False)
    SESSION["data"] = ensure_rowid_all(data)   # IT-183：刷新结果同样带 RowID
    if SESSION["loader"] is None:
        SESSION["loader"] = loader
    SESSION["wide"] = SESSION["t"] = SESSION["report"] = None   # 底层变了，旧产物作废
    SESSION["meta"] = _collect_meta(data)
    # 重载成功的源表从「已释放」清单移除（前端释放区自动消失）
    SESSION.setdefault("_released", set()).difference_update(data_keys)
    return {"meta": SESSION["meta"], "refreshed": list(data_keys)}


# ────────────────────────── 3. 拼接 Join ──────────────────────────
# 复刻 notebook「139 数据匹配」真实拼接链：major_customer_139 为基表，逐个
# 左连 要客层级 / 高质量拜访 / 商机 / 25·26收入 / 公开市场 / 客户经理信息。
_JOIN_STEPS = [
    ("要客层级", "major_customer_all[P码,要客层级]"),
    ("高质量拜访", "high_level_visit_2026"),
    ("商机", "opportunity_cb/jf"),
    ("25年收入", "income_table_25_group"),
    ("26年收入", "income_table_26_group"),
    ("公开市场25", "public_tender_25"),
    ("公开市场26", "public_tender_26"),
    ("客户经理信息", "customer_table"),
]


def _join_run_inline(main_df, data, a, keep_cols,
                     min_day_visit, min_day_opp, min_day_public25, min_day_public26):
    """宽表拼接口径（IT-406：口径一律直调工具库脚本，不再经 analyzer 实例）。
    v750：原「可编辑脚本 user_scripts/宽表拼接_build_result.py」已随该目录一起退役 ⇒ 这里即唯一实现。"""
    if keep_cols:
        cols = [c for c in keep_cols if c in main_df.columns]
        if not cols:
            raise ValueError(f"主表中没有所选保留列，实际列：{list(main_df.columns)[:15]}")
        if "P码" in main_df.columns and "P码" not in cols:
            cols = ["P码"] + cols
        main_df = main_df[cols]
    return (
        main_df
        .merge(data["major_customer_all"][["P码", "要客层级"]], how="left")
        .merge(_cal_key("get_effective_visit")(
            effective_visit=data["high_level_visit_2026"],
            min_day=min_day_visit[0], max_day=min_day_visit[1])[0], how="left")
        .merge(_cal_key("get_opportunity_table")(
            df_cb=data["opportunity_cb"], df_jf=data["opportunity_jf"],
            min_day=min_day_opp[0], max_day=min_day_opp[1])
            .rename(columns={"CO编号": "立户CO"}), how="left")
        .assign(去CO=lambda x: x["立户CO"].astype(str).str.replace(r"^CO:", "", regex=True))
        .merge(data["income_table_25_group"].rename(columns={"集团编号": "去CO"}), how="left")
        .merge(data["income_table_26_group"].rename(columns={"集团编号": "去CO"}), how="left")
        .merge(_cal_key("get_public_tender_table")(
            public_tender_table=data["public_tender_25"],
            min_day=min_day_public25[0], max_day=min_day_public25[1])
            .rename(columns={"CO编号": "立户CO"}), how="left")
        .merge(_cal_key("get_public_tender_table")(
            public_tender_table=data["public_tender_26"],
            min_day=min_day_public26[0], max_day=min_day_public26[1])
            .rename(columns={"CO编号": "去CO"}), how="left")
        .merge(data["customer_table"], how="left")
        .assign(数据生成时间=datetime.now().strftime("%Y%m%d"))
    )


def join_run(main_table="major_customer_139", keep_cols=None,
             min_day_visit=("2026-01-01", "2026-07-31"),
             min_day_opp=("2025-01-01", "2026-07-31"),
             min_day_public25=("2025-01-01", "2025-12-31"),
             min_day_public26=("2026-01-01", "2026-07-31")):
    data = SESSION.get("data")
    if data is None:
        raise RuntimeError("请先加载数据（Load）")
    # 主表支持 "file:<路径>"：直接读本地文件，其余 8 张源表仍需内存已加载
    if main_table and str(main_table).startswith("file:"):
        main_df = _read_table_file(str(main_table)[5:])
    elif main_table in data:
        main_df = data[main_table]
    else:
        raise ValueError(f"找不到主表 {main_table}，可选: {list(data)}")
    # None（未传）→ 用真实链路默认日期
    min_day_visit = min_day_visit or ("2026-01-01", "2026-07-31")
    min_day_opp = min_day_opp or ("2025-01-01", "2026-07-31")
    min_day_public25 = min_day_public25 or ("2025-01-01", "2025-12-31")
    min_day_public26 = min_day_public26 or ("2026-01-01", "2026-07-31")
    # IT-406：宽表拼接已直调工具库脚本（不再需要 analyzer 实例）；派生分析关闭时派生表不存在，
    #   直接按「派生表在不在」给人话提示（原来靠 analyzer 是否为 None 判断）。
    if "income_table_26_group" not in data or "high_level_visit_2026" not in data:
        raise ValueError("宽表拼接依赖派生分析的结果（收入聚合 / 高质量拜访等），而派生分析当前是关闭的"
                         "（config.DERIVED_ENABLED=False）。请到配置中心把它打开后重新加载，"
                         "或用「6 工具 → 脚本」生成所需数据。")
    # v750：原先这里会先试「可编辑脚本 user_scripts/宽表拼接_build_result.py」（IT-231），
    #   缺失才回退内置 —— 而 user_scripts/ 已于 v748 退役、该脚本已归档 ⇒ 那段是**永远走不到的死分支**
    #   （每次都在 os.path.isfile 处返回 None）。本次连同 `_load_wide_script()` 一并清掉，
    #   行为完全不变（此前实际执行的就是下面这一句）。
    wide = _join_run_inline(main_df, data, None, keep_cols,
                            min_day_visit, min_day_opp, min_day_public25, min_day_public26)
    SESSION["wide"] = wide
    return {"info": df_info(wide), "preview": df_preview(wide),
            "steps": [s for _, s in _JOIN_STEPS],
            "note": f"已按 build_result 口径拼接 8 张表（主表 {main_table}{'，保留列 ' + str(keep_cols) if keep_cols else ''}）"}


def _col_types(df):
    """列类型 {列名: 'num'|'str'}——IT-278：前端需要知道哪些列是数值列（例：示例工作流要挑一个数值列做乘法），
    不能只靠列名猜（RowID 这种系统行号列的值是 "Row0" 文本，猜错会导致示例直接报错）。"""
    try:
        import pandas as _pd
        return {str(c): ("num" if _pd.api.types.is_numeric_dtype(df[c]) else "str") for c in df.columns}
    except Exception:                                             # noqa: BLE001
        return {}


def frames():
    """所有可用的表（DataFrame 层面）：原始+派生 + 拼接/分析产物，含 dict 字典表转表。每行给出列名 + 列类型。"""
    out = []
    for k, v in (SESSION.get("data") or {}).items():
        cols = _frame_columns(v)
        if not cols:
            continue
        rows = len(v) if isinstance(v, dict) else int(v.shape[0])
        out.append({"key": k, "name": tbl_cn(k), "rows": rows, "kind": _frame_kind(k),
                    "cols": len(cols), "columns": cols, "is_dict": isinstance(v, dict),
                    "col_types": ({} if isinstance(v, dict) else _col_types(v))})
    for key, slot in (("report_报表", "report"), ("t_明细", "t"), ("wide_宽表", "wide")):
        df = SESSION.get(slot)
        if df is not None:
            rt = cfg._RUNTIME_TABLE_NAMES.get(key)
            if rt:
                name = rt
            elif slot == "wide":
                name = "宽表（拼接结果）"
            else:
                name = f"{tbl_cn(key[:-3])}·{key.split('_')[-1]}"
            out.append({"key": key, "name": name, "kind": _frame_kind(key),
                        "rows": int(df.shape[0]), "cols": int(df.shape[1]),
                        "columns": list(df.columns), "col_types": _col_types(df)})
    return out


def rename_table(key, new_name):
    """为任意已存在表（含宽表/派生/导入）自定义中文显示名（变量名）。"""
    if not key:
        raise ValueError("缺少表 key")
    nm = str(new_name or "").strip()
    if not nm:
        raise ValueError("变量名不能为空")
    cfg.register_table_name(key, nm)
    return {"key": key, "name": tbl_cn(key)}


def join_generic(base, steps, edits=None):
    """通用拼接画布：base=起点表 key；steps=链式 [{table,left_on,right_on,how,prefix}]。
    每张表可选 prefix（避免列名冲突时加前戳）。edits 对结果做列编辑
    （rename 重命名列 / add 新增计算列，表达式仅支持 列名 + - * / % ** 与数字）。
    结果写入 SESSION["wide"]。
    """
    data = SESSION.get("data")
    if data is None:
        raise RuntimeError("请先加载数据（Load）")
    if base not in data:
        raise ValueError(f"找不到起点表 {base}，可选: {[k for k in data][:15]}")
    df = data[base]
    applied = []
    for s in steps:
        right_key = s.get("table")
        if right_key not in data:
            raise ValueError(f"找不到拼接表 {right_key}")
        right = data[right_key]
        left_on, right_on = s.get("left_on"), s.get("right_on")
        if not left_on or not right_on:
            raise ValueError(f"步骤缺失关联列：{right_key}")
        if left_on not in df.columns:
            raise ValueError(f"关联列 {left_on} 不在主表（当前列: {list(df.columns)[:15]}…）")
        if right_on not in right.columns:
            raise ValueError(f"关联列 {right_on} 不在表 {right_key}")
        how = s.get("how", "left")
        if s.get("prefix"):
            right = right.add_prefix(s["prefix"])
            right = right.rename(columns={s["prefix"] + right_on: right_on}) if (s["prefix"] + right_on) in right.columns else right
        # 关联列统一转字符串，避免 int/object 类型不一致导致 merge 失败（真实数据常见）
        df = df.copy()
        df[left_on] = df[left_on].astype(str).replace("nan", None)
        right = right.copy()
        # 连接前对该表加计算列（pre_edits 复用 _apply_edit 的安全求值）
        for pe in s.get("pre_edits") or []:
            right = _apply_edit(right, pe)
        right[right_on] = right[right_on].astype(str).replace("nan", None)
        before = set(df.columns)
        df = _guard_join(df, right, left_on, right_on, how=how)
        applied.append({"table": right_key, "left_on": left_on, "right_on": right_on, "how": how,
                        "new_cols": [c for c in df.columns if c not in before]})
    n_edit = 0
    if edits:
        for e in edits:
            df = _apply_edit(df, e)
            n_edit += 1
    SESSION["wide"] = df
    return {"info": df_info(df), "preview": df_preview(df),
            "applied": applied, "edited": n_edit,
            "note": f"通用画布拼接 {len(steps)} 步 → 宽表"}


def _apply_edit(df, e):
    """对拼接结果做单条列编辑（rename / add），add 用受限算术表达式（无注入风险）。"""
    action = e.get("action")
    if action == "rename":
        old, new = e.get("col"), e.get("to")
        if not old or not new:
            raise ValueError("重命名列需提供 原列名 与 新列名")
        if old not in df.columns:
            raise ValueError(f"待重命名列 {old} 不存在")
        if new in df.columns and new != old:
            raise ValueError(f"新列名 {new} 与现有列冲突")
        df[new] = df[old]
        if new != old:
            df = df.drop(columns=[old])
        return df
    if action == "add":
        col, expr = e.get("col"), e.get("expr")
        if not col or not expr:
            raise ValueError("新增列需提供 列名 与 计算公式")
        if not re.fullmatch(r"[A-Za-z_\u4e00-\u9fff0-9（）()]+", str(col)):
            raise ValueError("新列名只能使用 中文、字母、数字、下划线、括号")
        if col in df.columns:
            raise ValueError(f"列 {col} 已存在")
        series = _safe_eval(expr, df)
        df = df.copy()
        df[col] = series
        return df
    raise ValueError(f"未知编辑动作: {action}")


def _safe_eval(expr, df):
    """把受限表达式安全地作用于 DataFrame。

    支持：列名（含中文/空格/括号等特殊字符）、数字、+ - * / % **、比较（> < >= <= == !=）、
    逻辑（and / or / not）。列名在解析前按长度降序替换为占位符，避免特殊字符干扰语法，
    也避免短列名误替换长列名的子串。"""
    colnames = sorted(df.columns, key=len, reverse=True)
    placeholders = {}
    text = str(expr)
    for i, c in enumerate(colnames):
        ph = f"__COL{i}__"
        placeholders[ph] = c
        text = text.replace(c, ph)
    tree = ast.parse(text, mode="eval")

    def ev(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in placeholders:
                return df[placeholders[node.id]]
            raise ValueError(f"表达式引用了不存在的列或非法名: {node.id}")
        if isinstance(node, ast.BinOp):
            fn = {ast.Add: operator.add, ast.Sub: operator.sub,
                  ast.Mult: operator.mul, ast.Div: operator.truediv,
                  ast.Mod: operator.mod, ast.Pow: operator.pow}.get(type(node.op))
            if fn is None:
                raise ValueError(f"不支持的运算符: {type(node.op).__name__}")
            return fn(ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            s = ev(node.operand)
            return (-s) if isinstance(node.op, ast.USub) else s
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return ~ev(node.operand)
        if isinstance(node, ast.Compare):
            if len(node.ops) != 1 or len(node.comparators) != 1:
                raise ValueError("暂不支持链式比较，请拆成多个条件")
            op = {ast.Gt: operator.gt, ast.Lt: operator.lt,
                  ast.GtE: operator.ge, ast.LtE: operator.le,
                  ast.Eq: operator.eq, ast.NotEq: operator.ne}.get(type(node.ops[0]))
            if op is None:
                raise ValueError(f"不支持的比较运算符: {type(node.ops[0]).__name__}")
            return op(ev(node.left), ev(node.comparators[0]))
        if isinstance(node, ast.BoolOp):
            vals = [ev(v) for v in node.values]
            if isinstance(node.op, ast.And):
                out = vals[0]
                for v in vals[1:]:
                    out = out & v
                return out
            if isinstance(node.op, ast.Or):
                out = vals[0]
                for v in vals[1:]:
                    out = out | v
                return out
            raise ValueError(f"不支持的逻辑运算符: {type(node.op).__name__}")
        raise ValueError("表达式仅支持 列名 + 数字 与 + - * / % ** 及比较/逻辑运算")

    return ev(tree.body)


# _total_cell/_append_total_row 已迁至 methods.py（v757 拆分）
# ────────────── 方法工作台：星型拼接（主表 + 多附表，每表可套方法） ──────────────
# ═══ 94 个画布方法的实现已整体迁至 methods.py（v757）——apply_methods 经模块末尾
#    的 __getattr__ 惰性转发；本文件保留会话/编排/预览/AI 等职责。 ═══
def _all_frames():
    """返回所有可作为「匹配另一表」参考来源的 DataFrame 字典（原始表 + 派生/分析产物/宽表）。"""
    f = {}
    if SESSION.get("data"):
        for k, v in SESSION["data"].items():
            if isinstance(v, pd.DataFrame):
                f[k] = v
    for slot, key in (("t", "t_明细"), ("report", "report_报表"), ("wide", "wide_宽表")):
        v = SESSION.get(slot)
        if isinstance(v, pd.DataFrame):
            f[key] = v
    return f


# _cov/_sd 已迁至 methods.py（v757 拆分）
# ══════════════════════════════════════════════════════════════════════════════
# v748（IT-455）：**口径注册表搬进「脚本包」** —— 用户 2026-10-04 定的「C 方案」。
#   原先三张表硬编码在本文件里：`_PY_CALIBERS`（py 节点可用口径）/
#   `_CAL_SCRIPT`（口径名→脚本）/ `_DERIVE_PRESET`（画布派生预设）。硬编码有两个后果：
#     ① 脚本删了、表还在 ⇒ 界面上留一串「点了就报错」的死入口；
#     ② 外发包剔掉脚本目录后，那些政企口径名仍随代码泄露。
#   现在：三张表一律**读 `scripts/lib/_registry.json`**（与脚本同目录、同装卸），
#         并叠一层「**脚本文件真的在才注册**」的兜底。
#   ⇒ 删脚本 → 入口自动消失｜外发剔目录 → 界面全空｜新增 → 丢脚本 + 加一条 JSON。
# ══════════════════════════════════════════════════════════════════════════════
_SCRIPTS_LIB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "lib")
_REGISTRY_FILE = os.path.join(_SCRIPTS_LIB_DIR, "_registry.json")


def _load_registry():
    """读口径注册表；文件缺失/损坏一律返回空结构（外发版全空正是期望行为）。"""
    try:
        with open(_REGISTRY_FILE, encoding="utf-8") as _f:
            _d = json.load(_f)
        return _d if isinstance(_d, dict) else {}
    except Exception:                                       # noqa: BLE001
        return {}


_REGISTRY = _load_registry()
_REG_CALIBERS = _REGISTRY.get("calibers") or {}


def _reg_script_ok(fn):
    """口径所属脚本是否**真的在**脚本目录里 —— 不在就不注册（防死入口）。"""
    try:
        return bool(fn) and os.path.isfile(os.path.join(_SCRIPTS_LIB_DIR, str(fn)))
    except Exception:                                       # noqa: BLE001
        return False


# 派生口径注册表：target -> (口径名, param 键 -> 转换器)。口径都以 当前节点 DataFrame 为第一个位置参数。
#   v748 起由「脚本包」里的口径注册表生成（脚本不在就不注册）。
_DERIVE_PRESET = {}
for _t, _e in (_REGISTRY.get("derive_presets") or {}).items():
    try:
        _cb = (_e or {}).get("caliber")
        if _cb and _reg_script_ok((_REG_CALIBERS.get(_cb) or {}).get("script")):
            _DERIVE_PRESET[_t] = (_cb, (_e.get("params") or {}))
    except Exception:                                       # noqa: BLE001
        continue


# _do_pd_derive 已迁至 methods.py（v757 拆分）
def caliber_signatures():
    """口径签名映射 {口径名: "（…参数…）"}，供前端展示「传什么表/参数」。
    IT-406：口径的家在工具库脚本里 —— 这里反射脚本 `_impl` 的签名。
    仅反射签名，不加载数据、无副作用。"""
    import inspect
    out = {}
    names = list(_CAL_SCRIPT.keys()) + [fn for _cn, fn, _d, _a in _PY_CALIBERS]
    for nm in dict.fromkeys(names):
        fn = _cal_fn(nm)
        if not callable(fn):
            continue
        try:
            out[nm] = str(inspect.signature(fn))
        except Exception:
            continue
    return out


def derive_materialize(config):
    """按「派生方法」配置在服务端产出一张真实的新表并注册进 SESSION["data"]，返回其元数据。
    前端随后把它作为一张普通附表节点加入拼图（可继续加方法/设关联列/参与拼接）。
    config：{target, params, kvs, name, dsrcs, label}，其中 dsrcs = 输入源表列表（第一张为预设主表）。
    """
    config = config or {}
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    dsrcs = config.get("dsrcs") or []
    if isinstance(dsrcs, str):
        dsrcs = [s for s in (dsrcs.split(",") if dsrcs else [])]
    dsrcs = [s.strip() for s in dsrcs if s and str(s).strip()]
    if not dsrcs:
        d = (config.get("dsrc") or "").strip()
        if d:
            dsrcs = [d]
    if not dsrcs:
        raise ValueError("请先选择至少一张「输入表」作为派生方法的输入")
    m = {
        "target": config.get("target") or "",
        "params": config.get("params") or {},
        "kvs": config.get("kvs"),
        "name": (config.get("name") or "").strip(),
        "dsrcs": dsrcs,
    }
    out = _do_pd_derive(None, m, _all_frames())
    target = m["target"]
    if target == "custom":
        slug = (m.get("name") or "custom").replace(" ", "_") or "custom"
    else:
        slug = _DERIVE_PRESET.get(target, ("derive", None))[0]
    base = f"derive_{slug}"
    key, n = base, 1
    while key in data:
        n += 1
        key = f"{base}_{n}"
    data[key] = out
    lbl = (config.get("label") or "").strip() or f"派生·{slug}"
    cfg.register_table_name(key, lbl)
    cols = list(out.columns)
    return {"key": key, "name": lbl, "columns": cols, "columns_cn": col_cn_list(cols),
            "rows": int(out.shape[0]), "cols": int(out.shape[1])}


def indicator_materialize(config):
    """「指标区」：选一张长表 + 按某列分组（如部门），按「指标清单」逐条算出各指标 → 产出指标宽表并
    注册进 SESSION["data"]，供下载 / 交给 AI 分析。与拼接画布解耦、独立于 main/children 节点。
    config：{source, by, inds}。
      source：输入长表 key（默认 wide_宽表）
      by：分组列；inds：指标清单，每条 {name, kind, col?, op?, val?, num?, den?}
        kind: count      = 本组行数（家数）
              count_if   = 本组内某列满足某条件 的行数（家数）  需 col/op/val（如 拜访>5 家数）
              sum        = 某数值列求和（组内）
              mean       = 某数值列均值（组内）
              ratio      = 前两个已生成指标列的商（占比）       需 num/den
    结果表列 = [by, ...指标清单 name]。"""
    config = config or {}
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    src = (config.get("source") or "").strip() or "wide_宽表"
    df = _resolve_frame(src)
    if df is None or not isinstance(df, pd.DataFrame):
        raise ValueError(f"找不到输入长表「{src}」，请先在上方拼出长表")
    by = (config.get("by") or "").strip()
    if not by or by not in df.columns:
        avail = "、".join(str(c) for c in df.columns[:20])
        raise ValueError(f"分组列「{by or '(空)'}」不在长表中；可用的列：{avail or '(无)'}")
    inds = [i for i in (config.get("inds") or []) if i and (i.get("name") or "").strip() and i.get("kind")]
    if not inds:
        raise ValueError("请至少配置一个指标（如 公司家数 / 收入合计 / 占比）")

    def _cmp(col, op, val):
        s = df[col]
        try: v = float(val)
        except (TypeError, ValueError): v = val
        try:
            if s.dtype.kind in "fiu": s = s.astype(float); v = float(v)
        except (TypeError, ValueError): pass
        if op == ">=": return s >= v
        if op == "<=": return s <= v
        if op == "<": return s < v
        if op == "==": return s == v
        if op == "!=": return s != v
        return s > v

    g = df.groupby(by)
    keys = list(g.size().index)
    out = pd.DataFrame({by: keys})
    name_pos = {}
    ops = {">", ">=", "<", "<=", "==", "!="}
    for ind in inds:
        name = str(ind["name"]).strip(); kind = ind["kind"]
        if kind == "count":
            series = g.size()
            out[name] = out[by].map(lambda k: int(series.get(k, 0)))
        elif kind == "count_if":
            col = (ind.get("col") or "").strip(); op = ind.get("op") or ">"; val = ind.get("val")
            if col not in df.columns or op not in ops:
                raise ValueError(f"条件指标「{name}」缺列/条件：需要 col + op(>,>=,<,<=,==,!=) + val")
            cnt = df[_cmp(col, op, val)].groupby(by).size()
            out[name] = out[by].map(lambda k: int(cnt.get(k, 0)))
        elif kind in ("sum", "mean"):
            col = (ind.get("col") or "").strip()
            if col not in df.columns:
                raise ValueError(f"聚合指标「{name}」缺数值列：col")
            agg = getattr(df.groupby(by)[col], "sum" if kind == "sum" else "mean")()
            out[name] = out[by].map(lambda k: agg.get(k))
        elif kind == "ratio":
            # 分子/分母可引用「本轮前面已生成的指标列」，也可引用长表里已有的列
            # （长表列每组取均值 ── 对"指标宽表继续叠加"这种宽源，每组本就有唯一值，均值即该值）
            num = str(ind.get("num") or ""); den = str(ind.get("den") or "")
            src_pool = {}
            def _ref(col):
                if col in out.columns:
                    return out[col]
                if col in df.columns and col != by and col not in src_pool:
                    src_pool[col] = df.dropna(subset=[by, col]).groupby(by)[col].mean()
                return out[by].map(lambda k: src_pool[col].get(k)) if col in src_pool else None
            n, d = _ref(num), _ref(den)
            if n is None or d is None or num == den:
                raise ValueError(f"占比「{name}」需引用本组唯一列或长表列作分子/分母（且分母≠分子）：num={num}, den={den}")
            with pd.option_context("mode.use_inf_as_na", True):
                out[name] = (n / d)
                out[name] = out[name].fillna(0)
        else:
            raise ValueError(f"未知指标类型「{kind}」（支持 count/count_if/sum/mean/ratio）")
        name_pos[name] = len(out.columns)

    base = "ind_指标"
    key, n = base, 1
    while key in data:
        n += 1
        key = f"{base}_{n}"
    data[key] = out
    lbl = (config.get("label") or "").strip() or f"指标宽表·{n}"
    cfg.register_table_name(key, lbl)
    cols = list(out.columns)
    return {"key": key, "name": lbl, "columns": cols, "columns_cn": col_cn_list(cols),
            "rows": int(out.shape[0]), "cols": int(out.shape[1]),
            "preview": df_preview(out, n=8)}


# ── KNIME 式全局持久 RowID（IT-183/G116）──
ROWID = "RowID"


def ensure_rowid(df):
    """给表补全局持久行号列（KNIME-style RowID）：缺失时按当前行序生成 1..N 并置于首列；
    已存在则保留原值（维持「跟行走」的身份语义），仅把它们移到首列保证展示一致。"""
    if df is None or not isinstance(df, pd.DataFrame):
        return df
    cols = list(df.columns)
    if ROWID in cols:
        if cols[0] == ROWID:
            return df
        return df[[ROWID] + [c for c in cols if c != ROWID]]
    out = df.copy()
    out.insert(0, ROWID, range(1, len(df) + 1))
    return out


def drop_rowid(df):
    """去掉 RowID（把附表并入主表前调用，避免 merge 产生 RowID_x/RowID_y，保留主表身份）。"""
    if df is not None and isinstance(df, pd.DataFrame) and ROWID in df.columns:
        return df.drop(columns=[ROWID])
    return df


def ensure_rowid_all(data):
    """给 SESSION 全部表统一补 RowID（加载/上传/重载后调用）。"""
    if not data:
        return data
    for k, v in list(data.items()):
        if v is not None and isinstance(v, pd.DataFrame):
            data[k] = ensure_rowid(v)
    return data


# _do_make_date/_do_date_add/_do_date_trunc/_do_top_n_group/_do_normalize/_do_cross_join 已迁至 methods.py（v757）
def stats_materialize(config):
    """「统计锁定态」：每个统计方法都独立地以固定长表为输入、互不依赖地计算，
    再统一按「分组列 by」对齐（LEFT 合并）拼成一张分析宽表，并注册进 SESSION["data"] 供下载/交 AI。
    config：{source, by, stats, label, register}。
      source 输入长表 key（默认 wide_宽表）；by 分组/合并键；
      stats  每个独立的工作台方法 config（仅统计建模），逐个先 apply 到长表再合并；
      register=False 时只返回预览（与生成同口径），不注册新表——「完成配置」预览用它，避免每次预览都堆积一张 ana_分析 表。
    结果列 = [by, 各方法依次产出的统计列...]；同名列在合并时自动追加 _2/_3 后缀。"""
    config = config or {}
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    src = (config.get("source") or "").strip() or "wide_宽表"
    base = _resolve_frame(src)
    if base is None or not isinstance(base, pd.DataFrame):
        raise ValueError(f"找不到输入长表「{src}」，请先在上方拼出长表")
    by = (config.get("by") or "").strip()
    if not by or by not in base.columns:
        avail = "、".join(str(c) for c in base.columns[:20])
        raise ValueError(f"分组列「{by or '(空)'}」不在长表中；可用列：{avail or '(无)'}")
    stats = [m for m in (config.get("stats") or []) if m and (m.get("type") or m.get("kind"))]
    if not stats:
        raise ValueError("统计方法列表为空：请在方法工作台添加统计方法并填全参数（如分组聚合的分组列/聚合列），配好后再生成分析表")

    merged = None
    used = 0
    for i, m in enumerate(stats):
        try:
            sub = _apply_methods(base, [m])
        except Exception as e:
            raise ValueError(f"第 {i + 1} 个统计方法计算失败：{e}")
        if by not in sub.columns:
            try:
                sub = sub.reset_index()
            except Exception:
                pass
        if by not in sub.columns:
            raise ValueError(f"第 {i + 1} 个统计方法的结果里没有分组列「{by}」；统计方法需要按「{by}」分组（输出一行一个「{by}」及其指标），才能与其他方法对齐合并")
        right_cols = [c for c in sub.columns if c != by]
        if not right_cols:
            continue
        right = sub[[by] + right_cols]
        if merged is None:
            merged = right.copy()
            used += 1
            continue
        # 同名非键列（除 by 外）在合并时自动追加 _2/_3 后缀，避免相互覆盖
        ex = set(merged.columns)
        keep, rename = [], {}
        for c in right_cols:
            name, k = c, 1
            while name in ex:
                k += 1
                name = f"{c}_{k}"
            keep.append(name); rename[c] = name; ex.add(name)
        right = right.rename(columns=rename)[[by] + keep]
        merged = pd.merge(merged, right, on=by, how="left")
        used += 1

    if merged is None:
        raise ValueError("统计方法没有产生任何可合并的列")
    merged = merged.copy()

    if config.get("register", True) is False:
        # 预览模式：不注册新表，只返回与生成同口径的结果
        cols = list(merged.columns)
        return {"registered": False, "columns": cols, "columns_cn": col_cn_list(cols),
                "rows": int(merged.shape[0]), "cols": int(merged.shape[1]),
                "merged": used, "preview": df_preview(merged, n=8)}

    base, n = "ana_分析", 1
    while base in data:
        n += 1
        base = f"ana_分析_{n}"
    data[base] = merged
    lbl = (config.get("label") or "").strip() or f"分析表·{n}"
    cfg.register_table_name(base, lbl)
    cols = list(merged.columns)
    return {"key": base, "name": lbl, "columns": cols, "columns_cn": col_cn_list(cols),
            "rows": int(merged.shape[0]), "cols": int(merged.shape[1]),
            "merged": used,
            "preview": df_preview(merged, n=8)}


def _by_list(by):
    """把 stats 态的分组列参数归一成列表（支持单列字符串或列表）。"""
    if not by:
        return []
    if isinstance(by, str):
        parts = by.split(",") if "," in by else [by]
    else:
        parts = by
    return [str(c).strip() for c in parts if c and str(c).strip()]


# 可从「统计宽表」取数的方法：必须把宽表归约成"一行一个分组"才能并入分析表加字段
_WIDE_SRC_TYPES = {"groupby", "pivot", "crosstab", "group_count", "group_concat"}


def _merge_wide_sourced(out, sub, by_keys, label=""):
    """把『从宽表取数』算出的分组结果并入分析表：按分组键 LEFT 对齐合并。
    分组键取宽表结果与分析表共有的 by_keys；非键列若与分析表重名自动追加 _2/_3 后缀。"""
    keys = [c for c in by_keys if c in out.columns and c in sub.columns]
    if not keys:
        raise ValueError(f"{label}（宽表取数）：结果与分析表没有共同的分组列，无法合并加字段")
    sub = sub.copy().drop_duplicates(subset=keys)
    extra = [c for c in sub.columns if c not in keys]
    if not extra:
        raise ValueError(f"{label}（宽表取数）：没有产出可合并的字段列")
    ex = set(out.columns)
    keep, rename = [], {}
    for c in extra:
        name, k = c, 1
        while name in ex:
            k += 1
            name = f"{c}_{k}"
        keep.append(name); rename[c] = name; ex.add(name)
    right = sub[keys + extra].rename(columns=rename)
    return pd.merge(out, right, on=keys, how="left")


def _ana_apply(base, wide, by_keys, methods, cancel=None):
    """分析表二次加工：按方法自带的「计算源」逐条处理（src 缺省 = ana）。
      src=ana  → 作用于当前分析表（串联套用：公式/筛选/改名/排序/文本…）；
      src=long → 从统计宽表取数，按分组键聚合/汇总后并入分析表加字段。
    by_keys 为分析表的分组列（stats 态的 WB_BY），宽表取数按它对齐合并。"""
    out = base.copy()
    for i, m in enumerate(methods):
        label = f"第 {i + 1} 个加工方法"
        if (m.get("src") or "ana") == "long":
            if wide is None:
                raise ValueError(f"{label}（宽表取数）：找不到统计宽表，请先在「最终长表」档生成最终结果")
            if not by_keys:
                raise ValueError(f"{label}（宽表取数）：缺少分组列，请先在「最终长表」档设置分组列")
            t = m.get("type")
            if t not in _WIDE_SRC_TYPES:
                raise ValueError(f"{label}（宽表取数）：「{t}」不是分组/聚合类方法，只能作用于分析表")
            m2 = dict(m)
            if t == "groupby":
                m2["by"] = by_keys
            elif t == "pivot":
                m2["index"] = by_keys
            elif t in ("crosstab", "group_count", "group_concat"):
                m2["by" if t in ("group_count", "group_concat") else "index"] = by_keys[0] if by_keys else None
            try:
                sub = _apply_methods(wide, [m2], ref_frames=_all_frames(), cancel=cancel)
            except Exception as e:
                raise ValueError(f"{label}（宽表取数）计算失败：{e}")
            out = _merge_wide_sourced(out, sub, by_keys, label)
        else:
            try:
                out = _apply_methods(out, [m], ref_frames=_all_frames(), cancel=cancel)
            except Exception as e:
                raise ValueError(f"{label}计算失败：{e}")
    return out


def ana_materialize(config):
    """「分析表二次加工」：把分析表当作输入，方法可按「计算源」逐条套用——
    src=ana 作用于当前分析表（公式/筛选/改名/排序/文本…），
    src=long 从统计宽表取数、按分组键聚合后并入分析表加字段。
    产出最终分析表并注册进 SESSION["data"]。
    config：{source, long_source, by, methods, label}。"""
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    src = (config.get("source") or "").strip()
    base = _resolve_frame(src)
    if base is None or not isinstance(base, pd.DataFrame):
        raise ValueError(f"找不到分析表「{src}」，请先在「最终长表」档生成分析表")
    long_key = (config.get("long_source") or "").strip()
    wide = _resolve_frame(long_key) if long_key else None
    by = _by_list(config.get("by"))
    methods = [m for m in (config.get("methods") or []) if m and (m.get("type") or m.get("kind"))]
    if not methods:
        raise ValueError("请先加至少一个加工方法（如加公式列、筛选、改名）")
    out = _ana_apply(base, wide, by, methods)
    key, n = "ana_终表", 1
    while key in data:
        n += 1
        key = f"ana_终表_{n}"
    data[key] = out
    lbl = (config.get("label") or "").strip() or f"最终分析表·{n}"
    cfg.register_table_name(key, lbl)
    cols = list(out.columns)
    return {"key": key, "name": lbl, "columns": cols, "columns_cn": col_cn_list(cols),
            "rows": int(out.shape[0]), "cols": int(out.shape[1]),
            "preview": df_preview(out, n=8)}


def ana_preview(table, long_source="", by="", methods=None, page=1, per_page=20, cancel=None):
    """分析表二次加工预览：与 ana_materialize 同口径计算，但不注册；
    结果帧按 token 缓存，翻页走 preview_page()，避免重复全量计算。"""
    base = _resolve_frame(table)
    if base is None:
        raise ValueError(f"找不到分析表「{tbl_cn(table)}」({table})，请先在「最终长表」档生成分析表")
    wide = _resolve_frame(long_source) if long_source else None
    by = _by_list(by)
    methods = [m for m in (methods or []) if m and (m.get("type") or m.get("kind"))]
    df = _ana_apply(base, wide, by, methods, cancel=cancel)
    cols = list(df.columns)
    info = df_info(df)
    info["has_agg"] = any(m.get("src") == "long" or m.get("type") in ("groupby", "pivot", "crosstab") for m in methods)
    total = int(df.shape[0])
    per_page = max(1, min(int(per_page or 20), 100))
    page = max(1, int(page or 1))
    token = _cache_preview(df, cols, info["has_agg"])
    _cols, rows = _preview_rows_block(df, page, per_page)
    return {"token": token, "table": table, "name": tbl_cn(table), "info": info,
            "columns": cols, "columns_cn": col_cn_list(cols),
            "rows": rows, "page": page, "per_page": per_page,
            "total": total, "pages": max(1, -(-total // per_page))}


def workbench_schema(table, methods=None, limit=300):
    """IT-280：抽样测算「某表套方法后」的输出列（只返回列名，不改数据）——给前端做「可用列」候选。

    为什么需要：透视 / 交叉表 / 转置 / 横表竖表这类方法，**输出列名取决于数据里的取值**
    （如渠道的去重值「线上/线下」展开成两列），前端无法静态推算；此前这类步骤之后前端会
    退化成显示「上游原表的列」，用户按旧列去配置就必然报错（用户实际反馈过）。
    做法：取前 limit 行真跑一遍方法链，只回列名。抽样成本极低，300 行足以覆盖绝大多数分类取值。
    """
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})，请先加载")
    lim = max(1, min(int(limit or 300), 20000))
    head = df.head(lim)
    out = _apply_methods(head, methods, ref_frames=_all_frames())
    return {"table": table, "name": tbl_cn(table),
            "columns": [str(c) for c in out.columns],
            "columns_cn": col_cn_list([str(c) for c in out.columns]),
            "sampled": int(head.shape[0]), "total": int(df.shape[0]),
            "truncated": bool(int(df.shape[0]) > int(head.shape[0]))}


def workbench_preview(table, methods=None, page=1, per_page=20, cancel=None):
    """预览某个表的『套方法后』结果（列 + 当前页行），供前端挑选关联列/翻页。
    计算只做一次，结果帧按 token 缓存，翻页走 preview_page() 切片，避免重复全量计算。"""
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})，请先加载")
    df = _apply_methods(df, methods, ref_frames=_all_frames(), cancel=cancel)
    cols = list(df.columns)
    info = df_info(df)
    info["has_agg"] = any(m.get("type") in ("groupby", "pivot", "crosstab") for m in (methods or []))
    total = int(df.shape[0])
    per_page = max(1, min(int(per_page or 20), 100))
    page = max(1, int(page or 1))
    token = _cache_preview(df, cols, info["has_agg"])
    _cols, rows = _preview_rows_block(df, page, per_page)
    return {"token": token, "table": table, "name": tbl_cn(table), "info": info,
            "columns": cols, "columns_cn": col_cn_list(cols),
            "rows": rows, "page": page, "per_page": per_page,
            "total": total, "pages": max(1, -(-total // per_page))}


def _guard_join(left, right, left_on, right_on, how="left", confirm=False, notes=None):
    """拼接保护：防止低基数关联键导致笛卡尔积。

    1) 关联键基数预检：两侧唯一值都过低（常量列/近常量列）→ 直接拦截，避免昂贵 merge；
    2) 合并后行数检查：结果超过两侧较大表 50 倍 → 硬拦截；
       超过 10 倍且未确认 → 抛 JoinSizeError 交由前端确认。
    notes（IT-200）：可选 list，收集「右表关联键重复导致主表行数膨胀」的提示——
       仅提示不拦截（KNIME 亦为提示语义），避免打断已有流程。
    返回合并结果。"""
    # IT-202：关联键统一按 list 处理（单键 = 长度 1 的列表，行为与旧版完全一致）
    lks = [left_on] if isinstance(left_on, str) else list(left_on)
    rks = [right_on] if isinstance(right_on, str) else list(right_on)
    lrows, rrows = len(left), len(right)
    try:
        lcard = int(left[lks].drop_duplicates().shape[0])
        rcard = int(right[rks].drop_duplicates().shape[0])
    except Exception:
        lcard = rcard = 0
    l_low = lcard < max(2, int(lrows * 0.05))
    r_low = rcard < max(2, int(rrows * 0.05))
    # IT-183：双侧都带 RowID 时丢弃右表 RowID，避免 merge 产生 RowID_x/RowID_y，保留主表身份
    right = drop_rowid(right)
    if l_low and r_low:
        both = "＋".join(lks) if len(lks) > 1 else lks[0]
        raise ValueError(
            f"关联键基数过低，拼接会产生笛卡尔积：主表「{both}」仅 {lcard} 个唯一组合 / {lrows} 行，"
            f"附表「{'＋'.join(rks)}」仅 {rcard} 个唯一组合 / {rrows} 行。"
            f"请改用高基数列（如 客户编号 / 立户CO / 集团编号 等唯一键）。"
        )
    res = left.merge(right, left_on=lks, right_on=rks, how=how)
    # IT-200：主表行数膨胀提示（不拦截，只告知）。原防护以「两表较大者」为基准，
    # 当主表远小于附表时（如 4.6 万主表 join 17.9 万附表）即使膨胀数倍也不会触发，
    # 用户拿到被撑爆的结果却毫不知情——这里补上显式提示。
    if notes is not None:
        try:
            r_dup = int(right.duplicated(subset=rks).sum())
        except Exception:
            r_dup = 0
        lrows2 = int(len(left))
        if r_dup and lrows2 and len(res) > lrows2 * 1.02:
            kb = "＋".join(rks)
            notes.append(
                f"关联表「{kb}」有 {r_dup:,} 行重复键组合：主表由 {lrows2:,} 行膨胀到 {len(res):,} 行"
                f"（×{len(res) / max(1, lrows2):.1f}）。若只要一对一关联，请先对关联表按「{kb}」去重"
            )
    base = max(lrows, rrows)
    if base and len(res) > base * 50:
        raise ValueError(
            f"拼接后行数异常膨胀：{len(res):,} 行（主表 {lrows:,} 行 × 附表 {rrows:,} 行）。"
            f"关联键「{'＋'.join(lks)}＝{'＋'.join(rks)}」存在大量重复值，请改用高基数列。"
        )
    if base and len(res) > base * 10 and not confirm:
        raise JoinSizeError(len(res), lrows, rrows, "＋".join(lks), "＋".join(rks))
    return res


def workbench_run(main=None, children=None, mode="star", cancel=None, on_progress=None, confirm=False):
    """拼接：主表（可套方法）为左表，多个附表（各可套方法）逐个按 main_on/child_on 合并，
    逐张累积到宽表 mdf 上——engine 对星型/链式同源：
      star  ：每张附表都关联到主表（关联键取自主表变换后列）；
      chain ：上一张拼完的结果作为下一次左表，下一张可关联到前面累计列。
    结果写入 SESSION["wide"]，无缝对接分析/拆分。
    cancel：可选的取消回调，每处理完一张表前检查一次。
    on_progress：可选的进度回调 on_progress({step,total,child,child_total,table})，
                 每处理完主表或一张附表后调用一次，供前端进度卡显示。
    confirm：结果偏大时是否跳过前端确认（前端弹窗确认后带 true 重跑）。"""
    data = SESSION.get("data")
    if data is None:
        raise RuntimeError("请先加载数据（Load）")
    main = main or {}
    mode = "chain" if mode == "chain" else "star"
    mkey = main.get("table")
    if not mkey:
        raise ValueError("请选择主表")
    mdf = _resolve_frame(mkey)
    if mdf is None:
        raise ValueError(f"找不到主表「{tbl_cn(mkey)}」({mkey})")
    refs = _all_frames()
    mdf = _apply_methods(mdf, main.get("methods"), ref_frames=refs, cancel=cancel)
    total = 1 + len(children)
    if on_progress:
        on_progress({"step": 1, "total": total, "child": None, "child_total": total, "table": mkey})
    applied = []
    for i, c in enumerate(children):
        _check_cancel(cancel)
        if on_progress:
            on_progress({"step": i + 2, "total": total, "child": i + 1, "child_total": len(children), "table": c.get("table")})
        ckey = c.get("table")
        right = _resolve_frame(ckey)
        if right is None:
            raise ValueError(f"找不到附表「{tbl_cn(ckey)}」({ckey})")
        right = _apply_methods(right, c.get("methods"), ref_frames=refs, cancel=cancel)
        main_on = (c.get("main_on") or "").strip()      # 主表侧关联列
        child_on = (c.get("child_on") or "").strip()    # 附表侧关联列
        how = c.get("how", "left") or "left"
        # IT-202：多键关联——mains/childs（数组）优先，兼容旧的 main_on/child_on 单键与逗号分隔写法
        mks = _join_keys({"keys1": c.get("mains"), "key1": main_on}, "key1", "keys1")
        cks = _join_keys({"keys2": c.get("childs"), "key2": child_on}, "key2", "keys2")
        if not mks or not cks:
            raise ValueError(f"附表「{tbl_cn(ckey)}」未设置关联列")
        if len(mks) != len(cks):
            raise ValueError(
                f"附表「{tbl_cn(ckey)}」两侧键数不一致：主表 {len(mks)} 个（{'＋'.join(mks)}）"
                f" / 附表 {len(cks)} 个（{'＋'.join(cks)}）")
        for _c in mks:
            if _c not in mdf.columns:
                raise ValueError(f"主表关联列 {_c} 不在主表变换后列中：{list(mdf.columns)[:15]}")
        for _c in cks:
            if _c not in right.columns:
                raise ValueError(f"附表「{tbl_cn(ckey)}」关联列 {_c} 不在其变换后列中：{list(right.columns)[:15]}")
        mdf = mdf.copy()
        for _c in mks:
            mdf[_c] = mdf[_c].astype(str).replace("nan", None)
        right = right.copy()
        for _c in cks:
            right[_c] = right[_c].astype(str).replace("nan", None)
        # 附表列与主表除关联列外重名时加前戳
        prefix = f"{ckey}_"
        dup = [col for col in right.columns if col not in cks and col in mdf.columns]
        if dup:
            right = right.rename(columns={col: prefix + col for col in dup})
        before = set(mdf.columns)
        mdf = _guard_join(mdf, right, mks, cks, how=how, confirm=confirm)
        applied.append({"table": ckey, "main_on": mks[0], "child_on": cks[0],
                        "mains": mks, "childs": cks,
                        "new_cols": [col for col in mdf.columns if col not in before]})
    _check_cancel(cancel)
    SESSION["wide"] = mdf
    return {"info": df_info(mdf), "preview": df_preview(mdf),
            "applied": applied,
            "note": f"方法工作台（{'并接' if mode == 'star' else '串联'}拼接）：主表+{len(children)} 张附表 → 宽表"}


def wb_replay(steps=None, cancel=None, on_progress=None):
    """整链重放：按保存的每步拼接配置，顺序执行 workbench_run。

    每步结果都写入 SESSION["wide"]（帧 key 恒为 wide_宽表），下一步可把它当
    主表/附表继续拼，从而逐段复现当时的中间宽表与最终结果。
    用于模板载入时自动重建「上一步拼接出的宽表结果」等缺失的中间表。"""
    if SESSION.get("data") is None:
        raise RuntimeError("请先加载数据（Load）")
    steps = steps or []
    if not steps:
        raise ValueError("没有可重放的拼接步骤")
    infos = []
    total = len(steps)
    for i, st in enumerate(steps):
        _check_cancel(cancel)
        if on_progress:
            on_progress({"step": i + 1, "total": total, "child": None, "child_total": total,
                         "table": (st.get("main") or {}).get("table", "")})
        r = workbench_run(main=st.get("main"), children=(st.get("children") or []),
                          mode=st.get("mode") or "star", cancel=cancel, confirm=True)
        infos.append(r["info"])
    return {"info": infos[-1] if infos else None, "steps": infos,
            "note": f"已按 {total} 步重放拼接链，重建中间与最终宽表"}


def workbench_probe(main=None, children=None, mode="star", idx=None):
    """重放一次拼接并给出每个阶段的形状；idx 给定则同时返回该阶段 DataFrame（供预览/复制）。
    中间帧都是函数局部变量，返回即释放——只回传形状与（可选）一帧，不持久化中间表。"""
    data = SESSION.get("data")
    if data is None:
        raise RuntimeError("请先加载数据（Load）")
    main = main or {}
    mode = "chain" if mode == "chain" else "star"
    mkey = main.get("table")
    if not mkey:
        raise ValueError("请选择主表")
    mdf = _resolve_frame(mkey)
    if mdf is None:
        raise ValueError(f"找不到主表「{tbl_cn(mkey)}」({mkey})")
    refs = _all_frames()
    mdf = _apply_methods(mdf, main.get("methods"), ref_frames=refs)
    stages = [{"idx": 0, "name": "主表", "info": df_info(mdf)}]
    result = mdf if idx == 0 else None
    for i, c in enumerate(children or []):
        ckey = c.get("table")
        right = _resolve_frame(ckey)
        if right is None:
            raise ValueError(f"找不到附表「{tbl_cn(ckey)}」({ckey})")
        right = _apply_methods(right, c.get("methods"), ref_frames=refs)
        main_on = (c.get("main_on") or "").strip()
        child_on = (c.get("child_on") or "").strip()
        how = c.get("how", "left") or "left"
        if not main_on or not child_on:
            raise ValueError(f"附表「{tbl_cn(ckey)}」未设置关联列")
        if main_on not in mdf.columns:
            raise ValueError(f"主表关联列 {main_on} 不在主表变换后列中：{list(mdf.columns)[:15]}")
        if child_on not in right.columns:
            raise ValueError(f"附表「{tbl_cn(ckey)}」关联列 {child_on} 不在其变换后列中：{list(right.columns)[:15]}")
        mdf = mdf.copy(); mdf[main_on] = mdf[main_on].astype(str).replace("nan", None)
        right = right.copy(); right[child_on] = right[child_on].astype(str).replace("nan", None)
        prefix = f"{ckey}_"
        dup = [c for c in right.columns if c != child_on and c in mdf.columns]
        if dup:
            right = right.rename(columns={c: prefix + c for c in dup})
        mdf = _guard_join(mdf, right, main_on, child_on, how=how)
        cur = i + 1
        stages.append({"idx": cur, "name": f"{cur} · {tbl_cn(ckey)}", "info": df_info(mdf)})
        if idx == cur:
            result = mdf
    return {"mode": mode, "main": mkey, "children": len(children or []),
            "stages": stages, "frame": result}


def _write_styled_xlsx(buf, df, sheet="表", font_name="宋体", font_size=9,
                       header_fill="3E5BB8", alt_fill="F2F5FC"):
    """用 openpyxl 生成带样式的 Excel，样式对齐「拆分」页默认输出：
    宋体9、表头深蓝底白字+边框+居中、正文宋体9+细边框、隔行浅蓝底、
    自动筛选、冻结首行、按内容自动列宽。
    隔行着色按行数封顶（超大表只做表头+字体+边框，避免低配机上卡死）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    n, nc = len(df), len(df.columns)
    wb = Workbook(); ws = wb.active; ws.title = sheet
    cols = list(df.columns)
    ws.append(cols)
    for row in df.itertuples(index=False):
        ws.append(row)
    header_font = Font(name=font_name, size=font_size, bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor=header_fill)
    cell_font = Font(name=font_name, size=font_size)
    alt_fill_solid = PatternFill("solid", fgColor=alt_fill)
    thin = Side(style="thin", color="D8DCE6")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    zebra = n <= 200000          # 超大表跳过隔行着色，保下载速度
    for ci in range(1, nc + 1):
        cell = ws.cell(row=1, column=ci)
        cell.font = header_font; cell.fill = header_fill; cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for ri in range(2, ws.max_row + 1):
        fill = alt_fill_solid if (zebra and (ri % 2 == 0)) else None
        for ci in range(1, nc + 1):
            cell = ws.cell(row=ri, column=ci)
            cell.font = cell_font; cell.border = border
            if fill:
                cell.fill = fill
    # 按内容长度自动列宽（中文按字符计，上限 42，最小 8）
    for ci, name in enumerate(cols, 1):
        length = max(len(str(name)), max((len(str(v)) for v in df[name].head(300)), default=0))
        ws.column_dimensions[get_column_letter(ci)].width = min(max(length + 2, 8), 42)
    ws.auto_filter.ref = ws.dimensions
    ws.freeze_panes = "A2"
    wb.save(buf)


def _export_xlsx_bin(df, name, sheet="表"):
    import io
    buf = io.BytesIO()
    _write_styled_xlsx(buf, df, sheet=sheet)
    buf.seek(0)
    return {"fmt": "bin", "binary": buf.getvalue(),
            "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "info": df_info(df), "filename": f"{name}.xlsx"}


def workbench_probe_export(frame, fmt="clip_text", name="stage"):
    """把重放得到的某阶段帧转成文本/二进制，供复制或下载（复用导出口径）。"""
    if frame is None:
        raise ValueError("该阶段没有数据")
    info = df_info(frame)
    if fmt == "clip_text":
        text = frame.to_csv(index=False, sep="\t", lineterminator="\n", na_rep="")
        return {"fmt": "text", "text": text, "info": info, "filename": f"{name}.tsv"}
    if fmt == "xlsx":
        return _export_xlsx_bin(frame, name)
    encoding = "utf-8-sig" if fmt == "csvbom" else "utf-8"
    text = frame.to_csv(index=False, sep=",", lineterminator="\n", na_rep="", encoding=encoding)
    return {"fmt": "text", "text": text, "info": info, "filename": f"{name}.csv"}


def workbench_export(table, methods=None, fmt="clip_text"):
    """导出某表『套方法后』的完整数据，供前端复制到剪贴板或下载。
    fmt：
      clip_text → pandas to_csv 生成 TSV 文本（剪贴板粘贴 Excel 对齐更好）；
      csv / csvbom → to_csv 生成 CSV 文本（csvbom 加 utf-8-sig 表头，Excel 直接打开不乱码）；
      xlsx → to_excel 二进制。
    复制走 clip_text：Web 前端无法用服务端 to_clipboard，改为 pandas 生成文本 + 前端剪贴板 API，
    数据源头仍是 pandas，性能与 to_clipboard 相当。
    """
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})，请先加载")
    df = _apply_methods(df, methods, ref_frames=_all_frames())
    info = df_info(df)
    if fmt == "clip_text":
        text = df.to_csv(index=False, sep="\t", lineterminator="\n", na_rep="")
        return {"fmt": "text", "text": text, "info": info, "filename": f"{table}.tsv"}
    if fmt == "xlsx":
        return _export_xlsx_bin(df, table)
    # csv / csvbom
    encoding = "utf-8-sig" if fmt == "csvbom" else "utf-8"
    text = df.to_csv(index=False, sep=",", lineterminator="\n", na_rep="",
                     encoding=encoding)
    return {"fmt": "text", "text": text, "info": info, "filename": f"{table}.csv"}


def cv_export_script(payload):
    """把画布链导出为可直接运行的 Python 脚本（对标 Amphi ETL 的代码生成）。

    口径保证：读表走 datasrc.read_table、方法走 methods.apply_methods，
    与画布「▶ 运行」完全同源，避免重写 94 个方法的参数转换造成口径漂移。
    覆盖范围：load 节点（含内联方法链）与通用方法节点；
    JOIN / Python 节点 / 循环等复杂节点生成明确 TODO 注释，不静默算错。
    payload：{name, nodes:[{id,type,title,table,ops,note}], edges:[{from,to,slot,oslot}]}
    ops 由前端 cvNodeToMethod / cvChainToMethods 现算后传入（不重复实现 UI 参数转换）。
    """
    import datetime as _dt
    import json as _json
    import re as _re

    payload = payload or {}
    nodes = list(payload.get("nodes") or [])
    edges = list(payload.get("edges") or [])
    if not nodes:
        raise ValueError("画布为空，无法导出脚本")
    name = str(payload.get("name") or "画布").strip() or "画布"
    by_id = {str(n.get("id")): n for n in nodes}

    # 拓扑排序（与 cvRun 同口径：按入度 0 的队列依次展开）
    indeg = {k: 0 for k in by_id}
    for e in edges:
        t = str(e.get("to"))
        if t in indeg:
            indeg[t] += 1
    queue = [k for k in by_id if indeg[k] == 0]
    order = []
    while queue:
        nid = queue.pop(0)
        order.append(nid)
        for e in edges:
            if str(e.get("from")) == nid:
                t = str(e.get("to"))
                if t in indeg:
                    indeg[t] -= 1
                    if indeg[t] == 0:
                        queue.append(t)
    if len(order) != len(by_id):
        raise ValueError("画布连线存在环，无法导出脚本")

    def _var(nid):
        return "df_" + _re.sub(r"\W+", "_", str(nid))

    unsupported = {"vlookup", "py_node", "loop_start", "loop_end"}
    lines = [
        "# -*- coding: utf-8 -*-",
        '"""画布「%s」可复现脚本 · 由数据整合分析系统导出' % name,
        "生成时间：%s" % _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "口径说明：读表走 datasrc.read_table、方法走 methods.apply_methods，与画布「▶ 运行」同源。",
        "用法：把本脚本放在系统根目录运行（python 脚本名.py）；",
        "      换机器时把下面的 sys.path.insert 改成你的系统目录，并确保 configs/datasource.json 已配好。",
        '"""',
        "import os",
        "import sys",
        "import pandas as pd",
        'sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))',
        "import datasrc",
        "import methods",
        "",
    ]
    todos = []
    for nid in order:
        n = by_id[nid]
        v = _var(nid)
        title = str(n.get("title") or nid)
        typ = str(n.get("type") or "")
        in_e = [e for e in edges if str(e.get("to")) == nid]
        src = _var(in_e[0].get("from")) if in_e else None
        ops = [m for m in (n.get("ops") or []) if isinstance(m, dict)]
        lines.append("# ── 节点 %s：%s（%s）──" % (nid, title, typ))
        if typ in unsupported:
            todos.append(title or nid)
            lines.append("# ⚠ TODO：该节点暂无法自动转换为独立脚本，请在画布中手工还原")
            note = n.get("note")
            if note:
                lines.append("#   配置摘要：" + _json.dumps(note, ensure_ascii=False)[:600])
            lines.append("%s = %s.copy() if %s is not None else pd.DataFrame()" % (v, src, src))
        elif typ == "load":
            key = str(n.get("table") or "").strip()
            if not key:
                todos.append(title or nid)
                lines.append("# ⚠ TODO：该表节点还没选来源，请先选一张已加载的表")
                lines.append("%s = pd.DataFrame()" % v)
            else:
                lines.append('%s = datasrc.read_table(%r)["df"].copy()' % (v, key))
                if ops:
                    lines.append("%s = methods.apply_methods(%s, %r)" % (v, v, ops))
        else:
            if src is None:
                todos.append(title or nid)
                lines.append("# ⚠ TODO：该节点没有上游连线，无法计算")
                lines.append("%s = pd.DataFrame()" % v)
            else:
                if len(in_e) > 1:
                    lines.append("# 注：多条入边时按第一条（%s）取表；多输出请按 oslot 手工调整" % src)
                lines.append("%s = methods.apply_methods(%s, %r)" % (v, src, ops))
        lines.append("")

    last = order[-1]
    safe_name = _re.sub(r'[\\/:*?"<>|]+', "_", name)[:40]
    lines += [
        "# ── 输出 ──",
        'out_csv = "%s_结果.csv"' % safe_name,
        "%s.to_csv(out_csv, index=False, encoding='utf-8-sig')" % _var(last),
        f'print("已导出：%s（%d 行 × %d 列）" % (out_csv, {_var(last)}.shape[0], {_var(last)}.shape[1]))',
        "",
    ]
    if todos:
        i = lines.index("import os")
        lines[i:i] = ["# ⚠ 有 %d 个节点需手工补齐：%s" % (len(todos), "、".join(todos)), ""]
    return {"text": "\n".join(lines), "filename": "%s_画布脚本.py" % safe_name,
            "todo_count": len(todos), "node_count": len(order)}


# ────────────────────────── 3b. 节点质检 & 有限血缘（对标 Duckpad） ──────────────────────────
_QC_RULE_LABELS = {
    "not_empty": "结果非空",
    "row_range": "行数区间",
    "row_delta": "行数波动",
    "null_rate": "关键列空值率",
    "unique": "唯一键不重复",
    "num_range": "数值范围",
}

# 仅这些「逐行保身份」的方法允许做 RowID 源行追溯；聚合/多表/自定义脚本一律明确拒绝。
_ROWID_SAFE_TYPES = frozenset([
    "rename", "add", "drop", "select", "filter", "dedupe", "dropna", "replace",
    "date_format", "mapping", "format", "regex_extract", "sort", "custom_sort",
    "fillna", "astype", "round",
])


def cv_check_node(table, methods=None, rules=None, base_rows=None):
    """节点级数据测试（对标 Duckpad 的 data test）：按规则校验节点真实结果，
    任一条不通过即 passed=False，前端据此标红并阻断下游节点运行。
    ⚠ 不用 'ok' 作字段名：'ok' 是接口协议字段（表示请求成功），会被 ok() 覆盖或让前端误判接口失败。

    规则（rules 为 dict 列表，每条含 type）：
      not_empty                     结果行数 > 0
      row_range   min / max         行数落在 [min, max]
      row_delta   max_pct, base_rows 相对上游行数波动 ≤ max_pct%
      null_rate   col / max_pct     指定列空值率 ≤ max_pct%
      unique      col               指定列非空值无重复
      num_range   col / min / max / max_bad  数值越界行数 ≤ max_bad（默认 0）
    口径与画布「▶ 运行」同源：_resolve_frame + _apply_methods，绝不另算一份。
    """
    rules = [r for r in (rules or []) if isinstance(r, dict)]
    if not rules:
        return {"passed": True, "checked": 0, "rows": 0, "cols": 0, "results": [], "failed": []}
    df = _resolve_frame(table)
    if df is None:
        raise ValueError("找不到表「%s」(%s)，请先加载" % (tbl_cn(table), table))
    df = _apply_methods(df, methods, ref_frames=_all_frames())
    rows, cols = int(df.shape[0]), int(df.shape[1])
    results = []
    for r in rules:
        t = str(r.get("type") or "")
        label = _QC_RULE_LABELS.get(t) or ("未知规则(%s)" % t)
        passed, detail = False, ""
        try:
            if t == "not_empty":
                passed = rows > 0
                detail = "结果 %d 行（要求 > 0）" % rows
            elif t == "row_range":
                lo = r.get("min"); hi = r.get("max")
                lo = None if lo in (None, "") else int(lo)
                hi = None if hi in (None, "") else int(hi)
                if lo is None and hi is None:
                    detail = "规则未填行数上下限"
                else:
                    passed = (lo is None or rows >= lo) and (hi is None or rows <= hi)
                    detail = "结果 %d 行（要求 %s ~ %s）" % (
                        rows, lo if lo is not None else "不限", hi if hi is not None else "不限")
            elif t == "row_delta":
                cap = float(r.get("max_pct"))
                base = base_rows if base_rows not in (None, "") else r.get("base_rows")
                if base in (None, "") or cap < 0:
                    detail = "规则缺少上游行数或波动阈值"
                else:
                    base = int(base)
                    pct = abs(rows - base) * 100.0 / base if base else (0.0 if rows == 0 else 100.0)
                    passed = pct <= cap
                    detail = "上游 %d 行 → 本节点 %d 行，波动 %.1f%%（上限 %.1f%%）" % (base, rows, pct, cap)
            elif t == "null_rate":
                col = r.get("col"); cap = float(r.get("max_pct"))
                if not col or col not in df.columns:
                    detail = "列「%s」不存在" % (col or "(未选)")
                else:
                    rate = float(df[col].isna().mean() * 100.0) if rows else 0.0
                    passed = rate <= cap
                    detail = "列「%s」空值率 %.2f%%（上限 %.2f%%）" % (col, rate, cap)
            elif t == "unique":
                col = r.get("col")
                if not col or col not in df.columns:
                    detail = "列「%s」不存在" % (col or "(未选)")
                else:
                    s = df[col].dropna()
                    dup = int(s.duplicated().sum())
                    passed = dup == 0
                    detail = "列「%s」重复值 %d 个（要求 0）" % (col, dup)
            elif t == "num_range":
                col = r.get("col")
                lo = r.get("min"); hi = r.get("max")
                lo = None if lo in (None, "") else float(lo)
                hi = None if hi in (None, "") else float(hi)
                max_bad = int(r.get("max_bad") or 0)
                if not col or col not in df.columns:
                    detail = "列「%s」不存在" % (col or "(未选)")
                elif lo is None and hi is None:
                    detail = "规则未填数值上下限"
                else:
                    num = pd.to_numeric(df[col], errors="coerce")
                    bad = pd.Series(False, index=df.index)
                    if lo is not None:
                        bad |= num < lo
                    if hi is not None:
                        bad |= num > hi
                    nbad = int(bad.sum())
                    passed = nbad <= max_bad
                    detail = "列「%s」越界 %d 行（允许 ≤ %d，范围 %s ~ %s）" % (
                        col, nbad, max_bad, lo if lo is not None else "-∞", hi if hi is not None else "+∞")
            else:
                detail = "不支持的质检规则类型"
        except Exception as e:
            detail = "规则执行失败：%s" % str(e)[:120]
        results.append({"type": t, "label": label, "passed": bool(passed), "detail": detail})
    failed = [x for x in results if not x["passed"]]
    return {"passed": not failed, "checked": len(results), "rows": rows, "cols": cols,
            "results": results, "failed": failed}


def cv_lineage(table, methods=None, row_id=None):
    """有限血缘：只做「节点级来源链 + 逐行方法下的 RowID → 源行」追溯。
    聚合 / 多表关联 / 自定义 Python 脚本等改变行粒度的链路明确标 traceable=False，
    不做猜测，也不做单元格级血缘（94 个方法全量改造投入产出不划算）。
    """
    methods = list(methods or [])
    unsafe = [m for m in methods if (m or {}).get("type") not in _ROWID_SAFE_TYPES]
    if unsafe:
        types = "、".join(sorted(set(str((m or {}).get("type")) for m in unsafe)))
        return {"traceable": False, "reason": "链路含 %s —— 改变了行粒度或引入外部表，无法逐行追溯到源行" % types,
                "steps": [str((m or {}).get("type")) for m in methods], "source_table": table}
    df0 = _resolve_frame(table)
    if df0 is None:
        raise ValueError("找不到表「%s」(%s)，请先加载" % (tbl_cn(table), table))
    df0 = ensure_rowid(df0.copy())
    if ROWID not in df0.columns:
        return {"traceable": False, "reason": "源表缺少 RowID，无法定位源行", "source_table": table}
    df1 = _apply_methods(df0, methods, ref_frames=_all_frames())
    if ROWID not in df1.columns or df1[ROWID].isna().any() or df1[ROWID].duplicated().any():
        return {"traceable": False, "reason": "方法链未保留唯一 RowID，无法逐行追溯到源行",
                "steps": [str((m or {}).get("type")) for m in methods], "source_table": table}
    rid = int(row_id) if row_id not in (None, "") else None
    out = {"traceable": True, "source_table": table, "steps": [str((m or {}).get("type")) for m in methods],
           "source_rows": int(df0.shape[0]), "result_rows": int(df1.shape[0]),
           "row_id": rid, "found": False}
    if rid is None:
        return out
    hit = df1[df1[ROWID] == rid]
    if hit.empty:
        out["reason"] = "该行已被筛选/去重/剔空等步骤移除，结果中不存在"
        return out
    src = df0[df0[ROWID] == rid]
    out["found"] = True
    out["result_index"] = int(hit.index[0]) + 1
    out["source_index"] = int(src.index[0]) + 1 if not src.empty else None
    out["result_row"] = {str(k): (None if pd.isna(v) else str(v)) for k, v in hit.iloc[0].items() if str(k) != ROWID}
    out["source_row"] = {str(k): (None if pd.isna(v) else str(v)) for k, v in src.iloc[0].items() if str(k) != ROWID} if not src.empty else {}
    return out


# ────────────────────────── 4. 分析 Analyze ──────────────────────────
def analyze_run(key="责任部门", dept_list=None, th_income=100000, th_visit=10,
                main_table=None, cols=None, source=None):
    if source and source != "wide_宽表":
        df = _resolve_frame(source)
        if df is None:
            raise RuntimeError(f"找不到分析数据源「{tbl_cn(source)}」({source})，请先加载/生成")
    else:
        df = None
    if df is None and SESSION["wide"] is None:
        # 未拼接则先拼
        if main_table is None:
            main_table = next((k for k in SESSION["data"]
                               if k == "major_customer_139"), None)
            if main_table is None:
                raise RuntimeError("没有可用的主表，请先在拼接页指定")
        join_run(main_table)
    src_df = df if df is not None else SESSION["wide"]
    reporter = SESSION["reporter"]
    t, report = reporter.build_dept_report(
        df=src_df, key=key, dept_list=dept_list,
        th_income=th_income, th_visit=th_visit,
    )
    SESSION["t"], SESSION["report"] = t, report
    return {"t": df_info(t), "report": df_info(report),
            "t_preview": df_preview(t), "report_preview": df_preview(report),
            "ai": ai_stub(report)}


def ai_stub(report, key_col="责任部门"):
    """AI 接口占位：只做脱敏（发聚合报表，不发明细）+ 返回提示词模板。本期未实际调用。"""
    agg = report.head(20).reset_index()
    agg_json = agg.where(pd.notna(agg), None).to_dict(orient="records")
    prompt = (
        f"以下是客户经营分析透视表（按【{key_col}】分行）。请据此给出自然语言分析结论："
        f"1) 各{key_col}客户结构与渗透率对比；2) 值得重点关注/补强的维度；"
        f"3) 下一步运营建议。数据如下：\n{str(agg_json)[:2000]}"
    )
    return {"strategy": "aggregate_only", "sends_rows": agg_json,
            "prompt": prompt, "status": "stub_not_called"}


# ────────────────────────── 计算轨道系统（轨道1=原始拼接表 · 轨道2=分类统计 · 轨道3=临时轨道） ──────────────────────────
TRACKS = {
    "1": {"name": "原始拼接表", "df": None},
    "2": {"name": "分类统计", "df": None},
    "3": {"name": "临时轨道", "df": None},
}
TRACK_CAT_COL = ""   # 轨道2 的分类列名（去重列）


def _track_df(track):
    """取某轨道的 DataFrame：轨道1 恒为当前拼接宽表（原始拼接表），2/3 为各自内存表。"""
    track = str(track)
    if track == "1":
        return SESSION.get("wide")
    return TRACKS.get(track, {}).get("df")


def track_state():
    """返回各轨道当前状态（表名/行列数/列名/分类列）。"""
    out = {}
    for k in ("1", "2", "3"):
        df = _track_df(k)
        out[k] = {
            "name": TRACKS[k]["name"],
            "has": df is not None,
            "rows": 0 if df is None else int(len(df)),
            "cols": 0 if df is None else int(df.shape[1]),
            "columns": [] if df is None else list(df.columns),
        }
    return {"tracks": out, "cat_col": TRACK_CAT_COL}


def track_preview(track, n=50, sort_col=None, sort_asc=True):
    """预览某轨道表（前 n 行），可按列排序。"""
    df = _track_df(track)
    if df is None:
        return {"has": False, "columns": [], "rows": [], "info": None}
    if sort_col and sort_col in df.columns:
        df = df.sort_values(sort_col, ascending=bool(sort_asc), na_position="last")
    cols = list(df.columns)
    rows = []
    for _, r in df.head(n).iterrows():
        rows.append([_native(r[c]) for c in cols])
    return {"has": True, "columns": cols, "rows": rows, "info": df_info(df)}


def track_start_category(source_table, category_col):
    """开始分类统计计算：对源表某列去重得到分类列，放入轨道2（轨道1=原始拼接表不动）。"""
    df = _resolve_frame(source_table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(source_table)}」({source_table})，请先加载/生成")
    if category_col not in df.columns:
        raise ValueError(f"列「{category_col}」不在表「{tbl_cn(source_table)}」中：{list(df.columns)[:15]}")
    global TRACK_CAT_COL
    cat = df[[category_col]].drop_duplicates().reset_index(drop=True)
    TRACKS["2"]["df"] = cat
    TRACK_CAT_COL = category_col
    return track_state()


def _apply_cond(df, cond):
    """按条件过滤 df 并返回副本。cond: {col, op, value}，op ∈ contains/not_contains/eq/neq/gt/gte/lt/lte。"""
    if not cond or not cond.get("col"):
        return df
    col = str(cond["col"]).strip()
    if col not in df.columns:
        raise ValueError(f"条件列「{col}」不在表中")
    op = (cond.get("op") or "eq").strip()
    val = cond.get("value")
    s = df[col]
    if op in ("contains", "not_contains"):
        sv = str(val) if val is not None else ""
        mask = s.astype(str).str.contains(sv, na=False, regex=False)
        return df[mask if op == "contains" else ~mask]
    # 数值比较：能转数值就按数值比（如「收入>100」），否则退回文本比较
    num = pd.to_numeric(s, errors="coerce")
    try:
        nval = float(val)
        if op == "eq": mask = num == nval
        elif op == "neq": mask = num != nval
        elif op == "gt": mask = num > nval
        elif op == "gte": mask = num >= nval
        elif op == "lt": mask = num < nval
        elif op == "lte": mask = num <= nval
        else: raise ValueError(f"不支持的条件操作符：{op}")
        return df[mask.fillna(False)]
    except (ValueError, TypeError):
        sv = str(val) if val is not None else ""
        ss = s.astype(str)
        if op == "eq": mask = ss == sv
        elif op == "neq": mask = ss != sv
        elif op == "gt": mask = ss > sv
        elif op == "gte": mask = ss >= sv
        elif op == "lt": mask = ss < sv
        elif op == "lte": mask = ss <= sv
        else: raise ValueError(f"不支持的条件操作符：{op}")
        return df[mask]


def track_aggregate(src_track, cat_col, methods):
    """从轨道1/3 按分类聚合/统计，结果拼接至轨道2。
    methods: [{col, fn, name, cond?}]，fn ∈ sum/mean/count/min/max/first/last/nunique/std/median，
    cond 可选 {col, op, value}：先按条件过滤再聚合（sumifs/countifs 语义）。
    轨道1/3 数据只读不写，保证点回轨道1/3 仍是原始状态。"""
    if TRACKS["2"]["df"] is None:
        raise ValueError("请先点「开始分类统计计算」生成分类列")
    src_df = _track_df(src_track)
    if src_df is None:
        raise ValueError(f"轨道{src_track}还没有数据，请先在轨道{src_track}载入/生成表")
    if cat_col not in src_df.columns:
        raise ValueError(f"分类列「{cat_col}」不在轨道{src_track}的表中：{list(src_df.columns)[:15]}")
    if not methods:
        raise ValueError("请至少添加一个聚合方法（列 + 聚合函数）")
    agg_map = {}
    cond_map = {}
    for m in methods:
        col = (m.get("col") or "").strip()
        fn = (m.get("fn") or "").strip()
        name = (m.get("name") or "").strip() or f"{col}_{fn}"
        if not col or not fn:
            raise ValueError("聚合方法需同时指定列与聚合函数")
        if col not in src_df.columns:
            raise ValueError(f"聚合列「{col}」不在轨道{src_track}的表中")
        if fn not in ("sum", "mean", "count", "min", "max", "first", "last", "nunique", "std", "median"):
            raise ValueError(f"不支持的聚合函数：{fn}")
        agg_map[name] = (col, fn)
        cond = m.get("cond")
        if cond and cond.get("col"):
            if str(cond["col"]).strip() not in src_df.columns:
                raise ValueError(f"条件列「{cond['col']}」不在轨道{src_track}的表中")
            cond_map[name] = cond
    # 数值型聚合函数先把列强制转数值（真实数据常见 object 列存数值），非数值置 NaN
    src_df = src_df.copy()
    for name, (col, fn) in agg_map.items():
        if fn in ("sum", "mean", "min", "max", "std", "median"):
            src_df[col] = pd.to_numeric(src_df[col], errors="coerce")
    # 每个 (列, 函数) 单独聚合后按分类列 merge，避免同一列多函数时 pandas 合并成 MultiIndex 导致列数不匹配
    parts = []
    for name, (col, fn) in agg_map.items():
        sub = _apply_cond(src_df, cond_map.get(name)) if name in cond_map else src_df
        parts.append(sub.groupby(cat_col, dropna=False)[col].agg(fn).rename(name).reset_index())
    t2 = TRACKS["2"]["df"]
    for g in parts:
        t2 = t2.merge(g, on=cat_col, how="left")
    TRACKS["2"]["df"] = t2
    return track_state()


def track_calc(methods):
    """轨道2 列间方法计算（基于现有列套方法，如数学公式/重命名/筛选等）。"""
    if TRACKS["2"]["df"] is None:
        raise ValueError("轨道2还没有数据，请先生成分类列")
    if not methods:
        raise ValueError("请至少添加一个计算方法")
    df = _apply_methods(TRACKS["2"]["df"], methods, ref_frames=_all_frames())
    TRACKS["2"]["df"] = df.reset_index(drop=True)
    return track_state()


def track_load(table):
    """载入临时轨道（轨道3）：任意已加载/生成表，只读用于检验/参考。"""
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})，请先加载/生成")
    TRACKS["3"]["df"] = df
    return track_state()


def track_remove():
    """关闭临时轨道（轨道3）。"""
    TRACKS["3"]["df"] = None
    return track_state()


def track_export(track, fmt="tsv"):
    """导出某轨道表全量数据：tsv（复制用）/ csv / xlsx。"""
    df = _track_df(track)
    if df is None:
        raise ValueError(f"轨道{track}还没有数据")
    if fmt == "tsv":
        return {"text": df.to_csv(sep="\t", index=False, lineterminator="\n")}
    if fmt == "csv":
        return {"text": "\ufeff" + df.to_csv(index=False, lineterminator="\n")}
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    df.to_excel(path, index=False)
    return {"path": path, "filename": f"轨道{track}_{TRACKS[str(track)]['name']}.xlsx"}


def table_export(table, fmt="csv"):
    """按表 key 导出全量数据（IT-068）：csv（带 BOM）/ tsv 文本返回，供画布预览下载。"""
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」，请先加载/生成")
    if fmt == "xlsx":
        return _export_xlsx_bin(df, tbl_cn(table))
    if fmt == "tsv":
        return {"text": df.to_csv(sep="\t", index=False, lineterminator="\n"),
                "filename": f"{tbl_cn(table)}.tsv"}
    return {"text": "\ufeff" + df.to_csv(index=False, lineterminator="\n"),
            "filename": f"{tbl_cn(table)}.csv"}


# ────────────────────────── 5. 拆分 Split ──────────────────────────
def available_frames():
    """提供给拆分/拼接选择的所有表（含列名中文化清单）。"""
    fr = frames()
    for f in fr:
        f["columns_cn"] = col_cn_list(f["columns"])
    return fr


def split_run(source, split_column, mode="by_column", rows_per_file=None,
              file_suffix="", bundle=True, output_dir=None, multi_sources=None,
              values=None, per_value=None):
    if mode == "fixed_rows":
        if not multi_sources:
            raise ValueError("固定行数拆分请选择 ≥1 张源表")
        tables = {}
        for k in multi_sources:
            df = _resolve_frame(k)
            if df is None:
                raise ValueError(f"源表 {k} 未生成/未加载")
            tables[tbl_cn(k)] = df
        results, out_dir = splitter_mod.split_fixed_rows(
            tables, rows_per_file=rows_per_file, output_dir=output_dir,
            file_suffix=file_suffix or "")
        return {"results": results, "output_dir": out_dir, "fixed_rows": True}

    if mode == "multi":
        if not multi_sources:
            raise ValueError("多表模式请选择 ≥1 张源表")
        tables = {}
        for k in multi_sources:
            df = _resolve_frame(k)
            if df is None:
                raise ValueError(f"源表 {k} 未生成/未加载")
            tables[tbl_cn(k)] = df
        if per_value:
            results, out_dir = splitter_mod.split_multi_files(
                tables, split_column=split_column, values=values,
                output_dir=output_dir, file_suffix=file_suffix or "")
        else:
            results, out_dir = splitter_mod.split_multi(
                tables, split_column=split_column, values=values,
                output_dir=output_dir, file_suffix=file_suffix or "")
        return {"results": results, "output_dir": out_dir, "multi": True}

    # 单表拆分：支持任意已加载/派生/分析产物表（不只局限在 report/t/wide）
    df = _resolve_frame(source)
    if df is None:
        raise ValueError(f"源表 {source} 未加载/未生成，请先在「加载」「拼接」等步骤准备好")
    results, out_dir = splitter_mod.split_dataframe(
        df, split_column=split_column, mode=mode,
        rows_per_file=rows_per_file, file_suffix=file_suffix, bundle=bundle,
        output_dir=output_dir)
    return {"results": results, "output_dir": out_dir}


def split_common(sources):
    """给定若干表 key，返回它们共有的列名（供「加载共同列」）。"""
    tables = {}
    for k in (sources or []):
        df = _resolve_frame(k)
        if df is not None:
            tables[tbl_cn(k)] = df
    return {"common": splitter_mod.common_columns(tables)}


def split_values(sources, split_column):
    """给定若干表 key 与拆分列，返回去重值及跨表行数（供「加载拆分值」）。"""
    tables = {}
    for k in (sources or []):
        df = _resolve_frame(k)
        if df is not None:
            tables[tbl_cn(k)] = df
    return {"values": splitter_mod.group_values(tables, split_column)}


# ────────────────────────── 6. 本地 Excel 导入（拆分页用） ──────────────────────────
_CSV_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "gb18030", "big5", "latin-1")


def _read_csv_auto(file_bytes):
    """Review(v665)：CSV 编码自动识别。
    此前写死 pd.read_csv(encoding="utf-8-sig") —— 而 WPS / Excel 的「另存为 CSV」
    默认是 GBK，用户会直接卡在导入这一步，以为系统不支持导入自己的文件。
    顺序要点：先试 utf-8（严格解码，非 UTF-8 会抛 UnicodeDecodeError），
    再退到 gbk / gb18030；latin-1 永不失败，只作最后兜底。
    （v766 曾试过「前 64KB 先探编码」，实测 124MB GBK 文件 1.82s→1.94s 负收益，已撤销。）"""
    tried = []
    for enc in _CSV_ENCODINGS:
        try:
            df = pd.read_csv(io.BytesIO(file_bytes), encoding=enc)
        except UnicodeDecodeError:
            tried.append("%s(解码失败)" % enc); continue
        except Exception as e:
            tried.append("%s(%s)" % (enc, str(e)[:40])); continue
        # utf-8 系能解码、但列名里出现替换字符 → 多半其实是 GBK，继续往下试
        bad = sum(1 for c in map(str, list(df.columns)[:20]) if "\ufffd" in c)
        if bad and enc in ("utf-8-sig", "utf-8"):
            tried.append("%s(列名含 %d 个乱码字符)" % (enc, bad)); continue
        return df, enc, tried
    raise ValueError("CSV 编码无法识别（已试：%s）。\n"
                     "建议用 Excel 打开后「另存为 → CSV UTF-8(逗号分隔)」再导入。"
                     % "、".join(tried))


def _clean_df(df):
    """去空行 / 空列，并回报被丢掉的空列（Review(v665)：此前静默丢弃，用户 3 列变 2 列不知道）。"""
    ncol_before = int(df.shape[1])
    empty_cols = [str(c) for c in df.columns if df[c].isna().all()]
    df = df.dropna(how="all").dropna(axis=1, how="all").reset_index(drop=True)
    return df, empty_cols, ncol_before - int(df.shape[1])


def probe_local_file(file_bytes, filename):
    """Review(v665)：只看不导入 —— 返回文件里每个 Sheet 的名称 / 行列 / 前几列。
    此前多 Sheet 的 Excel 只导入第 1 张表且无任何提示，用户以为整本都进来了
    （后面拆分、分析全都基于错的数据，后果最重）。"""
    fn = Path(filename or "导入表")
    ext = (fn.suffix or "").lower()
    if ext == ".csv":
        df, enc, _ = _read_csv_auto(file_bytes)
        df, _, _ = _clean_df(df)
        return {"kind": "csv", "encoding": enc, "sheets": [
            {"name": fn.stem or "CSV", "rows": int(df.shape[0]), "cols": int(df.shape[1]),
             "columns": [str(c) for c in list(df.columns)[:8]]}]}
    try:
        xl = pd.ExcelFile(io.BytesIO(file_bytes))
    except Exception as e:
        raise ValueError("解析 Excel 失败：" + str(e))
    out = []
    for nm in xl.sheet_names:
        try:
            d = xl.parse(nm, nrows=2000)      # 只探前 2000 行，够判断规模又不卡
            d, _, _ = _clean_df(d)
            r = int(d.shape[0])
            out.append({"name": str(nm), "rows": r, "more": r >= 2000,
                        "cols": int(d.shape[1]),
                        "columns": [str(c) for c in list(d.columns)[:8]]})
        except Exception as e:
            out.append({"name": str(nm), "rows": 0, "cols": 0, "columns": [],
                        "err": str(e)[:80]})
    return {"kind": "excel", "sheets": out}


def import_local_excel(file_bytes, filename, sheet=None, sheets=None, replace=False):
    """读取用户上传的本地 Excel/CSV，注册进 SESSION["data"] 供拆分/拼接/浏览使用。
    生成 import_<拼音化表名> 的 key，并注册中文名到 config 的命名映射。

    Review(v665)：
      · CSV 走 _read_csv_auto 编码回退（原来写死 utf-8-sig，GBK 文件导不进来）
      · sheets 可传多个 Sheet 名 → 每个 Sheet 各生成一张表（原来只静默导第 1 张）
      · 返回里带 all_sheets / other_sheets / dropped_empty_cols，前端据此提示
    """
    fn = Path(filename or "导入表")
    ext = (fn.suffix or "").lower()
    stem = fn.stem or "导入表"
    used_enc = None
    all_names = []
    try:
        if ext == ".csv":
            df, used_enc, _ = _read_csv_auto(file_bytes)
            parsed = [(stem, df)]
            all_names = [stem]
        else:
            xl = pd.ExcelFile(io.BytesIO(file_bytes))
            all_names = [str(x) for x in xl.sheet_names]
            want = [x for x in (sheets or []) if x in all_names]
            if not want:
                want = [sheet] if (sheet and sheet in all_names) else [all_names[0]]
            parsed = [(nm, xl.parse(nm)) for nm in want]
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"解析 Excel 失败：{e}")

    data = SESSION.get("data")
    if data is None:
        data = SESSION["data"] = {}
    base = re.sub(r"[^\w\u4e00-\u9fa5]+", "_", stem).strip("_") or "import_table"
    imported, dropped_all = [], []

    def _register(nm, df):
        nonlocal imported
        if df is None or df.empty:
            return None
        df, empty_cols, ndrop = _clean_df(df)
        if df.empty:
            return None
        suffix = "" if (len(parsed) == 1) else ("_" + re.sub(r"[^\w\u4e00-\u9fa5]+", "_", str(nm)).strip("_"))
        key = f"import_{base}{suffix}"
        if replace and key in data:
            # IT-306：一键载入加载方案时**同名覆盖**，而不是生成 _1/_2 副本。
            #   否则用户每点一次「一键载入」表清单就多一批重复表（方案是这批文件的权威来源）。
            kk = key
            try:
                del data[kk]
            except Exception:
                pass
        else:
            n, kk = 1, key
            while kk in data:
                kk = f"{key}_{n}"; n += 1
        data[kk] = ensure_rowid(df)
        try:
            cfg.DATA_TABLE_NAMES[kk] = stem if not suffix else f"{stem}·{nm}"
        except Exception:
            pass
        item = {"key": kk, "name": (stem if not suffix else f"{stem}·{nm}"),
                "sheet": str(nm), "rows": int(df.shape[0]), "cols": int(df.shape[1]),
                "columns": [str(c) for c in df.columns],
                "dropped_empty_cols": empty_cols, "kind": "import"}
        imported.append(item)
        return item

    for nm, df in parsed:
        _register(nm, df)

    if not imported:
        raise ValueError("该文件没有可读取的数据（所有 Sheet 都是空的）")

    first = imported[0]
    return {
        "key": first["key"], "name": first["name"], "rows": first["rows"],
        "cols": first["cols"], "columns": first["columns"],
        "kind": "import",
        # ↓ Review(v665) 新增：让前端能说清「导了哪张、还有哪些没导、丢了几列空列」
        "mode": "multi" if len(imported) > 1 else "single",
        "frames": imported,
        "all_sheets": all_names,
        "other_sheets": [x for x in all_names if x not in {i["sheet"] for i in imported}],
        "dropped_empty_cols": first.get("dropped_empty_cols") or [],
        "encoding": used_enc,
    }



def import_clipboard(headers, rows, name=None):
    """把前端从 Excel 剪贴板解析出的数据注册为一张新表（key 前缀 clip_，默认名「剪贴板数据」）。
    headers=列名列表，rows=[[...], ...] 数据行；name 可选自定义表名，同名自动追加序号。"""
    if not headers:
        raise ValueError("剪贴板没有可用的列名")
    df = pd.DataFrame(rows or [], columns=[str(h) for h in headers])
    df = df.dropna(how="all").dropna(axis=1, how="all").reset_index(drop=True)
    if df.empty:
        raise ValueError("剪贴板没有可读取的数据")
    base = str(name or "").strip() or "剪贴板数据"
    data = SESSION.get("data")
    if data is None:
        data = SESSION["data"] = {}
    # 显示名唯一（剪贴板数据 / 剪贴板数据_2 / _3 …），key 后缀与之同步，避免同名覆盖
    used = {cfg.DATA_TABLE_NAMES.get(x) for x in data if cfg.DATA_TABLE_NAMES.get(x)}
    disp, idx = base, 2
    while disp in used:
        disp = f"{base}_{idx}"; idx += 1
    key_base = "clip_" + re.sub(r"[^\w\u4e00-\u9fa5]+", "_", disp).strip("_") or "clip_data"
    n, kk = 1, key_base
    while kk in data:
        kk = f"{key_base}_{n}"; n += 1
    data[kk] = ensure_rowid(df)   # IT-183：剪贴板表同样带全局 RowID
    try:
        cfg.DATA_TABLE_NAMES[kk] = disp
    except Exception:
        pass
    SESSION.setdefault("_freed", set())
    SESSION["_freed"].discard(kk)   # 用户重新导入 = 明确要保留，解除「释放后不再自动加回」标记
    return {"key": kk, "name": disp, "rows": int(df.shape[0]), "cols": int(df.shape[1]),
            "columns": list(df.columns), "kind": "clip"}


def _reloadable_keys():
    """当前 loader 能单独重载的源表 key 集合（用于释放后单表恢复）。"""
    loader = SESSION.get("loader")
    if loader is None:
        return set()
    try:
        return set(loader._loader_map().keys())
    except Exception:
        return set()


def free_tables(keys):
    """手动释放内存：从会话删除指定表（原始/派生/导入/剪贴板/宽表都行）。释放后需重新加载才会回来。"""
    keys = [k for k in (keys or []) if isinstance(k, str)]
    data = SESSION.get("data")
    removed = []
    for k in keys:
        if data is not None and k in data:
            del data[k]
            removed.append(k)
        if k == "wide_宽表":
            SESSION["wide"] = None
        elif k == "report_报表":
            SESSION["report"] = None
        elif k == "t_明细":
            SESSION["t"] = None
    # 用户主动释放的导入/剪贴板表，重新加载时不再自动加回
    SESSION.setdefault("_freed", set()).update(
        k for k in removed if k.startswith(("import_", "clip_")))
    # 源表（loader 可单独重读）记录到 _released，供前端「只重载这一张」按钮使用
    reloadable = _reloadable_keys()
    SESSION.setdefault("_released", set()).update(
        k for k in removed if k in reloadable)
    if removed:
        SESSION["meta"] = _collect_meta(data) if data is not None else {}
        # 释放了源表后，下次「开始加载」需真正重读，才能把被释放的源表加回来
        SESSION["_loaded"] = False
    return {"removed": removed, "state": state(), "frames": available_frames()}


def released_frames():
    """已释放、可单独重载的源表列表（key + 中文名），供前端释放区展示。"""
    out = []
    for k in sorted(SESSION.get("_released") or set()):
        out.append({"key": k, "name": tbl_cn(k)})
    return out


def free_all():
    """释放全部内存（回到未加载状态）。"""
    SESSION.update(data=None, meta={}, wide=None, t=None, report=None, _loaded=False)
    SESSION["_released"] = set()
    return {"state": state(), "frames": available_frames()}


def copy_table(key):
    """复制一张内存表为独立新表（画布「复制/粘贴表节点」生成数据副本，IT-056）。
    深拷贝数据，新表拥有独立 key 与中文名，可单独参与加工/统计，不影响原表。"""
    key = (key or "").strip()
    data = SESSION.get("data")
    if not data or key not in data:
        raise RuntimeError("源表不存在或未加载")
    src = data[key]
    if not isinstance(src, pd.DataFrame):
        raise RuntimeError("该表不支持复制")
    base = f"{key}_副本"
    nk, n = base, 1
    while nk in data:
        n += 1
        nk = f"{base}_{n}"
    data[nk] = src.copy(deep=True)
    lbl = f"{tbl_cn(key)} 副本"
    cfg.register_table_name(nk, lbl)
    cols = list(src.columns)
    return {"key": nk, "name": lbl, "columns": cols, "columns_cn": col_cn_list(cols),
            "rows": int(src.shape[0]), "cols": int(src.shape[1])}


def _join_keys(j, single_field, multi_field):
    """IT-202：解析一路关联的关联键，统一返回列名 list（多键）。

    兼容三种写法：① keys1/keys2 数组（新·推荐）② key1/key2 单键（旧，照常可用）
    ③ 逗号分隔字符串「客户编号,月份」（前端也允许这样填）。"""
    raw = j.get(multi_field)
    if isinstance(raw, (list, tuple)):
        out = [str(x).strip() for x in raw if str(x) and str(x).strip()]
        if out:
            return out
    s = j.get(single_field)
    if isinstance(s, (list, tuple)):
        return [str(x).strip() for x in s if str(x) and str(x).strip()]
    s = "" if s is None else str(s).strip()
    if not s:
        return []
    return [x.strip() for x in s.split(",") if x.strip()]


def canvas_join(base, joins, name=None, confirm=False, key=None):
    """画布 JOIN 节点计算（IT-043/044/051）：主表 + 多路关联表一次拼接。
    每路关联独立选择 关联键(key1=主表侧/key2=关联表侧) 与 连接类型(how: left/inner/right/full)。
    关联表列与主表重名（关联键除外）自动加「表key_」前缀避免冲突。
    结果注册为独立内存表（不覆盖 wide），返回新表 key/名称/行数/列名 与各路 applied。
    key 传参时（IT-166）：同一节点重复运行复用同名结果表，不堆积。"""
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    if base not in data:
        raise ValueError(f"找不到主表 {base}，可选: {[k for k in data][:15]}")
    df = data[base].copy()
    main_cols = int(df.shape[1])
    applied = []
    notes = []   # IT-200：行数膨胀等提示（不拦截，仅告知）
    for j in joins or []:
        rkey = j.get("table")
        if not rkey:
            continue
        if rkey not in data:
            raise ValueError(f"找不到关联表 {rkey}")
        right = data[rkey].copy()
        # IT-202：多键关联——keys1/keys2（数组）优先，兼容旧的单键 key1/key2
        lk_list = _join_keys(j, "key1", "keys1")
        rk_list = _join_keys(j, "key2", "keys2")
        how = (j.get("how") or "left").strip() or "left"
        if how not in ("left", "inner", "right", "full"):
            how = "left"
        if not lk_list or not rk_list:
            raise ValueError(f"关联表「{tbl_cn(rkey)}」未设置关联键")
        # IT-302：关联表的 RowID 是系统自动加的「行索引」，不该跟着拼进结果
        #   （用户反馈：按部门关联后结果里多出一列 node_xx_RowID；RowID 只是索引列）。
        #   结果表自己会带行索引；只有当用户**显式拿 RowID 当关联键**时才保留。
        _drop_rowid = [c for c in right.columns if str(c) == "RowID" and c not in rk_list]
        if _drop_rowid:
            right = right.drop(columns=_drop_rowid)
        if len(lk_list) != len(rk_list):
            raise ValueError(
                f"关联表「{tbl_cn(rkey)}」两侧键数不一致：主表 {len(lk_list)} 个（{'＋'.join(lk_list)}）"
                f" / 关联表 {len(rk_list)} 个（{'＋'.join(rk_list)}）")
        for c in lk_list:
            if c not in df.columns:
                raise ValueError(f"关联键 {c} 不在主表列中：{list(df.columns)[:15]}")
        for c in rk_list:
            if c not in right.columns:
                raise ValueError(f"关联键 {c} 不在关联表「{tbl_cn(rkey)}」列中：{list(right.columns)[:15]}")
        df = df.copy()
        for c in lk_list:
            df[c] = df[c].astype(str).replace("nan", None)
        for c in rk_list:
            right[c] = right[c].astype(str).replace("nan", None)
        prefix = f"{rkey}_"
        dup = [c for c in right.columns if c not in rk_list and c in df.columns]
        if dup:
            right = right.rename(columns={c: prefix + c for c in dup})
        before = set(df.columns)
        df = _guard_join(df, right, lk_list, rk_list, how=how, confirm=confirm, notes=notes)
        applied.append({"table": rkey, "name": tbl_cn(rkey), "key1": lk_list[0], "key2": rk_list[0],
                        "keys1": lk_list, "keys2": rk_list, "how": how,
                        "new_cols": [c for c in df.columns if c not in before]})
    if not applied:
        raise ValueError("还没有配置关联表")
    main_lbl = tbl_cn(base)
    other_lbl = " ⇄ ".join(tbl_cn(a["table"]) for a in applied)
    lbl = (name or "").strip() or f"{main_lbl} ⇄ {other_lbl}"
    # IT-166：有固定 key 则复用（同节点重复运行覆盖），否则自动递增不冲突
    if key:
        nk = key
    else:
        nk, n = f"join_{base}", 1
        while nk in data:
            n += 1
            nk = f"join_{base}_{n}"
    data[nk] = df
    cfg.register_table_name(nk, lbl)
    note = f"画布 JOIN：主表 {main_lbl} + {len(applied)} 路关联"
    if notes:
        note += " ⚠ " + "；".join(notes)
    return {"key": nk, "name": lbl, "rows": int(df.shape[0]), "cols": int(df.shape[1]),
            "columns": list(df.columns), "columns_cn": col_cn_list(df.columns),
            "main_cols": main_cols, "main_name": tbl_cn(base),
            "applied": applied, "warnings": notes, "note": note}


def canvas_materialize(table, methods=None, name=None, cancel=None, key=None):
    """画布（IT-108）：把某表『套方法后』的结果注册为独立内存表，返回新表 key/名称/行数/列名。
    让方法节点（透视/分组聚合/筛选…）的中间结果能被 JOIN/下游运算当作真实表引用。
    key 传参时（IT-166）：同一节点重复运行复用同名结果表，不堆积。"""
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    if table not in data:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})")
    # IT-201：必须建独立副本——IT-093 为省内存让复制节点共享源表引用，但别名共享下
    # 下游任何就地改动都会反向污染源表（实测可复现，且是难排查的静默数据错误）。
    # 这里用「浅拷贝 + CoW」兼顾两头：copy(deep=False) 只复制元数据、共享底层数据块（实测
    # 18 万行×97 列大表复制 10 份内存增量 0MB，深拷贝则需约 8.9GB）；CoW 保证一旦修改副本，
    # 只复制被改的那一列，源表不受影响。省内存与安全性不必二选一。
    df = data[table].copy(deep=False)
    if methods:
        df = _apply_methods(df, methods, ref_frames=_all_frames(), cancel=cancel)
    # IT-166：有固定 key 则复用，否则自动递增不冲突
    if key:
        nk = key
    else:
        nk, n = f"wf_{table}", 1
        while nk in data:
            n += 1
            nk = f"wf_{table}_{n}"
    data[nk] = df
    lbl = (name or "").strip() or f"{tbl_cn(table)}·加工"
    cfg.register_table_name(nk, lbl)
    return {"key": nk, "name": lbl, "rows": int(df.shape[0]), "cols": int(df.shape[1]),
            "columns": list(df.columns), "columns_cn": col_cn_list(df.columns),
            "note": f"画布物化：{tbl_cn(table)} ＋ {len(methods or [])} 个方法"}


def join_match(base, joins, n=5):
    """画布 JOIN 匹配预览（IT-044）：不注册结果，只统计每路关联的匹配情况。
    返回主表总行数 total、每路 {table,name,matched,total,rate,samples（未匹配主表键示例）}。
    IT-202：支持多键（keys1/keys2），按组合键统计匹配；单键行为与旧版完全一致。"""
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    if base not in data:
        raise ValueError(f"找不到主表 {base}")
    df = data[base]
    stats = []
    for j in joins or []:
        rkey = j.get("table")
        if not rkey or rkey not in data:
            continue
        right = data[rkey]
        lk_list = _join_keys(j, "key1", "keys1")
        rk_list = _join_keys(j, "key2", "keys2")
        if not lk_list or not rk_list or len(lk_list) != len(rk_list):
            continue
        if any(c not in df.columns for c in lk_list):
            continue
        if any(c not in right.columns for c in rk_list):
            continue
        # 组合键：多列拼成一行字符串后比较（单键时等价旧逻辑）
        left_s = df[lk_list].astype(str).replace("nan", None).agg(" ".join, axis=1)
        right_keys = set(right[rk_list].astype(str).replace("nan", None).agg(" ".join, axis=1).dropna())
        mask = left_s.isin(right_keys)
        matched = int(mask.sum())
        total = int(len(df))
        samples = [str(v) for v in left_s[~mask].dropna().drop_duplicates().head(n)]
        stats.append({"table": rkey, "name": tbl_cn(rkey), "matched": matched, "total": total,
                      "rate": round(matched / total, 4) if total else 0, "samples": samples,
                      "keys": len(lk_list)})
    return {"total": int(len(df)), "stats": stats}

# IT-322 修（真 bug）：`_PY_SAFE_BUILTINS` 的定义在 v600 之后某次改动里**丢失了**，
#   而 `_py_worker` 一直在引用它 —— 于是任何自由 Python 脚本一执行就
#   `NameError: name '_PY_SAFE_BUILTINS' is not defined`，自由脚本节点彻底不可用
#   （且报错被同类问题一一盖住，前端只能看到莫名的 NameError）。按 v600 基线原样恢复。
_PY_SAFE_BUILTINS = {
    "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict, "enumerate": enumerate,
    "float": float, "int": int, "len": len, "list": list, "max": max, "min": min,
    "range": range, "round": round, "set": set, "sorted": sorted, "str": str, "sum": sum,
    "tuple": tuple, "zip": zip, "isinstance": isinstance, "Exception": Exception,
    "ValueError": ValueError, "TypeError": TypeError, "KeyError": KeyError,
    # IT-326 补：几个「只读 / 纯计算」的常用内置 —— 写代码时 dir(an) 看有哪些口径、type/len 判类型、
    #   map/filter 做列表加工，都是自然动作。沙箱边界**不变**：仍然不给 open / __import__ /
    #   exec / eval / globals / locals（文件与动态执行能力一律不放）。
    "dir": dir, "type": type, "hasattr": hasattr, "getattr": getattr, "callable": callable,
    "repr": repr, "format": format, "map": map, "filter": filter, "iter": iter, "next": next,
    "frozenset": frozenset, "chr": chr, "ord": ord, "divmod": divmod, "pow": pow, "bytes": bytes,
}


# ══════════════════════════════════════════════════════════════════════════════
# IT-326：py 节点「口径通道」—— 沙箱里预置 an 对象
#   用户诉求（2026-09-20）：「我想自定义，自己全部可改、可见」，但口径又不能各存一份。
#   做法：沙箱**仍然禁 import**（安全），但预置一个 an，把工具库脚本里
#     「把表传进来就能算、不依赖 SESSION」的业务口径挂上去。节点里可以直接写：
#         result = an.职务分级(df1["联系人职务"])
#         result = an.月均拜访(df1, df2, "2025-01-01", "2026-09-01")
#   好处：前端随手写（可改可见）＋ 口径仍只有 scripts/lib/ 一份（不分叉）＋ 只给口径、不给文件系统。
#   ⚠ v748 起加新口径：把脚本放进 `scripts/lib/` + 在 `scripts/lib/_registry.json` 的
#     `calibers` 里加一条即可（前端「可用口径」清单自动跟着变）；脚本不在则自动不注册。
#   第 2 列是**口径键** —— 与 _CAL_SCRIPT 的键一致，映射到 scripts/lib/<脚本>.py 的实现。
# ══════════════════════════════════════════════════════════════════════════════
# v748：口径清单改为**从「脚本包」里的口径注册表生成**（不再是硬编码列表）。
#   顺序 = `scripts/lib/_registry.json` 里 calibers 的键序；脚本文件不在就不列。
_PY_CALIBERS = []
for _nm, _e in _REG_CALIBERS.items():
    if _e.get("cn") and _reg_script_ok(_e.get("script")):
        _PY_CALIBERS.append((_e["cn"], _nm, _e.get("desc", ""), _e.get("usage", "")))

# 名字 → 参数提示（报错时用；中文名和英文方法名都能查到）
_PY_CALIBER_ARGS = {}
for _cn, _fn, _desc, _args in _PY_CALIBERS:
    _PY_CALIBER_ARGS[_cn] = _args
    _PY_CALIBER_ARGS[_fn] = _args


def calibers_json():
    """给前端渲染「可用口径」清单（单一源：加口径只改 _PY_CALIBERS）。"""
    return [{"cn": cn, "fn": fn, "desc": desc, "usage": args} for cn, fn, desc, args in _PY_CALIBERS]


class _PyCaliberBroken:
    """构造失败时的替身：一用就给中文原因，别让人看到 NoneType 那种莫名报错。"""

    def __init__(self, err):
        self._err = err

    def __getattr__(self, name):
        raise RuntimeError("系统口径暂时不可用：" + str(self._err))


# ══════════════════════════════════════════════════════════════════════════════
# IT-382：口径一律住**脚本层** —— 这张表把「口径名」映到工具库脚本的实现出口。
#   背景：`_PY_CALIBERS`（py 节点可用口径）与 `_DERIVE_PRESET`（画布派生方法）
#         原来都按 analyzer 的方法名 `getattr(analyzer, 名)` 解析；口径搬到 scripts/lib/
#         之后，这里统一指向脚本（IT-406 起 analyzer 已删，不再有兜底）。
# ══════════════════════════════════════════════════════════════════════════════
# v748：口径名 → 脚本实现，改为**从「脚本包」里的口径注册表生成**；脚本不在就不注册。
#   （IT-408 那条留痕：build_customer_table 曾按「零调用」被删，其实用户 notebook 一直在调
#     —— 所以「零调用」不可作为删口径的依据，这条判据已并入「脚本包」口径注册表管理。）
# v750（IT-456）：编排 / 报表取实现一律走 `_cal_key(口径键)` —— 按**键**取，
#   代码里不再出现任何脚本文件名 ⇒ 改脚本名 / 挪脚本 / 删脚本都不用碰代码。
_CAL_SCRIPT = {}
for _nm, _e in _REG_CALIBERS.items():
    if _reg_script_ok(_e.get("script")):
        _CAL_SCRIPT[_nm] = (_e["script"], _e.get("impl") or "_impl")


def _cal_fn(name):
    """按口径名取实现：**工具库脚本**是口径的唯一归属；取不到返回 None。

    v748 双保险：注册表里没有（未注册）或脚本文件已不在 —— 一律返回 None。
    """
    ent = _CAL_SCRIPT.get(name)
    if not ent:
        return None
    if not _reg_script_ok(ent[0]):
        return None
    try:
        import scripts_lib as _sl
        fn = _sl.lib_impl(ent[0], ent[1])
        return fn if callable(fn) else None
    except Exception:                                       # noqa: BLE001
        return None


class _PyCaliber:
    """py 节点里的口径入口（an.xxx）—— 只转发「传表式」业务口径（实现都在工具库脚本里）。

    不碰 self.data、不给文件/网络能力。用户在前端随意写加工逻辑，
    业务判断标准（职务分级 / 月均拜访…）统一调这里，就不会各存一份口径。
    """

    def __init__(self):
        self._alias = {cn: fn for cn, fn, _d, _a in _PY_CALIBERS}

    def __dir__(self):
        return sorted(set(list(self._alias.keys()) + [fn for _cn, fn, _d, _a in _PY_CALIBERS]))

    def __getattr__(self, name):
        alias = object.__getattribute__(self, "_alias")
        real = alias.get(name, name)
        # IT-406：口径一律走工具库脚本（analyzer 已退场）；取不到就是名字写错了
        fn = _cal_fn(real)
        if fn is None:
            usable = "、".join(list(alias.keys())[:8])
            raise AttributeError(
                "没有叫「%s」的口径。可用：%s …（配置面板点「可用口径」看全部）" % (name, usable))
        _args_hint = _PY_CALIBER_ARGS.get(name, "")

        def _call(*a, **kw):
            try:
                return fn(*a, **kw)
            except (KeyError, AttributeError) as e:
                raise RuntimeError(
                    "口径「%s」调用失败：%s。这个口径要把表显式传进来 —— 用法：%s" % (name, e, _args_hint)) from None
            except TypeError as e:
                raise RuntimeError("口径「%s」参数不对：%s  用法：%s" % (name, e, _args_hint)) from None

        return _call


def _make_py_caliber():
    """给沙箱造口径对象；失败也不影响脚本本身执行（降级成会报中文原因的替身）。"""
    try:
        return _PyCaliber()
    except Exception as e:                                     # noqa: BLE001
        return _PyCaliberBroken(e)


# ══════════════════════════════════════════════════════════════════════════════
# IT-335：py 节点「脚本库通道」—— 沙箱里预置 lib 对象
#   用户诉求（2026-09-20）：「在整合的 python 脚本中我调用脚本库的功能，我想可以自己调用
#     方法去调用，也可以用图形化的界面去配置。就是跟 python 的调用方法是一样的。」
#   做法：把 scripts/lib/*.py 的 run() 按**脚本名**挂成 lib 的方法，节点里直接写：
#       result = lib.职务分级(df1, 职务列="联系人职务")
#       result = lib["数值达标评级"](df1, 低阈值=80)          # 名字带奇怪字符时用下标
#   参数签名与「库脚本」页面上的表单完全同源（都走 scripts_lib.introspect_file），
#   所以「照着表单填」和「照着 python 写」得到的调用是同一件事。
#   ⚠ 沙箱边界不变：仍然不给 import / 文件读写 —— lib 只暴露各脚本的 run() 函数本身。
# ══════════════════════════════════════════════════════════════════════════════
class _PyLib:
    """py 节点里的脚本库入口（lib.xxx）。懒加载：脚本没用到 lib 就零开销。"""

    def __init__(self):
        self.__dict__["_fns"] = None
        self.__dict__["_sigs"] = {}
        self.__dict__["_bad"] = {}

    def _load(self):
        fns = self.__dict__.get("_fns")
        if fns is not None:
            return fns
        fns = {}
        try:
            import scripts_lib as _sl
            items = [x for x in _sl.list_scripts() if x.get("lib")]
        except Exception as e:                                  # noqa: BLE001
            self.__dict__["_sigs"] = {"__err__": str(e)}
            items = []
        for it in items:
            stem = it.get("stem") or it.get("name", "")[:-3]
            try:
                src = _sl.code_of(it["name"], True) or ""
                # IT-375：与 scripts_lib 的加载对齐 —— 那边注入了 pd/np，这里原先只给 __name__，
                #   于是「用了 pd. 但没 import pandas」的脚本在 py 节点里调 lib.<脚本> 会 NameError
                #   （工具页点运行却是好的，两条路表现不一致 = 最难查的那种）。
                ns = {"__name__": "__pylib_%s__" % stem, "pd": _sl._pd(), "np": _sl._np()}
                exec(compile(src, it["name"], "exec"), ns)
                fn = ns.get("run")
                if not callable(fn):
                    continue

                def _mk(f):
                    def _call(*a, **kw):
                        out = f(*a, **kw)
                        # 库脚本可以返回 (DataFrame, 说明) —— 节点里只关心表
                        if isinstance(out, tuple) and len(out) == 2:
                            return out[0]
                        return out
                    return _call

                fns[stem] = _mk(fn)
                self.__dict__["_sigs"][stem] = it.get("params") or []
            except Exception as e:                              # noqa: BLE001
                self.__dict__["_bad"][stem] = str(e)
                continue
        self.__dict__["_fns"] = fns
        return fns

    def scripts(self):
        """可用脚本名清单（+ 各自的参数名），方便在节点里 dir(lib) / print(lib.scripts())。"""
        self._load()
        return {k: [p.get("name") for p in v if p.get("role") == "param"]
                for k, v in self.__dict__["_sigs"].items() if not k.startswith("__")}

    def __dir__(self):
        return sorted(self._load().keys())

    def __getitem__(self, name):
        return self._get(name)

    def __getattr__(self, name):
        return self._get(name)

    def _get(self, name):
        if isinstance(name, str) and name.startswith("_"):
            raise AttributeError(name)
        fns = self._load()
        fn = fns.get(name)
        if fn is None:
            bad = self.__dict__.get("_bad") or {}
            if name in bad:
                raise RuntimeError("脚本「%s」加载失败：%s" % (name, bad[name]))
            usable = "、".join(list(fns)[:10])
            raise AttributeError("脚本库里没有「%s」。可用：%s …（面板点「调用脚本库」看全部）" % (name, usable))

        def _call(*a, **kw):
            try:
                return fn(*a, **kw)
            except TypeError as e:
                sig = [p.get("name") for p in (self.__dict__["_sigs"].get(name) or [])
                       if p.get("role") == "param"]
                raise RuntimeError("脚本「%s」参数不对：%s。它的参数是：%s"
                                   % (name, e, "、".join(sig) or "（无）")) from None
        return _call


def _make_py_lib():
    """给沙箱造脚本库对象；失败也不影响脚本本身执行。"""
    try:
        return _PyLib()
    except Exception as e:                                     # noqa: BLE001
        return _PyCaliberBroken(e)


def _py_wrap(script, nargs):
    """把「含顶层 return」的脚本包成函数体（IT-362），让 `return df1, df2` 这类写法合法。

    df1..dfN 变成形参，原样传入；return 出来的东西就是脚本的产出（一个 / 多个都行）。
    只有检测到顶层 return（普通 exec 会 SyntaxError）时才走这条路 —— 其余脚本不受影响。
    ⚠ 已知边界：三引号多行字符串会被整体缩进、内容随之改变。若脚本里既有顶层 return 又用到
      多行字符串，走**方法式写法**（`def run(df1, df2): … return …`，见 `_call_run`）即可绕开 ——
      那条路径不缩进任何东西；也可以改用 `result = (df1, df2)` 写法（同样支持多输出）。
    """
    args = ["df%d" % (i + 1) for i in range(int(nargs or 1))]
    body = "\n".join(("    " + ln) if ln.strip() else ln for ln in script.split("\n"))
    return "def _py_user_fn(%s):\n%s\n" % (", ".join(args), body)


def _call_run(fn, payload):
    """IT-435：调用脚本里**显式定义**的 run() —— 「传参 → return」的方法式写法。

    用户 2026-10-01 定案：Python 节点的标准样式是「df1/df2 是传进来的参数，用 return 交结果」。
    简化写法（直接写语句 + return）由 `_py_wrap` 承担；这里负责等价的方法式写法：

        def run(df1, df2):
            return df1.merge(df2, on='客户编号', how='left')

    ⚠ 没有这个函数时，「定义了 run 却没别的输出」会**静默落回 df1**（输出一张和输入
      一模一样的表）—— 那是最难察觉的一类错。参数个数对不上时也给可读理由，不甩裸 TypeError。
    """
    import inspect
    n = len(payload)
    try:
        ps = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        ps = []
    pos = [p for p in ps if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    need = len([p for p in pos if p.default is p.empty])
    most = None if any(p.kind == p.VAR_POSITIONAL for p in ps) else len(pos)
    if n < need or (most is not None and n > most):
        want = str(need) if (most is None or most == need) else "%d~%d" % (need, most)
        raise RuntimeError(
            "脚本里定义了 run(...)，但它要 %s 个参数，而本节点接了 %d 张输入表 —— "
            "请把 run 的参数写成 df1, df2…（与接入的输入表一一对应）" % (want, n))
    return fn(*payload)


def _py_norm_outputs(res):
    """IT-362：把脚本产出归一成 DataFrame 列表（支持多输入多输出）。

    接受：单个 DataFrame ｜ (df1, df2…) ｜ [df1, df2…]（元素允许 (df, 说明) 元组，取自库脚本口径）。
    非 DataFrame 一律明确报错并指出是第几个 —— 不静默丢弃（静默丢弃会让用户以为少输出了一张表）。
    """
    if res is None:
        return []
    if isinstance(res, pd.DataFrame):
        return [res]
    if isinstance(res, (tuple, list)):
        out = []
        for i, it in enumerate(list(res), 1):
            if isinstance(it, tuple) and len(it) == 2 and isinstance(it[0], pd.DataFrame):
                it = it[0]                      # 库脚本允许返回 (df, 说明)
            if not isinstance(it, pd.DataFrame):
                raise RuntimeError(
                    f"第 {i} 个输出不是表（DataFrame），而是 {type(it).__name__} —— "
                    f"多输出请写 `return df1, df2` 或 `result = (df1, df2)`")
            out.append(it)
        return out
    raise RuntimeError(f"脚本输出不是表（DataFrame），而是 {type(res).__name__}")


def _py_worker(q, script, payload, limit_mb):
    """沙箱子进程：独立进程执行脚本，结果经队列回传；打印内容单独收集。"""
    import traceback
    # IT-328：`resource` 是 Unix-only 模块 —— Windows 上 import 直接 ModuleNotFoundError，
    #   子进程还没来得及进 try 就崩，前端只能看到「脚本无输出」（= py 节点在 Windows 上不可用）。
    #   连 import 一起兜住；没有内存上限就靠超时兜底（该上限本就是唤起级防护、非关键）。
    try:
        import resource as _res
    except Exception:
        _res = None
    # IT-322 修：这里原来引用的是 `_PY_PRINT_BUF`，而该名字**全项目都没有定义**（只在下面三处被用）——
    #   后果：脚本一执行就 NameError，而且 except 分支里那句 `list(_PY_PRINT_BUF)` 又把**真实报错盖掉**，
    #   前端只能拿到「_PY_PRINT_BUF is not defined」这种莫名其妙的错误（自由脚本预览/运行全废）。
    #   改为子进程局部缓冲：语义不变（收集 print），且不会跨进程写到主进程的全局变量上。
    _print_buf = []
    try:
        # macOS 下 RLIMIT_AS 为 unlimited 时禁止下调（setrlimit 抛 ValueError），该内存上限仅为
        # 唤起级别防护、非关键；设置失败则跳过、靠超时兜底，保证 py_run 在各类环境下可运行。
        if _res is not None:
            _res.setrlimit(_res.RLIMIT_AS, (int(limit_mb) * 1024 * 1024, int(limit_mb) * 1024 * 1024))
    except (ValueError, OSError, AttributeError):
        pass
    try:
        builtins = dict(_PY_SAFE_BUILTINS)
        builtins["print"] = lambda *a, **k: _print_buf.append(" ".join(str(x) for x in a))
        # IT-326：预置口径入口 an —— 前端可写 an.职务分级(df1["联系人职务"]) 直接调系统口径。
        # IT-335：再预置脚本库入口 lib —— 前端可写 lib.职务分级(df1, 职务列="联系人职务")，
        #   与「库脚本」页面上按表单填参运行是同一件事（同一份 run / 同一份签名）。
        #   只给口径与库函数，不给 import / 文件系统（沙箱其余限制一条没松）。
        ns = {"pd": pd, "__builtins__": builtins,
              "an": _make_py_caliber(), "lib": _make_py_lib()}
        for i, df in enumerate(payload, 1):
            ns[f"df{i}"] = df
        # IT-362：支持「return 多表」写法（return df1, df2 …）。
        #   顶层 return 在 exec 里是 SyntaxError（"'return' outside function"）——检测到就自动把脚本包成
        #   函数再调用（df1..dfN 作形参），于是 return 的语义跟用户直觉完全一致，写几个就有几个输出。
        #   正常脚本（result = … / 直接改 df1）依旧走原来的 exec 路径，行为一个字没变。
        try:
            code = compile(script, "<script>", "exec")
            wrapped = False
        except SyntaxError as _se:
            if not ("return" in str(_se) and "outside function" in str(_se)):
                raise
            code = compile(_py_wrap(script, len(payload)), "<script>", "exec")
            wrapped = True
        exec(code, ns)
        if wrapped:
            result = ns["_py_user_fn"](*payload)
            if result is None:
                result = ns.get("result")
        else:
            result = ns.get("result")
            if result is None:
                # IT-435：方法式等价写法 —— 脚本里显式定义 run(df1, df2, …)，按输入表个数调用它。
                #   缺这段时「写了 def run 却没有 result」会静默落回 df1（输出与输入一模一样的表），
                #   正是标准化要消灭的那种「写得乱七八糟却不报错」。
                _run = ns.get("run")
                if callable(_run):
                    result = _call_run(_run, payload)
        if result is None:
            # 兼容兜底（老行为）：没有 return / result / run 时输出第一个输入表。
            #   IT-435：加一条提示 —— 不改行为，只让「你以为它没输出、其实吐了一张原样表」可见。
            _print_buf.append(
                "[提示] 脚本没有 return，也没有 result —— 已按约定原样输出第一个输入表 df1。"
                "想明确指定输出，请用标准写法：return 表1, 表2")
            result = ns.get("df1")
        q.put(("ok", result, list(_print_buf)))
    except Exception:
        q.put(("err", traceback.format_exc(), list(_print_buf)))


def py_run(base, tables=None, script=None, name=None, timeout=20, limit_mb=2048, preview=False, key=None):
    """画布 Python 脚本节点执行（IT-047/G33，类 KNIME Python Script）。
    输入表按端口顺序映射为 df1/df2/…（DataFrame），脚本产出 result 变量或直接修改 df1。
    独立子进程执行：超时 kill + 内存上限（RLIMIT_AS）+ 白名单内建，防死循环/内存爆/危险调用。
    结果注册为独立内存表 py_result*，返回列/行数与执行日志。
    key 传参时（IT-166）：同一节点重复运行复用同名结果表，不堆积。"""
    data = SESSION.get("data")
    if not data:
        raise RuntimeError("请先加载数据（Load）")
    if base not in data:
        raise ValueError(f"找不到输入表 {base}，可选: {[k for k in data][:15]}")
    script = (script or "").strip()
    if not script:
        raise RuntimeError("脚本为空，请先输入 Python 代码")
    payload = [data[base]]
    for t in (tables or []):
        if t and t in data and t != base:
            payload.append(data[t])
    # IT-328：Windows 没有 fork —— `get_context("fork")` 直接 ValueError，py 节点在 Windows 上
    #   根本起不来。改为「优先 fork（macOS/Linux：快，且不必重复 import 主模块），取不到则 spawn」。
    #   注：spawn 子进程会重新 import 主模块（app.py 顶层会执行一次，秒级开销）—— 这是 Windows
    #   的固有代价；脚本/输入表/队列都可 pickle，功能一致。
    try:
        ctx = _mp.get_context("fork")
    except ValueError:
        ctx = _mp.get_context("spawn")
    q = ctx.Queue()
    p = ctx.Process(target=_py_worker, args=(q, script, payload, int(limit_mb or 2048)))
    p.start()
    # IT-200：必须「先取结果、再 join 进程」——反过来会死锁。
    # Queue 底层是管道（缓冲区约 64KB）：子进程 put 大结果时会阻塞等父进程读，
    # 而父进程若先 p.join() 傻等子进程结束，双方互等 → 结果稍大就必然卡到超时
    # （实测：head(10) 0.09s 正常，返回 5000 行全量则永久挂起）。
    try:
        status, result, logs = q.get(timeout=float(timeout or 20))
    except _queue.Empty:
        # 取不到结果：区分「死循环真超时」与「进程异常退出无输出」
        if p.is_alive():
            p.terminate()
            p.join(2)
            raise RuntimeError(f"脚本执行超时（>{timeout}s），可能陷入死循环，已强制终止")
        p.join(2)
        raise RuntimeError("脚本无输出（进程可能被系统终止）")
    else:
        p.join(2)
        if p.is_alive():      # 结果已取到但进程未退出（极少见），收尾
            p.terminate()
            p.join(1)
    try:
        q.close()
    except Exception:
        pass
    if status == "err":
        raise RuntimeError(f"脚本执行出错：\n{result}")
    # IT-362：多输出 —— 单个 DataFrame / (df1, df2) / [df1, df2] 都能收；逐个元素校验，
    #   只要有一个不是 DataFrame 就明确报错（指出第几个），绝不静默丢弃（否则用户以为少输出了一张表）
    outs = _py_norm_outputs(result)
    if not outs:
        raise RuntimeError(
            "脚本没有拿到可输出的表。标准写法是在脚本末尾写 `return 表1, 表2`"
            "（或定义一个 `def run(df1, df2):` 用 return 交结果）；"
            "也可以给 result 变量赋值，或者只对 df1 加列 / 筛选后原样输出")
    for i, od in enumerate(outs, 1):
        if od is None or od.shape[0] is None:
            raise RuntimeError(f"第 {i} 个输出无法转为表格")
    if preview:
        # 预览模式：每张表各返回列 + 前若干行，不落盘、不注册结果表（供编辑器 Jupyter 风格实时预览）
        def _cell(v):
            if v is None or (hasattr(v, "__len__") and not isinstance(v, str) and len(v) == 0):
                return ""
            try:
                if pd.isna(v):
                    return ""
            except Exception:
                pass
            # IT-322 修（真 bug）：numpy 标量（int64 / float64 / bool_）不能直接 JSON 序列化 ——
            #   原来这里原样返回，导致**任何含数值列的 py 预览都 500**
            #   （"Object of type int64 is not JSON serializable"），自由脚本功能等于不可用。
            #   numpy 标量都有 .item()；时间类对象走 isoformat；其余兜底转字符串，保证一定能序列化。
            if hasattr(v, "item"):
                try:
                    return v.item()
                except Exception:
                    pass
            if hasattr(v, "isoformat"):
                try:
                    return v.isoformat()
                except Exception:
                    pass
            if isinstance(v, (str, int, float, bool)):
                return v
            return str(v)
        # IT-362：每个输出各打一个预览包 → 前端按「输出1 / 输出2 …」标签页展示
        def _pack(df):
            pr = df.reset_index(drop=True)
            head = pr.head(8)
            return {"rows": int(pr.shape[0]), "cols": int(pr.shape[1]),
                    "columns": list(pr.columns), "columns_cn": col_cn_list(pr.columns),
                    "preview": {"cols": [str(c) for c in head.columns],
                                "cn": [col_cn(str(c)) for c in head.columns],
                                "data": [[_cell(head.iat[r, c]) for c in range(head.shape[1])] for r in range(head.shape[0])]}}
        packs = [_pack(o) for o in outs]
        p0 = packs[0]
        return {"key": None, "name": (name or "").strip() or "Python 脚本结果", "rows": p0["rows"],
                "cols": p0["cols"], "columns": p0["columns"],
                "columns_cn": p0["columns_cn"], "logs": logs,
                "outputs": packs, "preview": p0["preview"],
                "note": f"Python 脚本预览：{base} + {len(payload) - 1} 个输入表"
                        + (f"，共 {len(packs)} 个输出表" if len(packs) > 1 else "")}
    # IT-166：有固定 key 则复用（同节点重复运行覆盖），否则自动递增不冲突
    if key:
        nk = key
    else:
        nk, n = "py_result", 1
        while nk in data:
            n += 1
            nk = f"py_result_{n}"
    # IT-362：多输出依次注册 —— 第一个沿用原 key（老行为不变，单输出时对外完全等价），
    #   其余按 _2 / _3 递增。key 固定（来自节点）时重复运行仍然覆盖自己、不堆积，跑到第几个就是第几个端口。
    base_lbl = (name or "").strip() or f"Python 脚本结果"
    outs_info = []
    for i, od in enumerate(outs):
        k = nk if i == 0 else f"{nk}_{i + 1}"
        data[k] = od.reset_index(drop=True)
        lbl = base_lbl if len(outs) == 1 else f"{base_lbl} · 输出{i + 1}"
        cfg.register_table_name(k, lbl)
        outs_info.append({"key": k, "name": lbl, "rows": int(od.shape[0]), "cols": int(od.shape[1]),
                          "columns": list(od.columns), "columns_cn": col_cn_list(od.columns)})
    f0 = outs_info[0]
    return {"key": f0["key"], "name": f0["name"], "rows": f0["rows"], "cols": f0["cols"],
            "columns": f0["columns"], "columns_cn": f0["columns_cn"], "logs": logs,
            "keys": [o["key"] for o in outs_info], "outputs": outs_info,
            "note": f"Python 脚本：{base} + {len(payload) - 1} 个输入表"
                    + (f" → {len(outs_info)} 个输出表" if len(outs_info) > 1 else "")}


# ────────────────────────── 7. 可视化取数（ECharts 前端驱动） ──────────────────────────
VIZ_AGGS = ["sum", "mean", "count", "nunique", "min", "max", "median", "first"]
VIZ_AGG_LBL = {"sum": "求和", "mean": "平均", "count": "计数", "nunique": "去重数",
               "min": "最小", "max": "最大", "median": "中位数", "first": "首值"}


def viz_columns(table):
    """可视化：列出某表全部列及类型（num/date/text），前端据此决定能拖进哪个槽位。"""
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})，请先加载/生成")
    cols = []
    for c in df.columns:
        s = df[c]
        if pd.api.types.is_numeric_dtype(s):
            t = "num"
        elif pd.api.types.is_datetime64_any_dtype(s):
            t = "date"
        else:
            # 剪贴板/文本导入的列常为 object：若大半非空值都能解析成数字，仍按数值列处理
            try:
                num = pd.to_numeric(s, errors="coerce")
                t = "num" if num.notna().any() and num.notna().sum() >= max(2, int(num.notna().count() * 0.6)) else "text"
            except Exception:
                t = "text"
        cols.append({"name": str(c), "cn": col_cn(str(c)), "type": t})
    return {"table": table, "name": tbl_cn(table),
            "rows": int(df.shape[0]), "cols": cols}


def _apply_viz_filters(df, filters):
    """可视化筛选：filters=[{col, op, val}]，在取数/聚合前过滤源数据。"""
    for f in filters or []:
        col = str(f.get("col") or "")
        op = str(f.get("op") or "contains")
        val = f.get("val")
        if not col or col not in df.columns:
            continue
        if op in ("is_empty", "not_empty"):
            if op == "is_empty":
                df = df[df[col].isna() | (df[col].astype(str).str.strip() == "")]
            else:
                df = df[df[col].notna() & (df[col].astype(str).str.strip() != "")]
            continue
        if val is None or str(val) == "":
            continue
        s = df[col].astype(str)
        if op == "contains":
            df = df[s.str.contains(str(val), na=False, regex=False)]
        elif op == "not_contains":
            df = df[~s.str.contains(str(val), na=False, regex=False)]
        elif op == "eq":
            df = df[s == str(val)]
        elif op == "neq":
            df = df[s != str(val)]
        elif op in ("gt", "gte", "lt", "lte"):
            num = pd.to_numeric(df[col], errors="coerce")
            try:
                nv = float(val)
            except Exception:
                continue
            if op == "gt":
                df = df[num > nv]
            elif op == "gte":
                df = df[num >= nv]
            elif op == "lt":
                df = df[num < nv]
            else:
                df = df[num <= nv]
        elif op == "in":
            vals = [v.strip() for v in str(val).split(",") if v.strip()]
            if vals:
                df = df[s.isin(vals)]
        elif op in ("between", "not_between"):
            # IT-252：区间筛选（val = "下限,上限"，也接受 "~" 分隔；数值列按数值比，文本/ISO 日期按字符串比）
            parts = [p.strip() for p in str(val).replace("~", ",").split(",") if p.strip()]
            if len(parts) != 2:
                continue
            a, b = parts
            if pd.api.types.is_numeric_dtype(df[col]):
                num = pd.to_numeric(df[col], errors="coerce")
                try:
                    av, bv = float(a), float(b)
                except Exception:
                    continue
                lo, hi = (av, bv) if av <= bv else (bv, av)
                m = (num >= lo) & (num <= hi)
            else:
                lo, hi = (a, b) if a <= b else (b, a)
                m = (s >= lo) & (s <= hi)
            df = df[~m] if op == "not_between" else df[m]
    return df


def viz_data(table, dims=None, measures=None, agg="sum", limit=3000, filters=None, extra=None):
    """可视化取数（长表格式，前端再按图表类型透视成系列）。
    dims=维度列（最多 2：第一个作 X，第二个作分组/系列）；
    measures=[{col, agg}] 数值列清单，agg 缺省用外层 agg；
    agg=none 返回明细原始行（超限抽样 limit 行）；
    filters=[{col, op, val}] 取数前先按条件过滤源数据。
    extra=[{col, kind}] 额外透传列（可视化「标记」用，IT-251）：
      kind='dim' → 聚合模式并入分组键（等价 Tableau「详细信息」的粒度）；
      kind='val' → 聚合模式按同口径聚合出一列（需已有 measures）；
      明细模式一律原样带出。返回列顺序固定为 [维度…, 度量…, 额外…]，
      并附 n_dim / n_measure 供前端切分（不传 extra 时行为与旧版一致）。
    无 measures 时按维度计数（频率图）。"""
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})，请先加载/生成")
    df = _apply_viz_filters(df, filters)
    dims = [str(d) for d in (dims or []) if d]
    for d in dims:
        if d not in df.columns:
            raise ValueError(f"维度列「{col_cn(d)}」不在表 {tbl_cn(table)}")
    ms = []
    for m in (measures or []):
        if isinstance(m, dict) and m.get("col") and str(m["col"]) in df.columns:
            col = str(m["col"])
            ms.append({"col": col, "agg": str(m.get("agg") or agg or "sum")})

    # IT-251：额外透传列（可视化「标记」：标签 / 工具提示 / 大小 / 颜色 / 详细信息）
    _used = set(dims) | {m["col"] for m in ms}
    ex = []
    for e in (extra or []):
        c = str((e or {}).get("col") or "")
        if not c or c in _used or c not in df.columns:
            continue
        _used.add(c)
        ex.append({"col": c, "kind": "val" if str((e or {}).get("kind") or "dim") == "val" else "dim"})
    ex_dims = [e["col"] for e in ex if e["kind"] == "dim"]
    ex_vals = [e["col"] for e in ex if e["kind"] == "val"]

    # 明细模式：返回选中列原始行
    if str(agg).lower() == "none":
        keep = list(dict.fromkeys([d for d in dims] + [m["col"] for m in ms] + [e["col"] for e in ex]))
        if not keep:
            raise ValueError("请至少选择一个字段")
        sub = df[keep].copy()
        for c in sub.columns:
            if sub[c].dtype == object:
                sub[c] = sub[c].astype(str).replace("nan", "", regex=False)
        total = int(len(sub))
        sampled = total > limit
        if sampled:
            sub = sub.sample(n=limit, random_state=7)
        rows = [[_native(v) for v in r] for _, r in sub.iterrows()]
        return {"columns": keep, "columns_cn": col_cn_list(keep), "rows": rows,
                "total": total, "sampled": sampled, "mode": "detail",
                "n_dim": len(dims), "n_measure": len(ms)}

    # 汇总模式：groupby 维度 + 聚合
    if not dims:
        raise ValueError("请选择至少一个维度列")
    keys = dims[:2] + ex_dims
    sub = df.copy()
    for d in keys:
        sub[d] = sub[d].astype(str).replace("nan", "", regex=False)
    g = sub.groupby(keys, dropna=False, sort=True)
    if ms:
        gmap, aliases = {}, {}
        for m in (ms + [{"col": c, "agg": (agg if agg in VIZ_AGGS else "sum")} for c in ex_vals]):
            col = m["col"]
            # 剪贴板/文本列是 object dtype：聚合前先转数值，避免 sum/mean 报「No numeric types to aggregate」
            if not pd.api.types.is_numeric_dtype(sub[col]):
                sub[col] = pd.to_numeric(sub[col], errors="coerce")
            alias = f"{col_cn(col)}（{VIZ_AGG_LBL.get(m['agg'], m['agg'])}）"
            gmap[col] = m["agg"] if m["agg"] in VIZ_AGGS else "sum"
            aliases[col] = alias
        df2 = g.agg(gmap).rename(columns=aliases).reset_index()
        # IT-251：固定列序 [维度, 度量, 额外维度, 额外数值]，前端按 n_dim/n_measure 切分
        order = dims + [aliases[m["col"]] for m in ms if m["col"] in aliases] \
            + ex_dims + [aliases[c] for c in ex_vals if c in aliases]
        order = [c for c in order if c in df2.columns]
        if order:
            df2 = df2[order]
        n_measure = len(ms)
    else:
        df2 = g.size().reset_index(name="计数")
        order = [c for c in (dims + ex_dims) if c in df2.columns]
        if order:
            df2 = df2[order + ["计数"]]
        n_measure = 1
    columns = [str(c) for c in df2.columns]
    rows = [[_native(v) for v in r] for _, r in df2.iterrows()]
    return {"columns": columns, "columns_cn": col_cn_list(columns), "rows": rows,
            "total": int(len(sub)), "mode": "agg", "n_dim": len(dims), "n_measure": n_measure}


def viz_values(table, col, limit=300):
    """IT-406：取某列的去重值（供可视化筛选「值列表」的下拉选项）。
    返回 {col, col_cn, values:[{v, n}], total}，按出现次数倒序；超出 limit 只返回前 limit 个。"""
    df = _resolve_frame(table)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table)}」({table})，请先加载/生成")
    c = str(col or "")
    if not c or c not in df.columns:
        raise ValueError(f"列「{col_cn(col)}」不在表 {tbl_cn(table)}")
    s = df[c].astype(str).replace("nan", "", regex=False)
    vc = s.value_counts(dropna=False)
    try:
        lim = int(limit or 300)
    except Exception:
        lim = 300
    if lim <= 0:
        lim = 300
    values = [{"v": str(k), "n": int(v)} for k, v in vc.head(lim).items()]
    return {"col": c, "col_cn": col_cn(c), "values": values, "total": int(vc.shape[0])}


# ────────────────────────── 7. AI 分析（OpenAI 兼容接口） ──────────────────────────
AI_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "configs", "ai", "ai_config.json")   # IT-363：configs/ai/ 分类目录
AI_DEFAULTS = {"base_url": "https://api.openai.com/v1",
               "model": "gpt-4o-mini", "api_key": "", "temperature": 0.3}

# IT-365：厂商预置表 —— 界面只让选厂商+模型，接口地址自动带出（唯一来源在后端，前端从 /api/ai/config 读）
AI_VENDOR_PRESETS = [
    {"id": "deepseek", "name": "DeepSeek 深度求索", "base": "https://api.deepseek.com/v1",
     "models": [{"id": "deepseek-chat", "name": "DeepSeek V3 · 通用对话"},
                {"id": "deepseek-reasoner", "name": "DeepSeek R1 · 深度思考"}]},
    {"id": "moonshot", "name": "Kimi 月之暗面", "base": "https://api.moonshot.cn/v1",
     "models": [{"id": "moonshot-v1-8k", "name": "Moonshot 8K"},
                {"id": "moonshot-v1-32k", "name": "Moonshot 32K"},
                {"id": "moonshot-v1-128k", "name": "Moonshot 128K"}]},
    {"id": "qwen", "name": "通义千问 · 阿里", "base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
     "models": [{"id": "qwen-turbo", "name": "Qwen Turbo · 快"},
                {"id": "qwen-plus", "name": "Qwen Plus · 均衡"},
                {"id": "qwen-max", "name": "Qwen Max · 强"}]},
    {"id": "glm", "name": "智谱 GLM", "base": "https://open.bigmodel.cn/api/paas/v4",
     "models": [{"id": "glm-4-flash", "name": "GLM-4-Flash · 免费快"},
                {"id": "glm-4-plus", "name": "GLM-4-Plus · 强"}]},
    {"id": "openai", "name": "OpenAI", "base": "https://api.openai.com/v1",
     "models": [{"id": "gpt-4o-mini", "name": "GPT-4o mini · 便宜"},
                {"id": "gpt-4o", "name": "GPT-4o"}]},
]


def ai_vendor_of(base_url):
    """IT-365：按接口地址反查厂商 id（老配置进来也能正确回显是哪个厂商）。"""
    b = str(base_url or "").strip().rstrip("/").lower()
    if not b:
        return ""
    for v in AI_VENDOR_PRESETS:
        vb = v["base"].rstrip("/").lower()
        if b == vb or b.startswith(vb + "/") or vb.startswith(b + "/"):
            return v["id"]
    return ""


def ai_get_config():
    merged = dict(AI_DEFAULTS)
    d = {}
    try:
        d = json.loads(Path(AI_CONFIG_PATH).read_text(encoding="utf-8"))
        for k in AI_DEFAULTS:
            if k in d:
                merged[k] = d[k]
    except Exception:
        pass
    # IT-365 B2：自定义快捷问题也要从文件读回来（否则存了读不出——上面只拷贝了 4 个固定键）
    if isinstance(d, dict) and d.get("quick_questions") is not None:
        merged["quick_questions"] = d.get("quick_questions")
    merged["vendors"] = AI_VENDOR_PRESETS          # 厂商清单（不落盘）
    merged["vendor"] = ai_vendor_of(merged.get("base_url", ""))
    merged["quick_questions"] = ai_quick_questions(merged)
    return merged


def ai_quick_questions(cfg=None):
    """取出「自定义快捷问题」清单：存的是 [{id,title,prompt}]，容忍历史脏数据（只放字符串也可以）。"""
    src = cfg if isinstance(cfg, dict) else None
    if src is None:
        try:
            src = json.loads(Path(AI_CONFIG_PATH).read_text(encoding="utf-8"))
        except Exception:
            src = {}
    raw = src.get("quick_questions") or []
    out, i = [], 0
    for it in raw:
        if isinstance(it, dict):
            title, prompt = str(it.get("title") or "").strip(), str(it.get("prompt") or "").strip()
        else:
            title, prompt = str(it or "").strip(), str(it or "").strip()
        if not prompt:
            continue
        i += 1
        out.append({"id": str((it or {}).get("id") or ("q%d" % i)) if isinstance(it, dict) else ("q%d" % i),
                    "title": title or (prompt[:14] + "…"), "prompt": prompt})
    # IT-369：按**标题去重**（倒序保留最后一条）。同名胶囊在界面上分不出来，看着就像"重复了"；
    #   而且重复保存 / 早期测试残留都会塞进同名项（用户 2026-09-26 截图里那三连「按渠道汇总」就是）。
    seen, uniq = set(), []
    for q in reversed(out):
        t = q.get("title") or ""
        if t in seen:
            continue
        seen.add(t)
        uniq.append(q)
    return list(reversed(uniq))


def ai_save_config(partial):
    cur = ai_get_config()
    for k in ("base_url", "model", "api_key", "temperature"):
        if partial.get(k) is not None:
            cur[k] = partial[k]
    # IT-365 B2：自定义快捷问题（整体覆盖，最多 20 条）
    if partial.get("quick_questions") is not None:
        raw = partial.get("quick_questions") or []
        keep = []
        for i, it in enumerate(raw[:20]):
            if isinstance(it, dict):
                p = str(it.get("prompt") or "").strip()
                if not p:
                    continue
                keep.append({"id": str(it.get("id") or ("q%d" % (i + 1))),
                             "title": str(it.get("title") or p[:14]).strip(), "prompt": p})
            elif str(it or "").strip():
                keep.append({"id": "q%d" % (i + 1), "title": str(it).strip()[:14], "prompt": str(it).strip()})
        cur["quick_questions"] = keep
    # IT-365：vendors / vendor 只是给界面用的清单，不落盘
    for k in ("vendors", "vendor"):
        cur.pop(k, None)
    Path(AI_CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    Path(AI_CONFIG_PATH).write_text(json.dumps(cur, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    return ai_mask_config(cur)


def ai_mask_config(ac=None):
    ac = ac or ai_get_config()
    cp = dict(ac)
    if cp.get("api_key"):
        cp["api_key"] = cp["api_key"][:4] + "••••" + cp["api_key"][-2:]
    return cp


def _ai_call(endpoint, payload, ac):
    url = ac["base_url"].rstrip("/") + endpoint
    headers = {"content-type": "application/json"}
    if ac.get("api_key"):
        headers["authorization"] = "Bearer " + ac["api_key"]
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ai_test_connection():
    ac = ai_get_config()
    if not ac.get("api_key"):
        raise ValueError("未配置 API Key")
    payload = {"model": ac["model"],
               "messages": [{"role": "user", "content": "请只回复：OK"}],
               "temperature": 0, "max_tokens": 8}
    r = _ai_call("/chat/completions", payload, ac)
    return {"ok": True, "reply": (r.get("choices") or [{}])[0].get("message", {}).get("content", "")}


def _frame_to_text(table_key, rows=40, max_col=50):
    """把表转成给 AI 的紧凑 TSV 文本（脱敏友好，只取前几行）。"""
    df = _resolve_frame(table_key)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table_key)}」({table_key})，请先加载/生成")
    total = int(df.shape[0])
    df = df.iloc[:rows]
    cols = list(df.columns)[:max_col]
    lines = ["\t".join(cols)]
    for _, row in df.iterrows():
        lines.append("\t".join("" if _native(row.get(c)) is None else str(_native(row.get(c))) for c in cols))
    header = f"前{len(df)}/{total:,} 行" if total > rows else str(total)
    return header, "\n".join(lines)


def ai_chat(table_key, prompt, history=None):
    """把指定表喂给 AI 一起分析。history 为 [{role,content}] 延续会话。"""
    ac = ai_get_config()
    if not ac.get("api_key"):
        raise ValueError("未配置 AI 的 API Key，请先在「AI 配置」里填写")
    header, text = _frame_to_text(table_key)
    sys = ("你是资深数据分析师。下面是用户选中的一张数据表（{header}，制表符分隔）。"
           "请结合表格内容回答用户问题，需要时引用列名与具体数值，回答用简体中文。").format(header=header)
    sys += "\n\n表格数据：\n" + text
    messages = [{"role": "system", "content": sys}]
    if history:
        for m in history[-12:]:
            messages.append({"role": m.get("role"), "content": m.get("content")})
    messages.append({"role": "user", "content": prompt})
    # IT-365 B6：显式给足输出长度（此前不设 max_tokens，长分析容易被截断）
    payload = {"model": ac["model"], "messages": messages,
               "temperature": float(ac.get("temperature") or 0.3),
               "max_tokens": int(ac.get("max_tokens") or 4000)}
    r = _ai_call("/chat/completions", payload, ac)
    reply = (r.get("choices") or [{}])[0].get("message", {}).get("content", "")
    return {"reply": reply, "model": ac["model"], "prompt_tokens": r.get("usage", {}).get("prompt_tokens"),
            "completion_tokens": r.get("usage", {}).get("completion_tokens")}


# ── IT-365 B7：让 AI 看一眼表结构，给出「针对这张表」的推荐问题 ──
def ai_suggest_questions(table_key, n=6):
    """按当前表的列结构 + 样例行，让 AI 生成 n 个可直接点的问题。失败返回空列表（前端回退静态问题）。"""
    ac = ai_get_config()
    if not ac.get("api_key"):
        raise ValueError("未配置 AI 的 API Key")
    df = _resolve_frame(table_key)
    if df is None:
        raise ValueError(f"找不到表「{tbl_cn(table_key)}」({table_key})")
    cols = list(df.columns)[:60]
    sample = df.head(5)
    lines = ["\t".join(str(c) for c in cols)]
    for _, row in sample.iterrows():
        lines.append("\t".join("" if _native(row.get(c)) is None else str(_native(row.get(c))) for c in cols))
    sys = ("你是资深数据分析师。下面是一张数据表的列名与前 5 行样例（制表符分隔）。"
           "请基于这张表**真实存在的列名**，提出 {n} 个经营分析人员会想问的具体问题："
           "每个问题都要点明用哪些列、按什么维度看；不要问表里没有的东西；"
           "只返回 JSON 数组，格式 [\"问题1\", \"问题2\"]，不要任何解释、不要代码块标记。").format(n=n)
    payload = {"model": ac["model"],
               "messages": [{"role": "system", "content": sys},
                            {"role": "user", "content": "表共 %d 行 %d 列：\n%s" % (
                                int(df.shape[0]), int(df.shape[1]), "\n".join(lines))}],
               "temperature": 0.7, "max_tokens": 800}
    r = _ai_call("/chat/completions", payload, ac)
    txt = (r.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
    return _parse_questions(txt, n)


def _parse_questions(txt, n=6):
    """从模型回复里稳健地抠出问题数组（容忍 ```json 代码块 / 编号列表 / 多余文字）。"""
    import re as _re
    s = txt.strip()
    m = _re.search(r"```(?:json)?\s*(.*?)```", s, _re.S)
    if m:
        s = m.group(1).strip()
    if not s.startswith("["):
        i, j = s.find("["), s.rfind("]")
        if i >= 0 and j > i:
            s = s[i:j + 1]
    if s.startswith("["):
        try:
            arr = json.loads(s)
            out = [str(x).strip() for x in arr if str(x).strip()]
            return out[:n]
        except Exception:
            pass
    # 兜底：按行抠（去掉序号 / 引号 / 破折号）
    out = []
    for ln in s.splitlines():
        ln = _re.sub(r"^\s*(\d+[.、)]|[-•*])\s*", "", ln.strip()).strip().strip('"“”')
        if len(ln) >= 6:
            out.append(ln)
        if len(out) >= n:
            break
    return out[:n]


def _docx_fix_theme_and_lang(fp):
    """IT-372：把 docx 包内「日文来源」的主题字体与语言改掉（治本 D 层）。

    python-docx 的默认模板 default.docx 来自**日文版 Word**，实测 dump 出来的事实：
      · `word/theme/theme1.xml`：`<a:ea typeface=""/>` 是空的，脚本回落表里
        `Jpan = ＭＳ ゴシック`（majorFont）/ `ＭＳ 明朝`（minorFont）；
      · `word/settings.xml`：`<w:themeFontLang w:val="en-US" w:eastAsia="ja-JP"/>`；
      · `word/styles.xml`：50 个内置样式带 `w:eastAsiaTheme="majorEastAsia"`。
    只要样式里还残留主题引用（或渲染器认主题，如 WPS），主题就会被按 ja-JP 解析成 **ＭＳ ゴシック**。
    这里把主题的东亚字体与 CJK 脚本回落全改成中文、拉丁槽改成 Times New Roman，主题语言标成 zh-CN、
    并顺手把两个 styles 部件里残留的 `w:*Theme` 属性删掉 —— 四层一起堵，任何渲染器都只会得到中文字体。

    ⚠ 必须**改完重打包**：python-docx 不暴露 theme 部件，只能存盘后按 zip 重写（同名同压缩方式）。
    """
    import os as _os
    import re as _re2
    import shutil as _shutil
    import zipfile as _zip

    tmp = fp + ".tmp"
    try:
        with _zip.ZipFile(fp, "r") as src, _zip.ZipFile(tmp, "w", _zip.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                try:
                    data = src.read(info.filename)
                except Exception:
                    continue
                n = info.filename
                try:
                    if n == "word/theme/theme1.xml":
                        t = data.decode("utf-8")
                        t = _re2.sub(r'<a:ea typeface="[^"]*"/>', '<a:ea typeface="宋体"/>', t)
                        t = _re2.sub(r'<a:latin typeface="[^"]*"/>', '<a:latin typeface="Times New Roman"/>', t)
                        t = _re2.sub(r'<a:font script="(Jpan|Hang|Kana)" typeface="[^"]*"/>',
                                     lambda m: '<a:font script="%s" typeface="宋体"/>' % m.group(1), t)
                        data = t.encode("utf-8")
                    elif n in ("word/styles.xml", "word/stylesWithEffects.xml"):
                        t = data.decode("utf-8")
                        t = _re2.sub(r'\s+w:(?:asciiTheme|hAnsiTheme|eastAsiaTheme|cstheme)="[^"]*"', "", t)
                        data = t.encode("utf-8")
                    elif n == "word/fontTable.xml":
                        # 字体表里还列着「ＭＳ 明朝 / ＭＳ ゴシック」（模板来自日文版 Word）——
                        # 这是 Word/WPS 认识字体的地方，留着会让日文字体继续出现在字体列表/替换建议里。
                        t = data.decode("utf-8")
                        t = _re2.sub(r'\s*<w:font w:name="[^"]*(?:ゴシック|明朝|メイリオ|Meiryo|Yu Gothic)[^"]*">.*?</w:font>',
                                     "", t, flags=_re2.S)
                        if "</w:fonts>" in t and 'w:name="宋体"' not in t:
                            _add = "".join(
                                '<w:font w:name="%s"><w:charset w:val="86"/><w:family w:val="auto"/>'
                                '<w:pitch w:val="variable"/></w:font>' % _f
                                for _f in ("宋体", "仿宋_GB2312", "黑体", "楷体_GB2312"))
                            t = t.replace("</w:fonts>", _add + "</w:fonts>")
                        data = t.encode("utf-8")
                    elif n == "word/settings.xml":
                        t = data.decode("utf-8")
                        t = _re2.sub(r'(<w:themeFontLang\b[^>]*?w:eastAsia=")[^"]*(")',
                                     lambda m: m.group(1) + "zh-CN" + m.group(2), t)
                        data = t.encode("utf-8")
                except Exception:
                    pass
                dst.writestr(info, data)
        _shutil.move(tmp, fp)
    except Exception:
        try:
            if _os.path.exists(tmp):
                _os.remove(tmp)
        except Exception:
            pass


# ── IT-365 B3/B4：把 AI 回答导出成真正的 Word（.docx）──
#   IT-369（2026-09-26，用户指定）：「导出 word 的字体 表格统一用宋体 5 号，
#   文字统一用国企公文汇报的格式」→ 按 GB/T 9704-2012 正文样式 + 央企汇报材料通行做法导出：
#     · 正文：仿宋_GB2312 三号(16pt)，行距**固定值 28.8pt**，首行缩进 2 字符
#     · 一级标题(##)：黑体 三号 ｜ 二级(###)：楷体_GB2312 三号 ｜ 三级(####)：仿宋_GB2312 三号加粗
#     · 文档大标题：二号(22pt) 居中（版式惯例为方正小标宋，无该字体时宋体加粗最稳）
#     · 表格：宋体 五号(10.5pt)、表头加粗、单元格垂直居中、单倍行距、黑色细框
#     · 页边距：上3.7 / 下3.5 / 左2.8 / 右2.6 cm（公文版式）
#   ⚠ 中文字体必须同时写 `w:eastAsia`：python-docx 的 font.name 只写西文字体位，
#     Word 打开时中文会回落成默认字体（等于白设）。_cnfont() 专门补这一条。
#
#   IT-372（2026-09-26，用户报「还有字体是ＭＳ ゴシック」）——「设置字体」在 python-docx 里是
#   **只加不删**，光写显式字体名挡不住主题字体。完整根因链（实测 dump 包内 XML 得到）：
#     ① 默认模板 `default.docx` 来自**日文版 Word** →
#        theme1.xml 里 `<a:ea typeface=""/>` 是空的、脚本回落表 `Jpan = ＭＳ ゴシック` / `ＭＳ 明朝`，
#        settings.xml 里 `<w:themeFontLang w:eastAsia="ja-JP"/>`；
#     ② 内置样式有 50 个带 `w:eastAsiaTheme="majorEastAsia"`（Heading1~9、TOC、Caption…）；
#     ③ 我们 `font.name = X` + `_cnfont()` 之后，样式里变成
#        `<w:rFonts w:asciiTheme="majorHAnsi" w:eastAsiaTheme="majorEastAsia" … w:eastAsia="楷体_GB2312"/>`
#        —— **主题引用与显式字体并存**；
#     ④ 谁优先各家不一：Word 一般认显式值，**WPS 认主题** → 主题解析按 ja-JP 落到 Jpan = ＭＳ ゴシック。
#   对策（四层一起堵，哪一层都不给日文字体留机会）：
#     A. `_kill_theme_fonts()`：写显式字体前先**删掉 4 个主题属性**；
#     B. docDefaults + 全部内置样式的 rFonts 统一清主题引用、给显式字体；
#     C. docDefaults 的 `<w:lang w:eastAsia>` 由 en-US 改 **zh-CN**（中文别被当西文挑字体）；
#     D. 存盘后重写包内 theme1.xml（东亚字体→宋体、Jpan/Hang/Kana 脚本项→宋体、拉丁→Times New Roman）
#        与 settings.xml（themeFontLang eastAsia → zh-CN）—— 见 `_docx_fix_theme_and_lang()`。
def ai_export_docx(title, blocks, out_dir=None):
    """blocks: [{"q": "提问", "a": "markdown 回答"}]；返回 (文件绝对路径, 文件名)。"""
    import re as _re
    from docx import Document
    from docx.shared import Pt, Cm, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
    from docx.enum.table import WD_ALIGN_VERTICAL
    from docx.oxml.ns import qn

    CN_BODY, CN_H1, CN_H2, CN_TITLE, CN_TABLE, EN_FONT = (
        "仿宋_GB2312", "黑体", "楷体_GB2312", "宋体", "宋体", "Times New Roman")
    BODY_PT, TABLE_PT, LINE_PT = 16.0, 10.5, 28.8        # 三号 / 五号 / 公文固定行距

    # IT-372：rFonts 上这 4 个「主题字体引用」必须删干净 —— 只要留一个，主题就可能被解析成日文字体
    THEME_ATTRS = ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme")

    def _kill_theme_fonts(rfonts):
        """删掉 rFonts 上的主题字体引用（w:*Theme）。见函数头 IT-372 的根因链 ③④。"""
        if rfonts is None:
            return
        for a in THEME_ATTRS:
            try:
                if rfonts.get(qn(a)) is not None:
                    del rfonts.attrib[qn(a)]
            except Exception:
                pass

    def _cnfont(holder, cn_name, en_name=None):
        """给 run / style 写字体：**先清主题引用**，再写中文字体位（必要时连西文字位一起）。

        ⚠ 必须走 get_or_add_rPr() / get_or_add_rFonts()：元素还没有 rPr 时 `el.rPr` 返回 **None**
        （不抛错），`el.rPr.rFonts` 会 AttributeError 然后被外层 except 吞掉 —— 这种「静默失败」
        下文档里根本没有中文字体名，Word 打开回落成默认字体（实测踩过：读回 eastAsia 为 None）。
        """
        el = getattr(holder, "element", None)
        if el is None:
            el = getattr(holder, "_element", None)
        if el is None:
            return
        try:
            rf = el.get_or_add_rPr().get_or_add_rFonts()
            _kill_theme_fonts(rf)
            rf.set(qn("w:eastAsia"), cn_name)
            if en_name:
                rf.set(qn("w:ascii"), en_name)
                rf.set(qn("w:hAnsi"), en_name)
            # hint=eastAsia：中英数混排时，标点/全角这类「两边都能管」的字符优先走东亚字体（中文文档惯例）
            rf.set(qn("w:hint"), "eastAsia")
        except Exception:
            pass

    doc = Document()

    # ⓪ IT-372：先把「主题字体」在文档层清干净（治本，不只治我们碰过的那几个样式）
    #    · docDefaults：主题字体 → 显式公文默认（中文仿宋_GB2312 / 西文 Times New Roman）
    #    · 全部内置样式的 rFonts：删掉 w:*Theme（实测有 50 个带 eastAsiaTheme，Heading1~9 在内）
    #    · docDefaults 语言：w:eastAsia 由 en-US 改 zh-CN（中文才不会被当成西文去挑字体）
    try:
        styles_el = doc.styles.element
        dd = styles_el.find(qn("w:docDefaults"))
        if dd is not None:
            rdef = dd.find(qn("w:rPrDefault"))
            if rdef is not None:
                rpr = rdef.find(qn("w:rPr"))
                if rpr is None:
                    rpr = rdef.makeelement(qn("w:rPr"), {})
                    rdef.append(rpr)
                rf = rpr.find(qn("w:rFonts"))
                if rf is None:
                    rf = rpr.makeelement(qn("w:rFonts"), {})
                    rpr.insert(0, rf)
                _kill_theme_fonts(rf)
                rf.set(qn("w:ascii"), EN_FONT)
                rf.set(qn("w:hAnsi"), EN_FONT)
                rf.set(qn("w:eastAsia"), CN_BODY)
                rf.set(qn("w:hint"), "eastAsia")
                _lang = rpr.find(qn("w:lang"))
                if _lang is not None:
                    _lang.set(qn("w:val"), "en-US")
                    _lang.set(qn("w:eastAsia"), "zh-CN")
        for _st in list(styles_el.findall(qn("w:style"))):
            for _rf in list(_st.iter(qn("w:rFonts"))):
                _kill_theme_fonts(_rf)
    except Exception:
        pass

    # ① 正文：仿宋_GB2312 三号 + 公文行距 + 首行缩进 2 字符
    try:
        st = doc.styles["Normal"]
        st.font.name = EN_FONT
        st.font.size = Pt(BODY_PT)
        st.font.color.rgb = RGBColor(0, 0, 0)
        _cnfont(st, CN_BODY)
        pf = st.paragraph_format
        pf.line_spacing_rule = WD_LINE_SPACING.EXACTLY
        pf.line_spacing = Pt(LINE_PT)
        pf.space_before = Pt(0)
        pf.space_after = Pt(0)
    except Exception:
        pass

    # ② 标题样式：黑体 / 楷体_GB2312 / 仿宋加粗，全部黑色三号（去掉 Word 内置标题的蓝字与西文字体）
    for lvl, cn, bold in ((1, CN_H1, False), (2, CN_H2, False), (3, CN_BODY, True), (4, CN_BODY, True)):
        try:
            hs = doc.styles["Heading %d" % lvl]
            hs.font.name = EN_FONT
            hs.font.size = Pt(BODY_PT)
            hs.font.bold = bold
            hs.font.color.rgb = RGBColor(0, 0, 0)
            _cnfont(hs, cn)
            hpf = hs.paragraph_format
            hpf.line_spacing_rule = WD_LINE_SPACING.EXACTLY
            hpf.line_spacing = Pt(LINE_PT)
            hpf.space_before = Pt(6)
            hpf.space_after = Pt(6)
            hpf.first_line_indent = Pt(0)
        except Exception:
            pass

    # ③ 页面版式：公文页边距
    try:
        for sec in doc.sections:
            sec.top_margin, sec.bottom_margin = Cm(3.7), Cm(3.5)
            sec.left_margin, sec.right_margin = Cm(2.8), Cm(2.6)
    except Exception:
        pass

    # ④ 文档大标题：二号居中（用普通段落而非 Heading，避免它混进文档大纲）
    h = doc.add_paragraph()
    h.alignment = WD_ALIGN_PARAGRAPH.CENTER
    hr = h.add_run(title or "AI 分析报告")
    hr.font.name = EN_FONT
    hr.font.size = Pt(22)
    hr.font.bold = True
    hr.font.color.rgb = RGBColor(0, 0, 0)
    _cnfont(hr, CN_TITLE)
    try:
        h.paragraph_format.line_spacing_rule = WD_LINE_SPACING.EXACTLY
        h.paragraph_format.line_spacing = Pt(33)
        h.paragraph_format.space_after = Pt(12)
    except Exception:
        pass

    def _add_runs(p, text, size_pt=None, cn_name=None, en_name=None):
        """把 **加粗** 片段渲染成真加粗；去反引号。可覆盖字体/字号（表格用）。

        IT-371：表格要「整格宋体」—— 只设 eastAsia 只管中文，**数字/字母走西文字位（ascii）**，
        于是表里的 2,174 / 32.73% 仍按 Times New Roman 显示（用户看到的就是这个）。
        表格额外传 en_name=宋体，把西文字位一起压成宋体。
        """
        text = _re.sub(r"`([^`]+)`", r"", text)
        for seg in _re.split(r"(\*\*.+?\*\*|__.+?__)", text):
            if not seg:
                continue
            b = (seg.startswith("**") and seg.endswith("**")) or (seg.startswith("__") and seg.endswith("__"))
            r = p.add_run(seg[2:-2] if b else seg.replace("**", "").replace("__", ""))
            if b:
                r.bold = True
            r.font.name = en_name or EN_FONT          # 西文字位（表格传宋体 / 正文 Times New Roman）
            if size_pt:
                r.font.size = Pt(size_pt)
            # IT-372：中文字位**一律显式补上**（以前只有表格传 cn_name，正文靠样式继承 ——
            #   继承本身没错，但显式写上后，换渲染器 / 复制到别的文档都不会跑偏）
            _cnfont(r, cn_name or CN_BODY)
        return p

    def _cell_fmt(cell, text, bold=False):
        """表格单元格：宋体五号、垂直居中、单倍行距、无首行缩进。"""
        cell.text = ""
        _p0 = cell.paragraphs[0]
        for _r0 in list(_p0.runs):            # 去掉 cell.text="" 留下的空 run（它没带字体/字号，会干扰呈现与检查）
            _r0._element.getparent().remove(_r0._element)
        try:
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        except Exception:
            pass
        p = cell.paragraphs[0]
        try:
            p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.SINGLE
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.first_line_indent = Pt(0)
        except Exception:
            pass
        # IT-371：西文字位（数字/百分号）也压成宋体 —— 只设 eastAsia 的话表格数字仍是 Times New Roman
        _add_runs(p, text, TABLE_PT, CN_TABLE, CN_TABLE)
        if bold:
            for r in p.runs:
                r.bold = True

    for b in blocks or []:
        q = str((b or {}).get("q") or "").strip()
        a = str((b or {}).get("a") or "").strip()
        if q:
            doc.add_heading("问：" + q, level=2)
        lines = a.split("\n")
        i = 0
        while i < len(lines):
            ln = lines[i].rstrip()
            st = ln.strip()
            # 表格：| a | b | 紧跟分隔行 |---|---|
            if st.startswith("|") and i + 1 < len(lines) and _re.match(r"^\|[\s:\-\|]+\|$", lines[i + 1].strip() or ""):
                rows = []
                while i < len(lines) and lines[i].strip().startswith("|"):
                    rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                    i += 1
                rows = [r for r in rows if not all(_re.fullmatch(r":?-{2,}:?", c or "") for c in r)]
                if rows:
                    ncol = max(len(r) for r in rows)
                    tb = doc.add_table(rows=0, cols=ncol)
                    try:
                        tb.style = "Table Grid"
                    except Exception:
                        pass
                    try:
                        tb.autofit = True
                    except Exception:
                        pass
                    for ri, r in enumerate(rows):
                        cells = tb.add_row().cells
                        for ci in range(ncol):
                            _cell_fmt(cells[ci], (r[ci] if ci < len(r) else ""), bold=(ri == 0))
                    doc.add_paragraph()          # 表格后留一个空段，免得和正文黏住
                continue
            if not st:
                i += 1
                continue
            m = _re.match(r"^(#{1,6})\s+(.*)$", st)
            if m:
                doc.add_heading(_re.sub(r"\*\*(.+?)\*\*", r"\1", m.group(2)).strip(),
                                level=min(len(m.group(1)), 4))
            elif _re.match(r"^[-•*]\s+", st):
                p = doc.add_paragraph()
                p.paragraph_format.first_line_indent = Pt(0)
                p.paragraph_format.left_indent = Pt(32)
                _add_runs(p, "· " + _re.sub(r"^[-•*]\s+", "", st))
            elif _re.match(r"^\d+[.、)]\s+", st):
                p = doc.add_paragraph()
                p.paragraph_format.first_line_indent = Pt(0)
                p.paragraph_format.left_indent = Pt(32)
                _add_runs(p, _re.sub(r"^(\d+)[.、)]\s+", r"\1. ", st))
            else:
                p = doc.add_paragraph()
                _add_runs(p, st.replace("\\", ""))
            i += 1
        doc.add_paragraph()

    outd = out_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "exports")
    os.makedirs(outd, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    _t = str(title or "").strip()
    safe = _re.sub(r"[\\/:*?\"<>|\s·]+", "_", _t)[:40].strip("_")
    if not safe:
        safe = "AI分析"
    fname = "%s_AI分析_%s.docx" % (safe, ts)
    fp = os.path.join(outd, fname)
    doc.save(fp)
    _docx_fix_theme_and_lang(fp)      # IT-372：包内主题仍是「日文来源」，存盘后重写（见该函数说明）
    return fp, fname


# ────────────────────────── 7. 本地表读取（"file:<路径>" 来源 / 宽表拼接共用） ──────────────────────────
def _read_table_file(path):
    """按扩展名读取本地 Excel/CSV 为 DataFrame（自定义文件路径来源）。"""
    p = os.path.abspath(os.path.expanduser(str(path).strip()))
    if not os.path.isfile(p):
        raise ValueError(f"自定义文件不存在：{p}")
    ext = os.path.splitext(p)[1].lower()
    try:
        if ext in (".xlsx", ".xlsm", ".xls"):
            # 统一走 read_excel_smart：装了 calamine 用它（也支持老版 .xls），
            # 没装自动回退 openpyxl——避免原先 .xls 硬依赖 xlrd 而清单里没有它
            df = read_excel_smart(p)
        elif ext == ".csv":
            df = pd.read_csv(p)
        else:
            raise ValueError(f"不支持的文件类型「{ext}」，仅支持 .xlsx / .xls / .csv")
    except Exception as e:
        raise ValueError(f"读取文件失败（{p}）：{e}")
    if df is None or df.empty:
        raise ValueError(f"自定义文件读取结果为空：{p}")
    return df

# ── v757 拆分：94 个方法实现已迁至 methods.py ──
# 模块**内部**的调用点一律走 _apply_methods（惰性包装）——PEP 562 __getattr__ 只对外部
# 「pipeline.xxx」属性访问生效，模块内裸名查不到会直接 NameError（v757 实测 it437 抓到）。
def _apply_methods(*args, **kwargs):
    import methods as _m
    return _m.apply_methods(*args, **kwargs)


# ── 对外惰性转发（保持 pipe.xxx 用法不变）──
# 为什么不用顶部 import：methods.py 顶层 import pipeline——若 pipeline 尾部再 import methods
# 会形成加载环；PEP 562 模块级 __getattr__ 让「第一次访问」时才加载 methods，任何导入顺序都安全。
# 通用兜底：任何 methods.py 里有、本模块没有的名字都转发（_parse_rules_text 等
# 被 app.py 属性访问的辅助也在内）。dunder 交给正常机制，不拦。
def __getattr__(name):
    if name.startswith("__"):
        raise AttributeError(f"module 'pipeline' has no attribute '{name}'")
    import methods as _m
    val = getattr(_m, name, None)
    if val is None:
        raise AttributeError(f"module 'pipeline' has no attribute '{name}'")
    globals()[name] = val              # 缓存：后续访问不再走 __getattr__
    return val
