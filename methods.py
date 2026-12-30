# -*- coding: utf-8 -*-
"""methods.py —— 94 个画布方法的实现（v757 自 pipeline.py 整体迁出，纯移动零逻辑改动）。

职责边界：本文件只管「方法实现」（_do_* / apply_methods 及其私有辅助）；
会话（SESSION）、编排（load_all/derive/join/workbench）、预览（preview/browse）、AI 等仍在 pipeline.py。

与 pipeline 的关系：
  · 本模块顶部 import pipeline as _pipe；被搬函数体内引用的 pipeline 侧名字
    在下方「pipeline 侧名字绑定」区统一绑定——**同一对象引用，不是拷贝**。
  · pipeline 侧经模块级 __getattr__ 惰性转发 apply_methods / loop_progress /
    breakpoints / clear_breakpoints（app.py 的 pipe.xxx 用法不变），无循环导入。
"""
import os
import re
import time
import difflib
import operator
from datetime import datetime

import numpy as np
import pandas as pd

import pipeline as _pipe

# ── pipeline 侧名字绑定（同一对象引用；严禁在此重新赋值）──────────────
ROWID = _pipe.ROWID
SESSION = _pipe.SESSION
ensure_rowid = _pipe.ensure_rowid
drop_rowid = _pipe.drop_rowid
_check_cancel = _pipe._check_cancel
CalculatorCancelled = _pipe.CalculatorCancelled
_safe_eval = _pipe._safe_eval
_apply_edit = _pipe._apply_edit
_apply_filters = _pipe._apply_filters
_resolve_frame = _pipe._resolve_frame
_cal_key = _pipe._cal_key
_cal_fn = _pipe._cal_fn
_load_registry = _pipe._load_registry
_reg_script_ok = _pipe._reg_script_ok
_CAL_SCRIPT = _pipe._CAL_SCRIPT
_DERIVE_PRESET = _pipe._DERIVE_PRESET
tbl_cn = _pipe.tbl_cn

_REGEX_CACHE = {}


def _get_regex(pattern, ignorecase=False):
    key = (pattern, bool(ignorecase))
    pat = _REGEX_CACHE.get(key)
    if pat is None:
        flags = re.IGNORECASE if ignorecase else 0
        pat = re.compile(pattern, flags)
        if len(_REGEX_CACHE) > 200:
            _REGEX_CACHE.clear()
        _REGEX_CACHE[key] = pat
    return pat



_LOOP_PROG = {"active": False}


def loop_progress():
    """返回当前循环进度快照；超时 60s 视为过期（避免读到陈旧值）。"""
    if not _LOOP_PROG.get("active"):
        return {"active": False}
    import time
    if time.time() - _LOOP_PROG.get("ts", 0) > 60:
        return {"active": False}
    return dict(_LOOP_PROG)


# ── IT-155：断点节点（截断观测点）──
# 断点作为方法链/循环体中的透传节点，命中时把该步中间表物化为快照存入 _BREAKPOINTS，
# 供前端 /api/loop/breakpoints 轮询观测。每个断点名最多保留前 _BP_KEEP 个样本，每样本只存前 100 行头部，避免内存失控。
_BREAKPOINTS = {}      # name -> {"name", "hits", "samples":[{iter,text,rows,cols,head}]}
_BP_HEAD = 100
_BP_KEEP = 5
_LOOP_BP_CTX = {}      # 循环执行期间的迭代上下文（_do_loop 每轮写入，断点用它标注样本）


def breakpoints():
    """返回全部断点快照（样本按命中顺序）。"""
    return {k: v for k, v in _BREAKPOINTS.items()}


def clear_breakpoints():
    _BREAKPOINTS.clear(); _LOOP_BP_CTX.clear()
    return len(_BREAKPOINTS)


def _do_breakpoint(df, m):
    """断点 / 截断观测点：物化该步中间表（透传 df，不改变数据）。可放任意方法链 / 循环体任意位置。
    m = { name: 断点名,  notes:站点说明 }。命中后把当前表头部快照登记到 _BREAKPOINTS。"""
    if isinstance(df, dict):   # 非表输入（多表集合）时仅登记命中，不物化
        name = (m or {}).get("name") or "检查点"
        rec = _BREAKPOINTS.setdefault(name, {"name": name, "hits": 0, "samples": []})
        rec["hits"] += 1
        return df
    name = (m or {}).get("name") or "检查点"
    rec = _BREAKPOINTS.setdefault(name, {"name": name, "hits": 0, "samples": []})
    rec["hits"] += 1
    it = _LOOP_BP_CTX.get("iter"); txt = _LOOP_BP_CTX.get("text")
    if len(rec["samples"]) < _BP_KEEP:
        head = df.head(_BP_HEAD)
        rec["samples"].append({
            "iter": it, "text": txt, "rows": int(len(df)), "cols": int(df.shape[1]),
            "head": {
                "columns": [str(c) for c in head.columns],
                "rows": head.astype(object).where(head.notna(), None).values.tolist(),
            },
        })
    return df


# ────────────── IT-345：结果表末尾的「合计」行 ──────────────
#   用户 2026-09-22：「有一些配置方法，就比如像透视啊、聚合呀，我想在下方得到一个总和。
#   比如说我想求和，就得到所有的和；求平均就得到所有的平均，而且这个是否显示求和是我自己可以配的。」
#   · 分组列：第一列写「合计」，其余留空
#   · 数值列：优先**回原始数据**按该列自己的聚合方式算 —— 这样 mean 才是"所有行的平均"
#     （在结果表上再平均会变成"各行的平均再平均"，行数不均时与直觉不符），sum/count/nunique 同理
#   · 透视展开出来的列（如「收入_移动」在原始表里不存在）→ 退化为对**结果列**求和/平均
_TOTAL_AGGS = ("sum", "mean", "count", "min", "max", "median", "nunique")


def _total_cell(df, col, fn):
    """基于**原始 df** 算某列的合计值；算不了返回 None（调用方会退化处理）。"""
    if df is None or col not in list(getattr(df, "columns", [])):
        return None
    s = df[col]
    try:
        if fn in ("sum", "mean", "min", "max", "median", "std", "var"):
            s = pd.to_numeric(s, errors="coerce")
        if fn == "sum":
            return s.sum()
        if fn == "mean":
            return s.mean()
        if fn == "count":
            return s.count()
        if fn == "nunique":
            return s.nunique()
        if fn == "min":
            return s.min()
        if fn == "max":
            return s.max()
        if fn == "median":
            return s.median()
        if fn == "first":
            return (s.iloc[0] if len(s) else None)
        if fn == "last":
            return (s.iloc[-1] if len(s) else None)
    except Exception:
        return None
    return None


def _append_total_row(out, gcols, df, agg_of=None, total_agg="sum", label="合计"):
    """在结果表 out 末尾追加一行「合计」（不原地改，返回新表）。"""
    if out is None or not len(out.columns):
        return out
    gcols = [c for c in (gcols or []) if c in out.columns]
    row = {c: "" for c in out.columns}
    if gcols:
        row[gcols[0]] = label
    for c in out.columns:
        if c in gcols:
            continue
        f = (agg_of(c) if callable(agg_of) else None) or total_agg
        v = _total_cell(df, c, f)
        if v is None:                       # 透视展开列 / 文本拼接列 → 对结果列聚合
            try:
                ser = pd.to_numeric(out[c], errors="coerce")
                if ser.notna().sum() == 0:
                    v = ""                  # 整列都不是数字（如拼接出来的文本）→ 留空，
                    #                          显示 0 会被当成"真的等于 0"，比留空更误导人
                else:
                    v = ser.sum() if f == "sum" else (ser.mean() if f == "mean" else ser.count())
            except Exception:
                v = ""
        row[c] = "" if v is None else v
    return pd.concat([out, pd.DataFrame([row])], ignore_index=True)



def _do_groupby(df, m):
    """分组聚合：by=分组列，agg={源列: 聚合函数}，函数限白名单。

    concat 为文本拼接：把分组内该列的文本值用分隔符拼起来。额外配置在
    m.concat={列: {"sep": 分隔符, "out": "text"|"count"|"both"}}：
      text  只输出拼接文本
      count 只输出参与拼接的条目数量
      both  同时输出拼接文本 + (数量)
    """
    # IT-345：分组也接受 KNIME 的那两个文本聚合（去重拼接 / 去重拼接+次数）——
    #   等价于 concat 的 out=text / out=both，命名与透视对齐，用户不必记两套词。
    av = {"sum", "mean", "count", "min", "max", "nunique", "median", "first", "last", "std", "var", "mode",
          "concat", "unique_concat", "unique_concat_count", "unique_list"}
    by = [c for c in (m.get("by") or []) if c in df.columns]
    if not by:
        chosen = [str(c) for c in (m.get("by") or [])]
        hint = "（所选分组列已被前面的 取列/删列 移除，请保留这些列或调整方法顺序）" if chosen else ""
        raise ValueError("分组方法需至少选择 1 个分组列" + hint)
    agg = {k: v for k, v in (m.get("agg") or {}).items() if k in df.columns}
    # 聚合值列不能与分组列重复（否则 pandas 报 "cannot insert ... already exists"）
    agg = {k: v for k, v in agg.items() if k not in set(by)}
    if not agg:
        if not m.get("agg"):
            # IT-P2：只分组不统计 → 退化为「按分组计数」（想数行数直接跑通，输出 分组列 + 计数列）
            cnt_name = "计数" if "计数" not in set(by) else "计数_" + str(len(by))
            g = df.groupby(by, dropna=False).size().reset_index(name=cnt_name)
            return g
        chosen = [str(k) for k in (m.get("agg") or {}) if k in df.columns]
        if chosen:
            hint = "（值列不能同时作为分组列，请选择其它数值列）"
        elif m.get("agg"):
            hint = "（所选值列已被前面的 取列/删列 移除，请保留这些列或调整方法顺序）"
        else:
            hint = ""
        raise ValueError("分组方法需至少配置一个「值列 → 聚合函数」" + hint)
    bad = [v for v in agg.values() if v not in av and not re.fullmatch(r"p\d{1,3}", str(v))]
    if bad:
        raise ValueError(f"不支持的聚合函数: {bad}，可选 {sorted(av)}")

    concat_cfg = m.get("concat") or {}
    _apply = {
        "sum": lambda s: s.sum(), "mean": lambda s: s.mean(), "count": lambda s: s.count(),
        "min": lambda s: s.min(), "max": lambda s: s.max(), "nunique": lambda s: s.nunique(),
        "median": lambda s: s.median(), "first": lambda s: s.iloc[0],
        # IT-196：KNIME GroupBy 补齐——标准差/方差/末值/众数/百分位（pNN，如 p90 = 90 分位）
        "std": lambda s: s.std(), "var": lambda s: s.var(), "last": lambda s: s.iloc[-1],
        "mode": lambda s: (s.mode().iloc[0] if len(s.mode()) else None),
    }

    def _rows(d):
        out = {}
        for k, fn in agg.items():
            s = d[k] if k in d else pd.Series(dtype=object)
            if fn in ("concat", "unique_concat", "unique_concat_count", "unique_list"):
                cfg = concat_cfg.get(k) or {}
                sep = str(cfg.get("sep") or "、")
                # IT-345：unique_concat → 只要去重文本；unique_concat_count → 去重文本＋各值次数
                # IT-351：unique_list → 输出**真正的列表**（object 列里存 list），
                #   供「展开列表 / 列表整理 / 列表查找」继续算 —— 这是"能接着往下算"的关键一步
                mode = "list" if fn == "unique_list" else \
                    (cfg.get("out") or ("both" if fn == "unique_concat_count" else "text"))
                items = [str(x) for x in s.dropna() if str(x).strip() and str(x).lower() != "nan"]
                n = len(items)                     # 数量 = 记录条数（不去重，含重复）
                uniq = list(dict.fromkeys(items))  # 文本去重（保留首次出现顺序）
                text = sep.join(uniq)
                if mode == "list":
                    out[k] = uniq                      # 真列表（不是拼好的字符串）
                elif mode == "count":
                    out[k] = n
                elif mode == "both":
                    counts = {v: 0 for v in uniq}
                    for it in items:
                        counts[it] += 1
                    out[k] = sep.join(f"{v}（{counts[v]}）" for v in uniq)
                else:
                    out[k] = text
            else:
                if fn in ("sum", "mean", "min", "max", "median", "std", "var") or re.fullmatch(r"p\d{1,3}", str(fn)):
                    s = pd.to_numeric(s, errors="coerce")
                if re.fullmatch(r"p\d{1,3}", str(fn)):
                    out[k] = s.quantile(int(str(fn)[1:]) / 100)
                else:
                    out[k] = _apply[fn](s)
        return pd.Series(out, dtype=object)

    g = df.groupby(by, dropna=False).apply(_rows, include_groups=False).reset_index()
    prefix = str(m.get("prefix") or "").strip()
    if prefix:
        g = g.rename(columns={k: prefix + str(k) for k in agg if k in g.columns})
    # IT-098：KNIME 式聚合输出列命名 keep / agg_first / col_first
    naming = str(m.get("naming") or "keep").lower()
    if naming in ("agg_first", "col_first"):
        rn = {}
        for k in agg:
            cur = (prefix + k) if (prefix and (prefix + k) in g.columns) else k
            if cur not in g.columns:
                continue
            fnl = "concat" if agg[k] == "concat" else agg[k]
            rn[cur] = f"{fnl}({cur})" if naming == "agg_first" else f"{cur}({fnl})"
        g = g.rename(columns=rn)
    # IT-345：可选的「合计」行（面板上「合计行」开关 → m.total；方式 → m.total_agg）
    if m.get("total"):
        _ta = str(m.get("total_agg") or "").lower()
        if _ta not in _TOTAL_AGGS:
            _ta = "sum"
        g = _append_total_row(g, by, df, agg_of=lambda c: (agg.get(c) or ""), total_agg=_ta)
    return g


def _do_pivot(df, m):
    """透视：index=索引列；values=数值列；columns=可选透视列；agg=聚合方式；filters=筛选器（先筛行）。"""
    # IT-233：筛选器（Excel 透视「筛选器」区域）——先按条件筛行，再透视
    filters = m.get("filters") or []
    if filters:
        df, _miss = _apply_filters(df, filters)
    index = [c for c in (m.get("index") or []) if c in df.columns]
    values = [c for c in (m.get("values") or []) if c in df.columns]
    if not index or not values:
        raise ValueError("透视方法需选择 ≥1 个索引列和 ≥1 个值列")
    columns = [c for c in (m.get("columns") or []) if c in df.columns]
    agg = str(m.get("agg") or "sum").lower()
    if agg not in {"sum", "mean", "count", "min", "max", "first", "median", "nunique",
                   "unique_concat", "unique_concat_count", "unique_list"}:      # IT-345：去重拼接 / 带个数；IT-351：去重列表
        raise ValueError(f"不支持的透视聚合: {agg}")
    # IT-274：对齐 Excel「值字段设置」——每个值列可以有自己的聚合方式（求和/计数/平均…），
    #   未指定的列沿用全局 agg。前端 values_agg = {列名: 聚合}；没有该字段时行为与旧版完全一致。
    _va = m.get("values_agg") or {}
    if not isinstance(_va, dict):
        _va = {}
    # IT-345：补两个 KNIME 常用的文本聚合（用户：「在透视的方法里，我想加一个对某一列的数据去重后的值，
    #   还有加一个去重后的值加上它的个数，在 knime 里边…好像是 unique concatenate with count 和 unique concatenate」）
    _ALLOW = {"sum", "mean", "count", "min", "max", "first", "median", "nunique",
              "unique_concat", "unique_concat_count", "unique_list"}
    def _agg_of(col):
        a = str(_va.get(col) or agg).lower()
        return a if a in _ALLOW else agg
    _per = {c: _agg_of(c) for c in values}
    _mixed = any(v != agg for v in _per.values())
    # IT-153：值列可能是剪贴板/文本导入的字符串数字（object dtype），
    # 聚合前先转数值，避免 sum 变成字符串拼接 / mean 报「Could not convert string to float」
    # IT-241：整列转不动（纯文本如 客户名称）不再静默吐出 1 行空表——明示"文本列不能求和/均值"
    _AGG_LBL = {"sum": "求和", "mean": "均值", "min": "最小", "max": "最大", "median": "中位数"}
    if any(a in {"sum", "mean", "min", "max", "median"} for a in _per.values()):
        df = df.copy()
        for col in values:
            _a = _per[col]
            if _a in {"sum", "mean", "min", "max", "median"} and not pd.api.types.is_numeric_dtype(df[col]):
                conv = pd.to_numeric(df[col], errors="coerce")
                if conv.notna().sum() == 0 and df[col].notna().sum() > 0:
                    raise ValueError(
                        f"值列「{col}」是文本列，无法做「{_AGG_LBL.get(_a, _a)}」聚合——"
                        f"请把该列的聚合方式改成 计数/去重计数，或换数值列（如 收入/金额）")
                df[col] = conv
    # IT-345：**去重拼接** 这两个聚合 pandas 的 pivot_table 做不了（它只认数值聚合）
    #   → 走 groupby 手工透视：index（+ columns 若选了）当分组键，值列各自去重拼接。
    #   unique_concat        → "A、B、C"（去重、保留首次出现顺序）
    #   unique_concat_count  → "A（3）、B（1）"（去重 + 各自出现次数）
    if agg in ("unique_concat", "unique_concat_count", "unique_list") or \
            any(str(v).lower() in ("unique_concat", "unique_concat_count", "unique_list") for v in _per.values()):
        def _mk(mode):
            def _f(s):
                items = [str(x) for x in s.dropna() if str(x).strip()]
                uniq = list(dict.fromkeys(items))
                # ── 文本类聚合（这三条之外都必须走真正的聚合，否则会被拼成 "10、20、30"）──
                if mode == "unique_list":
                    return uniq                        # IT-351：真列表
                if mode == "unique_concat_count":
                    cnt = {}
                    for it in items:
                        cnt[it] = cnt.get(it, 0) + 1
                    return "、".join(f"{v}（{cnt[v]}）" for v in uniq)
                if mode in ("concat", "unique_concat"):
                    return "、".join(uniq)
                # ⚠ IT-351 修：一列是「去重列表」时整批会走本分支（因为 _per 里有文本聚合），
                #   同批的**数值列**必须按自己的聚合算 —— 原来是落进"、".join() 里，
                #   求和列会变成 "10、20、30"（实测踩到）。这里补全常规聚合。
                if mode == "count":
                    return int(s.notna().sum())
                if mode == "nunique":
                    return int(len(uniq))
                if mode == "first":
                    _v = s.dropna()
                    return (_v.iloc[0] if len(_v) else None)
                num = pd.to_numeric(s, errors="coerce")
                if mode == "sum":
                    return num.sum()
                if mode == "mean":
                    return num.mean()
                if mode == "min":
                    return num.min()
                if mode == "max":
                    return num.max()
                if mode == "median":
                    return num.median()
                return "、".join(uniq)                 # 兜底（未知聚合按文本）
            return _f
        _keys = [c for c in (list(columns or []) + index) if c in df.columns]
        _fns = {}
        for col in values:
            _a = str(_per.get(col) or agg).lower()
            _fns[col] = _mk(_a)
        pf = df.groupby(_keys, dropna=False, as_index=False)[values].agg(_fns)
        for c in pf.columns:
            if c not in _keys:
                # ⚠ IT-351：列表列**不能** fillna("") —— 会把 list 和空字符串混进同一列
                if str(_per.get(c) or agg).lower() != "unique_list":
                    pf[c] = pf[c].fillna("")
        naming2 = str(m.get("naming") or "keep").lower()
        if naming2 in ("agg_first", "col_first"):
            pf = pf.rename(columns={c: (f"{agg}({c})" if naming2 == "agg_first" else f"{c}({agg})")
                                    for c in pf.columns if c not in _keys})
        prefix2 = str(m.get("prefix") or "").strip()
        if prefix2:
            pf = pf.rename(columns={c: prefix2 + str(c) for c in pf.columns if c not in _keys})
        if m.get("total"):
            pf = _append_total_row(pf, _keys, df, total_agg="count")
        return pf
    # IT-274：按列聚合 → aggfunc 传 dict（pandas 原生支持「每个值列不同聚合」）
    _af = _per if _mixed else agg
    pt = pd.pivot_table(df, index=index, values=values, columns=columns or None,
                        aggfunc=_af, fill_value=0).reset_index()
    # 扁平化可能出现的一级/多级列名（透视列 → "值列_透视值"）；丢弃空层级避免尾随下划线
    flat = []
    for c in pt.columns:
        if isinstance(c, tuple):
            parts = [str(x) for x in c if str(x) != ""]
            flat.append("_".join(parts))
        else:
            flat.append(str(c))
    pt.columns = flat
    # IT-098：KNIME 式透视输出列命名（对「值_透视值」重排；单值列时生效）
    naming = str(m.get("naming") or "keep").lower()
    if naming in ("agg_first", "col_first") and len(values) == 1:
        rn = {}
        for c in list(pt.columns):
            if c in index:
                continue
            sc = str(c)
            if "_" in sc:
                v, pv = sc.rsplit("_", 1)
                rn[c] = f"{pv}_{v}" if naming == "col_first" else f"{agg}({v})_{pv}"
            elif naming == "agg_first":
                rn[c] = f"{agg}({sc})"
        pt = pt.rename(columns=rn)
    prefix = str(m.get("prefix") or "").strip()
    if prefix:
        pt = pt.rename(columns={c: prefix + str(c) for c in pt.columns if c not in index})
    # IT-345：可选的「合计」行（面板「合计行」开关 → m.total；方式 → m.total_agg，默认跟主聚合一致）
    if m.get("total"):
        _ta = str(m.get("total_agg") or "").lower()
        if _ta not in _TOTAL_AGGS:
            _ta = agg if agg in _TOTAL_AGGS else "sum"
        pt = _append_total_row(pt, index, df, agg_of=lambda c: _per.get(c), total_agg=_ta)
    return pt


# ══════════════════════════ KNIME 四节点（IT-276） ══════════════════════════
# Rule Engine / String Manipulation / String Manipulation (Multi Column) / Column Expressions
# 共用 exprlib 引擎；语义对齐见《docs/KNIME四节点复刻清单.md》，官方示例对照用例见 _debug/exprlib_test.py

import exprlib as _EL          # noqa: E402  （放在这里避免顶部 import 顺序影响其他模块）


def _rules_split(line):
    """找出「引号外」的 => 位置（结果里可能含 => 字样）。"""
    i, n = 0, len(line)
    q = None
    while i < n - 1:
        c = line[i]
        if q:
            if c == "\\":
                i += 2
                continue
            if c == q:
                q = None
            i += 1
            continue
        if c in "\"'":
            q = c
            i += 1
            continue
        if c == "=" and line[i + 1] == ">":
            return i
        i += 1
    return -1


def _parse_rules_text(text):
    """规则文本 → [(条件, 结果, 行号)]。跳过空行与 // 注释（对齐 KNIME）。"""
    rules = []
    for ln, raw in enumerate(str(text or "").split("\n"), 1):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        k = _rules_split(line)
        if k < 0:
            raise ValueError(f'规则第 {ln} 行缺少 “=>”：{line[:50]}　（写法：条件 => 结果）')
        cond, out = line[:k].strip(), line[k + 2:].strip()
        if not cond:
            raise ValueError(f"规则第 {ln} 行的条件为空：{line[:50]}")
        if not out:
            raise ValueError(f"规则第 {ln} 行的结果为空：{line[:50]}")
        rules.append((cond, out, ln))
    return rules


def _legacy_conditions_to_rules(conds):
    """把旧版「列/运算符/值/结果」四件套迁成规则文本（老工作流不废）。"""
    out = []
    for c in conds or []:
        if isinstance(c, dict):
            col, exp, res = c.get("col"), c.get("value"), c.get("result")
        elif isinstance(c, (list, tuple)) and len(c) >= 3:
            col, exp, res = c[0], c[1], c[2]
        else:
            continue
        if isinstance(exp, str) and ("$" in exp or " " in exp):
            cond = exp                                   # 已经是表达式
        else:
            cond = f'${col}$ = "{exp}"' if not isinstance(exp, (int, float)) else f"${col}$ = {exp}"
        out.append(f'{cond} => "{res}"')
    return "\n".join(out)


def _outcome_value(txt, df, ln):
    """规则结果：字符串 / 数字 / 布尔 / 另一列引用（$列$）。"""
    t = txt.strip()
    if t.startswith("$") and t.endswith("$") and len(t) > 2:
        col = t[1:-1]
        if col not in df.columns:
            raise ValueError(f"规则第 {ln} 行的结果引用了不存在的列：${col}$")
        return df[col]
    node = _EL.parse_expr(t, f"第 {ln} 行结果")
    if isinstance(node, _EL.Lit):
        return node.v
    if isinstance(node, _EL.Call) and str(node.fn).lower() == "column" and node.args:
        return df[str(node.args[0].v)]
    raise ValueError(f'规则第 {ln} 行的结果要写常量（"文本"/数字/TRUE）或另一列（$列名$）：{t[:40]}')


def _do_rule_engine(df, m):
    """Rule Engine：有序规则，第一条命中决定结果；无命中 → 缺失值（不是空串）。"""
    text = m.get("rules")
    if not text:
        text = _legacy_conditions_to_rules(m.get("conditions"))
    rules = _parse_rules_text(text)
    if not rules:
        raise ValueError('规则为空：请至少写一条，例如  $收入$ > 5000 => "高价值"  或兜底写  TRUE => "其它"')
    n = len(df)
    res = pd.Series([pd.NA] * n, index=df.index, dtype=object)
    done = pd.Series(False, index=df.index)
    ctx = _EL.Ctx(df)
    for cond, out_txt, ln in rules:
        if done.all():
            break
        try:
            mask = _EL.eval_text(cond, ctx)
        except _EL.ExprError as e:
            raise ValueError(f"规则第 {ln} 行条件有问题：{e}")
        if not isinstance(mask, pd.Series):
            mask = pd.Series([bool(mask)] * n, index=df.index)
        mask = mask.fillna(False).astype(bool) & ~done       # 先命中者优先
        if not mask.any():
            continue
        val = _outcome_value(out_txt, df, ln)
        if isinstance(val, pd.Series):
            res[mask] = val[mask]
        else:
            res[mask] = val
        done = done | mask
    # 结果列类型：全数值 → 数值，否则按文本（对齐 KNIME「结果列类型=所有结果的公共父类型」）
    nn = res.dropna()
    if len(nn) and all(isinstance(v, (int, float, bool, np.integer, np.floating, np.bool_)) for v in nn):
        res = pd.to_numeric(res, errors="coerce")
    return _put_column(df, res, m.get("name"), m.get("replace_col"))


def _put_column(df, series, append_name, replace_col):
    """统一「追加新列 / 替换已有列」：替换保持原列位置（对齐 KNIME）。"""
    if replace_col and replace_col in df.columns:
        df = df.copy()
        df[replace_col] = series
        return df
    if replace_col:
        raise ValueError(f"要替换的列不存在：{replace_col}")
    name = (append_name or "").strip() or "new column"
    if name in df.columns:
        name = name + "_1"
    df = df.copy()
    df[name] = series
    return df


def _do_string_manipulation(df, m):
    """String Manipulation：一行求一个字符串表达式 → 1 列。"""
    expr = str(m.get("expr") or "").strip()
    col = m.get("col")
    if not expr:
        raise ValueError("表达式为空")
    if m.get("replace_col") and str(m.get("replace_col")).strip():
        src = col or m.get("replace_col")
    else:
        src = col
    ctx = _EL.Ctx(df)
    try:
        if not m.get("missing_as_null", False):
            # 未勾选：引用的列有缺失 → 该行直接输出缺失，不参与求值
            miss = _EL.missing_mask(expr, ctx)
        else:
            miss = pd.Series(False, index=df.index)
        val = _EL.as_column(_EL.eval_text(expr, ctx), ctx)
    except _EL.ExprError as e:
        raise ValueError(f"表达式有问题：{e}")
    val = val.astype(object)
    val[miss] = pd.NA
    return _put_column(df, val, m.get("name"), m.get("replace_col"))


def _pick_columns(df, m):
    """选列：manual（包含/排除）或 wildcard（通配/正则，`*`=任意）。"""
    mode = m.get("select_mode") or "manual"
    cols = list(df.columns)
    if mode == "wildcard":
        import fnmatch
        inc = [p for p in (m.get("include") or []) if str(p).strip()]
        exc = [p for p in (m.get("exclude") or []) if str(p).strip()]
        sel = []
        for c in cols:
            hit = any(fnmatch.fnmatch(c, str(p)) or _EL.re.search(str(p), c) for p in inc) if inc else True
            if exc and any(fnmatch.fnmatch(c, str(p)) or _EL.re.search(str(p), c) for p in exc):
                hit = False
            if hit:
                sel.append(c)
        return sel
    inc = [c for c in (m.get("include") or m.get("cols") or []) if c in df.columns]
    exc = [c for c in (m.get("exclude") or []) if c in df.columns]
    return [c for c in inc if c not in exc]


def _do_string_multi(df, m):
    """String Manipulation (Multi Column)：同一表达式套到多列，$$CURRENTCOLUMN$$ 逐列替换。"""
    expr = str(m.get("expr") or "").strip()
    if not expr:
        raise ValueError("表达式为空（默认应写 $$CURRENTCOLUMN$$）")
    cols = _pick_columns(df, m)
    if not cols:
        raise ValueError("没有选中任何列：请在「包含」清单里选列，或改用例外配/正则选列")
    suffix = m.get("suffix")
    suffix = "_transformed" if suffix is None else str(suffix)
    replace_mode = bool(m.get("replace_in_place", False))
    as_null = bool(m.get("missing_as_null", False))
    fail_fast = bool(m.get("fail_if_error", True))
    out = df.copy()
    for c in cols:
        ctx = _EL.Ctx(df, current_col=c)
        try:
            if not as_null:
                miss = _EL.missing_mask(expr, ctx)
            else:
                miss = pd.Series(False, index=df.index)
            val = _EL.as_column(_EL.eval_text(expr, ctx), ctx).astype(object)
            val[miss] = pd.NA
        except Exception as e:                                    # noqa: BLE001
            if fail_fast:
                msg = str(e) if isinstance(e, _EL.ExprError) else f"{type(e).__name__}: {e}"
                raise ValueError(f"表达式在列「{c}」上求值失败：{msg}")
            val = pd.Series([pd.NA] * len(df), index=df.index)
        if replace_mode:
            out[c] = val
        else:
            nm = c + suffix
            if nm in out.columns:
                nm = nm + "_1"
            out[nm] = val
    return out


def _do_column_expressions(df, m):
    """Column Expressions：多条表达式，每条一个输出列；支持中间变量、可用前面新建的列。"""
    exprs = m.get("exprs") or []
    items = []
    for e in exprs:
        if isinstance(e, dict):
            ex = str(e.get("expr") or "").strip()
            if not ex:
                continue
            items.append((ex, e.get("out") or "new column", e.get("replace") or ""))
        elif isinstance(e, (list, tuple)) and e:
            ex = str(e[0] or "").strip()
            if ex:
                items.append((ex, (e[1] if len(e) > 1 else None) or "new column", (e[2] if len(e) > 2 else "") or ""))
    if not items:
        raise ValueError("没有可执行的表达式：请至少加一条并在「输出列」里给列名")
    out = df.copy()
    for ex, out_name, repl in items:
        ctx = _EL.Ctx(out)
        try:
            val = _EL.as_column(_EL.run_script(ex, ctx), ctx)
        except _EL.ExprError as e:
            raise ValueError(f"表达式「{(out_name or '').strip() or '未命名'}」有问题：{e}")
        out = _put_column(out, val.astype(object), out_name, repl)
    return out


def _do_row_to_columns(df, m):
    """行转列名（Row to Column Names）：选表里第 N 行，把它各单元格的值变成新的表头列名，
    该行从数据中移除，RowID 列不参与取值（系统列），结果重新注入 RowID。"""
    row = int(m.get("row") or 2) - 1   # 前端第 N 行（1 开始）；默认第 2 行（常见表格：第 1 行标题、第 2 行表头）
    if row < 0:
        row = 0
    if row >= len(df):
        raise ValueError(f"行转列名：行号超出范围（表共 {len(df)} 行，取不到第 {int(row) + 1} 行）")
    df = df.copy()
    data_cols = [c for c in df.columns if c != ROWID]
    if not data_cols:
        return ensure_rowid(df)
    src = df.iloc[row][data_cols]
    used, new_cols = set(), []
    for c in data_cols:
        v = src[c]
        if v is None or (isinstance(v, float) and pd.isna(v)):
            name = "空值"
        else:
            name = str(v).strip() or "空值"
        base, i = name, 1
        while name in used:
            i += 1
            name = f"{base}_{i}"
        used.add(name)
        new_cols.append(name)
    df = df.drop(index=df.index[row])
    df = df[data_cols].reset_index(drop=True)
    df.columns = new_cols
    return ensure_rowid(df)


def _do_sumifs(df, m, ref_frames=None):
    """条件汇总（IT-094）：满足全部条件（filters）的行，对统计列做聚合。
    等价 SQL 的 SUMIFS / COUNTIFS；可按 by 分组（IT-110），无分组则整表满足条件即一组。"""
    val = m.get("val") or ""
    func = m.get("agg") or "sum"
    by = [c for c in (m.get("by") or []) if c in df.columns]
    if not by and func not in ("count", "nunique") and val not in df.columns:
        raise ValueError("条件汇总需选择统计列")
    if by and func not in ("count", "nunique") and val not in df.columns:
        raise ValueError("条件汇总需选择统计列")
    av = {"sum", "count", "mean", "min", "max", "nunique", "median", "first"}
    if func not in av:
        raise ValueError(f"不支持的聚合方式：{func}，可选 {sorted(av)}")
    sub = df
    filters = m.get("filters") or []
    valid = [f for f in filters if f.get("col") and f.get("op")]
    if valid:
        keep = None
        for f in valid:
            col = str(f["col"])
            if col not in df.columns:
                raise ValueError(f"条件列「{col}」在该步骤不存在")
            mask = _cond_mask(df[col], f.get("op"), f.get("value"))
            keep = mask if keep is None else (keep & mask)
        sub = df[keep.fillna(False).astype(bool)]
    cname = (m.get("name") or "").strip() or val or "满足条件的统计"
    if by:
        # 按分组统计（IT-110）：每组一条结果
        if func == "count":
            out = sub.groupby(by, as_index=False).size().rename(columns={0: cname})
            return out
        if func == "nunique":
            src = val or by[0]
            if src not in sub.columns:
                raise ValueError("不重复计数需选择去重列")
            return sub.groupby(by)[src].nunique().reset_index(name=cname)
        # IT-153：分组统计前先把字符串数字列转数值
        if func in {"sum", "mean", "min", "max", "median"} and val in sub.columns \
                and not pd.api.types.is_numeric_dtype(sub[val]):
            sub[val] = pd.to_numeric(sub[val], errors="coerce")
        return sub.groupby(by)[val].agg(func).reset_index(name=cname)
    col = sub[val]
    # IT-153：统计列可能是字符串数字（object dtype），对数值型聚合先转数值
    if func in {"sum", "mean", "min", "max", "median"} and not pd.api.types.is_numeric_dtype(col):
        col = pd.to_numeric(col, errors="coerce")
    if func == "count":
        value = int(col.count())
    elif func == "nunique":
        value = int(col.nunique())
    elif func == "first":
        value = col.iloc[0] if len(col) else None
    else:
        value = getattr(col, func)() if len(col) else 0
    return pd.DataFrame({cname: [value]})


def _do_concat_tables(df, m, ref_frames=None):
    """纵向拼接（IT-094）：把 sources 中的表按列名对齐（cols）或按顺序（pos）追加到输入表下方。"""
    sources = m.get("sources") or []
    mode = m.get("mode") or "cols"
    frames = []
    for k in sources:
        rdf = (ref_frames or {}).get(k)
        if rdf is None:
            raise ValueError(f"拼接表「{k}」不可用（可能已被释放），请重新选择")
        frames.append(rdf)
    if not frames:
        raise ValueError("纵向拼接需至少选择一张拼接表")
    parts = [df] + frames
    if mode == "pos":
        return pd.concat(parts, axis=0, ignore_index=True)
    return pd.concat(parts, axis=0, join="outer", ignore_index=True)


def _do_diff_tables(df, m, ref_frames=None):
    """表 diff 对比：ref=参考表，keys=身份列。本表为「新版本」、参考表为「旧版本」，
    输出对比报告表：身份列 + _差异（新增/删除/修改/未变）+ _变更明细（仅修改，列名:旧值→新值）+ 本表各列值。
    keys 缺省用两表共有列。"""
    ref_key = m.get("ref") or m.get("ref_table") or ""
    keys = [c for c in (m.get("keys") or []) if c in df.columns]
    if not ref_key or not ref_frames or ref_key not in ref_frames:
        raise ValueError("表对比需先选择一张参考表（另一张已加载的表）")
    ref = ref_frames[ref_key]
    if not keys:
        keys = [c for c in ref.columns if c in df.columns]
    if not keys:
        keys = [df.columns[0]]
    merged = df.merge(ref, on=keys, how="outer", indicator=True, suffixes=("", "_旧"))
    cmn = [c for c in df.columns if c not in keys and (c + "_旧") in merged.columns]
    status = np.select(
        [merged["_merge"] == "left_only", merged["_merge"] == "right_only"],
        ["新增", "删除"], default="未变")
    # 仅 both 行按共有列比对判断修改
    bothm = merged["_merge"] == "both"
    for c in cmn:
        old = merged[c + "_旧"]
        new = merged[c]
        eq = (new == old) | (new.isna() & old.isna())
        bothm &= eq
    nchange = (merged["_merge"] == "both") & (~bothm)
    status[nchange.values] = "修改"
    detail = np.full(len(merged), "", dtype=object)
    if nchange.any():
        for c in cmn:
            old = merged[c + "_旧"]; new = merged[c]
            ch = nchange & ~((new == old) | (new.isna() & old.isna()))
            for i in merged.index[ch]:
                part = f"{c}:{old[i]}→{new[i]}"
                detail[i] = (detail[i] + "; " + part) if detail[i] else part
    out = merged.drop(columns=["_merge"] + [c + "_旧" for c in cmn if (c + "_旧") in merged.columns])
    out.insert(len(keys), "_差异", status)
    out.insert(len(keys) + 1, "_变更明细", detail)
    return out


def _subst_vars(obj, var, val):
    """流变量替换（IT-022）：把结构里的字符串 @var 替换为当前迭代值（计数=轮次，组=组值）。"""
    if isinstance(obj, str):
        return obj.replace("@" + var, str(val))
    if isinstance(obj, list):
        return [_subst_vars(x, var, val) for x in obj]
    if isinstance(obj, dict):
        return {k: _subst_vars(v, var, val) for k, v in obj.items()}
    return obj


def _do_loop(df, m, ref_frames=None, cancel=None):
    """KNIME 式循环（IT-022/IT-154）：计数 / 组 / 块 / 通用 + 合并（行堆叠/列追加）。
    m = { loop_type: count|group|chunk|generic,
          count: N, group_col: 列, chunk_size: 块行数, max_iter: 最大轮次, cond: 提前终止表达式,
          var: 流变量名（循环体内 @var 引用当前值）, body: [方法链], merge: concat|cols,
          collect: [{col, agg, as}] —— 循环体算出的标量收集成列并广播到该轮所有行（流变量回传） }"""
    loop_type = (m or {}).get("loop_type") or "count"
    body = (m or {}).get("body") or []
    merge = (m or {}).get("merge") or "concat"
    var = (m or {}).get("var") or "i"
    collect = (m or {}).get("collect") or []
    iters = None
    total = 0
    at = df
    if loop_type == "count":
        try:
            n_iter = int((m or {}).get("count") or 0)
        except (TypeError, ValueError):
            n_iter = 0
        if n_iter <= 0:
            raise ValueError("计数循环的次数需为 ≥1 的整数")
        iters = range(1, n_iter + 1); total = n_iter
    elif loop_type == "group":
        gcol = (m or {}).get("group_col")
        if not gcol or gcol not in df.columns:
            raise ValueError(f"组循环的分组列「{gcol}」不存在")
        vals = list(dict.fromkeys(df[gcol].dropna().tolist()))
        if not vals:
            raise ValueError("组循环的分组列没有可用值（全部为空）")
        iters = vals; total = len(vals)
    elif loop_type == "chunk":
        try:
            cs = int((m or {}).get("chunk_size") or 0)
        except (TypeError, ValueError):
            cs = 0
        if cs <= 0:
            raise ValueError("块循环的每块行数需为 ≥1 的整数")
        n_chunks = max(1, math.ceil(len(df) / cs))
        iters = range(1, n_chunks + 1); total = n_chunks
    elif loop_type == "generic":
        try:
            mx = int((m or {}).get("max_iter") or 0)
        except (TypeError, ValueError):
            mx = 0
        if mx <= 0:
            raise ValueError("通用循环的最大迭代次数需为 ≥1 的整数")
        iters = range(1, mx + 1); total = mx
    else:
        raise ValueError(f"不支持的循环类型「{loop_type}」")
    cond = (m or {}).get("cond") or ""
    # IT-154：逐轮进度登记（前端轮询）
    for na, nv in (("iter", 0), ("total", total), ("text", "准备开始"), ("ts", 0)):
        _LOOP_PROG[na] = nv
    _LOOP_PROG["active"] = True
    out = None
    base_rows = None
    _LOOP_BP_CTX.clear()   # IT-155：断点样本标注本轮迭代
    try:
        for it in iters:
            _check_cancel(cancel)
            if loop_type == "group":
                at = df[df[gcol] == it].copy()
                _text = f"组「{it}」"
            elif loop_type == "chunk":
                start = (it - 1) * cs
                at = df.iloc[start:start + cs].copy()
                _text = f"块 {it}/{total}"
            else:
                at = df.copy()
                _text = f"第 {it}/{total} 轮"
            _LOOP_BP_CTX.update({"iter": it, "text": _text})
            import time as _t
            _LOOP_PROG.update({"iter": it if not isinstance(it, (list, tuple, set)) else str(it), "text": _text, "ts": _t.time()})
            bbody = _subst_vars(body, var, it)
            res = apply_methods(at, bbody, ref_frames=ref_frames, cancel=cancel)
            # IT-154：流变量回传 —— 收集循环体算出的标量（列+聚合）广播到该轮所有行
            for c_ in collect:
                ccol = (c_ or {}).get("col");
                agg = (c_ or {}).get("agg") or "mean"
                asname = (c_ or {}).get("as") or f"{ccol}_loop{agg}"
                if not ccol or ccol not in res.columns:
                    raise ValueError(f"收集列「{ccol}」在循环体结果中不存在（收集的是循环体输出列）")
                num = pd.to_numeric(res[ccol], errors="coerce")
                cnt = num.count()
                if agg == "sum": v = num.sum()
                elif agg in ("mean", "avg"): v = num.mean()
                elif agg == "count": v = cnt
                elif agg == "min": v = num.min()
                elif agg == "max": v = num.max()
                elif agg == "first": v = num.iloc[0] if cnt else None
                elif agg == "last": v = num.iloc[-1] if cnt else None
                else: raise ValueError(f"不支持的收集聚合方式「{agg}」")
                res = res.copy()
                res[asname] = v
            if merge == "cols":
                if base_rows is None:
                    base_rows = len(res)
                if len(res) != base_rows:
                    raise ValueError(f"列追加（cols）合并需每轮结果行数一致：首轮 {base_rows} 行，当前「{_text}」为 {len(res)} 行")
                if out is None:
                    out = res.reset_index(drop=True)
                else:
                    out = pd.concat([out, res.reset_index(drop=True)], axis=1)
                    # 横向拼接会重复 base 列名 → 全局唯一化（同名第 N 次出现加 _N，且避开已占用的候选名），避免 df_info 遇重复列崩溃（IT-022）
                    new_cols, used = [], set()
                    for c in out.columns:
                        base = str(c); cand, k = base, 1
                        while cand in used:
                            cand = f"{base}_{k}"; k += 1
                        used.add(cand); new_cols.append(cand)
                    out.columns = new_cols
            else:
                if out is None:
                    out = res
                else:
                    out = pd.concat([out, res], axis=0, ignore_index=True)
            # 通用循环：每次迭代后判断终止条件（基于本轮 body 结果 res），满足即停止
            if loop_type == "generic" and cond and res is not None and len(res) == 0:
                break  # 为空表视为结束条件命中（白名单：len==0 直接停）——保守
            if loop_type == "generic" and cond and res is not None and len(res) > 0:
                try:
                    stop_now = bool(eval(cond, {"__builtins__": {}}, {"_df": res, "len": len, "int": int, "float": float}))
                except Exception:
                    stop_now = False
                if stop_now:
                    break
    finally:
        _LOOP_PROG["active"] = False
    if out is None:
        return df.copy()
    return out


def _do_dedupe(df, m):
    """去重：按指定列（或全表）去重。keep=first（默认保留第一条）/ last（保留最后一条）/ all（全部重复都不保留）。"""
    cols = [c for c in (m.get("cols") or []) if c in df.columns]
    keep = m.get("keep") or "first"
    if keep == "last":
        k = "last"
    elif keep == "all":  # 全部重复一个不留
        k = False
    else:
        k = "first"
    return df.drop_duplicates(subset=cols or None, keep=k).reset_index(drop=True)


def _do_dropna(df, m):
    """剔空值：删除含空值的行。cols=指定列（留空=全表），how=any 任一列空即删 / all 全空才删。"""
    cols = [c for c in (m.get("cols") or []) if c in df.columns]
    how = m.get("how") or "any"
    if how not in {"any", "all"}:
        how = "any"
    return df.dropna(subset=cols or None, how=how).reset_index(drop=True)


def _do_replace(df, m):
    """替换值：把指定列的 旧值 替换为 新值（留空→空值）。支持逗号分隔的多个旧值。"""
    col = m.get("col")
    if col not in df.columns:
        raise ValueError("替换需选择列")
    if not m.get("to") and m.get("to") != 0:
        raise ValueError("替换需填写替换为的值")
    old = m.get("old") if m.get("old") != "" else None  # 留空旧值 → 替换空值
    out = df.copy()
    newv = m["to"]
    # 目标列是数值、新值为文本时先转 object，避免引入混合 dtype 的告警
    if isinstance(newv, str) and str(out[col].dtype) in {"float64", "int64", "Int64", "Float64"}:
        out[col] = out[col].astype(object)
    if old is None:
        mask = out[col].isna()
        if not mask.any():
            raise ValueError(f"列「{col}」没有空值可替换")
        out.loc[mask, col] = newv
    else:
        olds = [str(x).strip() for x in str(old).split(",") if str(x).strip()]
        mask = out[col].astype(str).isin(olds)
        if not mask.any():
            raise ValueError(f"列「{col}」中没有「{old}」可替换")
        out.loc[mask, col] = newv
    return out


def _do_sort(df, m):
    """排序：按若干列升/降排序。支持逐列独立方向（dirs 数组）。"""
    cols = [c for c in (m.get("cols") or []) if c in df.columns]
    if not cols:
        return df
    dirs = m.get("dirs") or []
    if dirs and len(dirs) == len(cols):
        asc = [str(d).lower() != "desc" for d in dirs]
    else:
        asc = bool(m.get("asc", True))
    return df.sort_values(by=cols, ascending=asc, kind="mergesort").reset_index(drop=True)


def _do_custom_sort(df, m):
    """自定义排序：按用户输入的取值顺序重排行。未出现在顺序中的值统一排最前/最后。
    IT-240：支持 list=清单名 直接调用——__sales_dept__=内置二级单位（SALES_DEPT），
    其余查配置中心 SORT_LISTS；清单解析成功则优先于手动 values，解析失败回落 values。"""
    col = m.get("col")
    if not col or col not in df.columns:
        return df
    order = [str(v).strip() for v in re.split(r"[，,、|;；\n\t\x0b\x0c\r ]+", str(m.get("values") or "")) if str(v).strip()]
    lst = str(m.get("list") or "").strip()
    if lst:
        if lst == "__sales_dept__":
            src = [str(x).strip() for x in (cfg.SALES_DEPT or []) if str(x).strip()]
        else:
            sl = cfg.get_effective().get("SORT_LISTS") or {}
            src = [str(x).strip() for x in (sl.get(lst) or []) if str(x).strip()]
        if src:
            order = src   # 清单优先：配置中心改清单，方法下次运行自动跟随
    if not order:
        return df.sort_values(col, kind="mergesort").reset_index(drop=True)  # 留空=退回升序
    num_ok = True
    try:
        fnum = [float(v) for v in order]
    except Exception:
        num_ok = False
    idx = {v: i for i, v in enumerate(order)}

    def _rk(x):
        if pd.isna(x) or x is None:
            return None
        vs = str(x).strip()
        if num_ok:
            try:
                vs = str(float(vs))
            except Exception:
                pass
        try:
            return idx[vs]
        except KeyError:
            return None

    keys = df[col].map(_rk)
    unk_first = str(m.get("unk", "last")) == "first"
    huge = 10 ** 9
    kk = pd.to_numeric(keys, errors="coerce").astype("float64").fillna(-1.0 if unk_first else float(huge))
    df2 = df.assign(_k=kk).sort_values("_k", kind="mergesort")
    # 未匹配行的内部相对顺序保持原序，匹配行按用户清单顺序
    return df2.drop(columns=["_k"]).reset_index(drop=True)


def _do_fillna(df, m):
    """填充缺失：指定列填值，或 method=ffill/bfill 前向/后向填充；by 分组列 → 组内各自填充。"""
    cols = [c for c in (m.get("cols") or []) if c in df.columns]
    meth = m.get("method") or ""
    value = m.get("value")
    if not meth and value is None:
        return df
    out = df.copy()
    by_cols = [c for c in (m.get("by") or []) if c in df.columns] if m.get("by") else []
    if meth in {"ffill", "bfill"}:
        ff = lambda s: s.ffill() if meth == "ffill" else s.bfill()
        if by_cols:
            if cols:
                for c in cols:
                    out[c] = out.groupby(by_cols, sort=False, dropna=False)[c].transform(ff)
            else:
                for c in out.columns:
                    if c in by_cols:
                        continue
                    out[c] = out.groupby(by_cols, sort=False, dropna=False)[c].transform(ff)
        elif cols:
            out[cols] = out[cols].ffill() if meth == "ffill" else out[cols].bfill()
        else:
            out = out.ffill() if meth == "ffill" else out.bfill()
    elif meth in {"mean", "median", "max", "min"}:
        # IT-198：KNIME Missing Value 补齐——按列统计值填充（均值/中位数/最大/最小）
        # 统计值取自该列自身的非空值（选了分组列则组内各自统计）；列全空/纯文本列保持原样
        def _stat_ff(sv, _meth=meth):
            num = pd.to_numeric(sv, errors="coerce")
            if not num.notna().any():
                return sv
            v = {"mean": num.mean(), "median": num.median(),
                 "max": num.max(), "min": num.min()}[_meth]
            return sv.fillna(v)
        if by_cols:
            targets = cols if cols else [c for c in out.columns if c not in by_cols]
            for c in targets:
                out[c] = out.groupby(by_cols, sort=False, dropna=False)[c].transform(_stat_ff)
        elif cols:
            for c in cols:
                out[c] = _stat_ff(out[c])
        else:
            for c in out.columns:
                out[c] = _stat_ff(out[c])
    else:
        for c in (cols or list(df.columns)):
            if by_cols and c not in by_cols:
                out[c] = out.groupby(by_cols, sort=False, dropna=False)[c].transform(
                    lambda s, cv=value: s.fillna(cv))
            else:
                out[c] = out[c].fillna(value)
    return out


def _do_prev_diff(df, m):
    """环比/同比：较上一行/上一组的增减值与增减率。
    输出两列：{name}（差值）与 {name}_率（环比/同比 %，空值=上期缺失）。
    mode=diff 差值 / pct 增长率；by 分组列 → 组内各自环比；periods=N → 同比(隔N行比较)。"""
    col = m.get("col")
    if not col or col not in df.columns:
        return df
    out = df.copy()
    name = m.get("name") or f"{col}_环比"
    mode = m.get("mode") or "diff"
    periods = int(m.get("periods") or 1)
    bys = [c for c in (m.get("by") or []) if c in df.columns] if m.get("by") else []
    s = pd.to_numeric(out[col], errors="coerce")
    if bys:
        g = out.groupby(bys, sort=False, dropna=False)[col]
        prev = g.shift(periods=periods)
    else:
        prev = s.shift(periods=periods)
    if mode == "pct":
        # 上期<=0 时增长率为空（避免除零/符号误导）
        base = prev.astype(float)
        out[name] = ((s.astype(float) - base) / base.replace(0, np.nan) * 100).where(base.notna().fillna(False), np.nan)
    else:
        out[name] = s - prev
    return out


def _do_row_number(df, m):
    """分组内行序号（SQL ROW_NUMBER / Excel COUNTIF 累计）：给每组行编号 1,2,3…"""
    out = df.copy()
    name = m.get("name") or "行号"
    start = int(m.get("start") or 1)
    bys = [c for c in (m.get("by") or []) if c in df.columns] if m.get("by") else []
    if bys:
        out[name] = out.groupby(bys, sort=False, dropna=False).cumcount() + start
    else:
        out[name] = range(start, start + len(out))
    return out


# 文本多效清洗规则：key -> (说明, 处理函数)
def _do_clean_text(df, m):
    """文本多效清洗：去全角、去首尾+中间多余空格、去括号内容、去 emoji。"""
    cols = [c for c in (m.get("cols") or []) if c in df.columns] if m.get("cols") else list(df.columns)
    toks = m.get("tokens") or []
    if isinstance(toks, str):
        toks = [t.strip() for t in toks.split(",") if t.strip()]
    include_ok = set(toks)
    import unicodedata
    emoji_pat = None
    if ("all" in include_ok) or ("emoji" in include_ok):
        # 匹配常见 emoji/符号区段；保留中文/字母/数字
        emoji_pat = re.compile(
            "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\uD83C-\uD83E]"
        )
    def _one(x):
        if pd.isna(x):
            return x
        s = str(x)
        if ("all" in include_ok) or ("fullwidth" in include_ok):
            s = unicodedata.normalize("NFKC", s)  # 全角→半角（含全角数字/字母）
        if ("all" in include_ok) or ("space" in include_ok):
            s = re.sub(r"\s+", " ", s).strip()  # 连续空白→单空格 + 去首尾
        if ("all" in include_ok) or ("bracket" in include_ok):
            s = re.sub(r"[（(][^()（）]*[)）]", "", s)  # 去成对括号内内容
        if emoji_pat:
            s = emoji_pat.sub("", s)
        return s
    for c in cols:
        if df[c].dtype == "object":
            df[c] = df[c].map(_one)
    return df


def _do_fuzzy_dedup(df, m):
    """模糊去重：按指定列（缺省全表）检测近似重复行。keys=参与对比列，threshold=相似度阈值(0~1，默认0.85)，
    keep=first 保留最早出现的行 / last 保留最晚出现的行 / all 该组重复全部删除。"""
    import difflib
    keys = [c for c in (m.get("keys") or []) if c in df.columns] or list(df.columns)
    thr = float(m.get("threshold") or 0.85)
    keep = m.get("keep") or "first"
    _norm = lambda s: re.sub(r"\s+", " ", str(s).strip().lower())
    sig = ["|".join(_norm(x) for x in row) for row in df[keys].astype(object).itertuples(index=False)]
    order = sorted(range(len(df)), key=lambda i: sig[i])
    groups = []          # 每组 [(canonical_sig, [原始行号...])]
    for i in order:
        cs = sig[i]
        for can, members in groups:
            if difflib.SequenceMatcher(None, cs, can).ratio() >= thr:
                members.append(i)
                break
        else:
            groups.append([cs, [i]])
    drop = set()
    for _, members in groups:
        if len(members) < 2:
            continue
        if keep == "all":
            drop.update(members)
        elif keep == "last":
            drop.update(members[:-1])
        else:  # first
            drop.update(members[1:])
    return df.drop(index=sorted(drop)).reset_index(drop=True) if drop else df


def _mask_phone(s):
    m = re.match(r"^(\d{3})\d{4}(\d{4})", s)
    return f"{m.group(1)}****{m.group(2)}" if m else s


def _mask_idno(s):
    m = re.match(r"^(\d{6})\d+(\d{4})", s)
    return f"{m.group(1)}**********{m.group(2)}" if m else s


def _mask_email(s):
    m = re.match(r"^([^@]{0,4})[^@]*@(.+)$", s)
    return f"{m.group(1)}****@{m.group(2)}" if m else s


def _mask_name(s):
    s2 = str(s)
    if len(s2) <= 1:
        return "*"
    if len(s2) == 2:
        return s2[0] + "*"
    return s2[0] + "*" * (len(s2) - 2) + s2[-1]


def _do_mask(df, m):
    """敏感数据脱敏：cols=要脱敏的列，rule = phone 手机号 / idno 身份证 / email 邮箱 / name 姓名 / maskall 整段打码。
    原列值被替换为打码后的内容（保留原结构）。非文本列先转文本处理，空值原样保留。"""
    cols = [c for c in (m.get("cols") or []) if c in df.columns]
    if not cols:
        return df
    rule = m.get("rule") or "phone"
    fn = {"phone": _mask_phone, "idno": _mask_idno, "email": _mask_email,
          "name": _mask_name, "maskall": lambda s: "*" * len(str(s))}.get(rule, _mask_phone)
    out = df.copy()
    for c in cols:
        out[c] = df[c].map(lambda x: x if pd.isna(x) else fn(x))
    return out


def _do_dq_report(df, m):
    """数据质量体检：逐列输出统计报告表。列：列名 / 类型 / 行数 / 非空数 / 缺失数 / 缺失率% / 唯一数 / 最小值 /
    最大值 / 均值 / 中位数 / TOP1 值 / TOP1出现次数。数值列才填最值/均值/中位数，其余留空。"""
    rows = []
    for c in df.columns:
        s_raw = df[c]
        n = len(s_raw)
        non_null = int(s_raw.notna().sum())
        missing = n - non_null
        mrate = round(missing / n * 100, 2) if n else 0.0
        uni = int(s_raw.nunique())
        num = pd.to_numeric(s_raw, errors="coerce")
        is_num = bool(num.notna().sum() / n >= 0.5) if n else False
        vals = s_raw.dropna()
        top1 = vals.value_counts().head(1) if len(vals) else None
        r = {
            "列名": c, "类型": str(s_raw.dtype), "行数": n, "非空数": non_null, "缺失数": missing,
            "缺失率%": mrate, "唯一数": uni,
            "最小值": round(float(num.min()), 6) if is_num and num.notna().any() else "",
            "最大值": round(float(num.max()), 6) if is_num and num.notna().any() else "",
            "均值": round(float(num.mean()), 6) if is_num and num.notna().any() else "",
            "中位数": round(float(num.median()), 6) if is_num and num.notna().any() else "",
            "TOP1值": str(top1.index[0]) if top1 is not None and len(top1) else "",
            "TOP1次数": int(top1.iloc[0]) if top1 is not None and len(top1) else "",
        }
        rows.append(r)
    return pd.DataFrame(rows)


def _do_share(df, m):
    """组内占比：col=数值列，by=分组列（缺省全表），mode=share 占比% / cumshare 帕累托累计占比% / rank 组内名次，
    新增一列结果。share 量纲为百分比（组内加总≈100）。"""
    col = m.get("col")
    if not col or col not in df.columns:
        return df
    bys = [c for c in (m.get("by") or []) if c in df.columns] if m.get("by") else []
    mode = m.get("mode") or "share"
    name = m.get("name") or (f"{col}_占比" if mode != "cumshare" else f"{col}_累计占比")
    out = df.copy()
    out["__num"] = pd.to_numeric(out[col], errors="coerce")
    grp_all = out.groupby(bys, sort=False, dropna=False) if bys else None
    if mode == "rank":
        val = grp_all["__num"].rank(ascending=False, method="min") if grp_all is not None else out["__num"].rank(ascending=False, method="min")
        out[name] = val
        out = out.drop(columns=["__num"])
        return out
    total = grp_all["__num"].transform("sum") if grp_all is not None else out["__num"].sum()
    if mode == "cumshare":
        # 帕累托：组内按数值降序 → 累计占比 → 映射回原行序
        order = np.argsort(-out["__num"].values, kind="mergesort")
        denom = total.reindex(out.index).values if grp_all is not None else out["__num"].sum()
        cumvals = {}
        if grp_all is not None:
            keys = list(zip(*[out[b].values for b in bys]))
            seen = {}
            for p, i in enumerate(order):
                i = int(i)
                k = tuple(keys[i])
                share = out["__num"].values[i] / denom[i] * 100
                seen[k] = share + seen.get(k, 0.0)
                cumvals[out.index[i]] = seen[k]
        else:
            running = 0.0
            for p, i in enumerate(order):
                i = int(i)
                running += out["__num"].values[i] / denom * 100
                cumvals[out.index[i]] = running
        out[name] = pd.Series(cumvals).reindex(out.index).astype(float)
    else:
        denom = total.replace(0, np.nan) if not np.isscalar(total) else (np.nan if total == 0 else float(total))
        out[name] = out["__num"] / denom * 100
    out = out.drop(columns=["__num"])
    return out


def _do_anomaly(df, m):
    """异常检测：z-score（3σ）/ IQR（1.5 倍四分位距）离群点检测。
    col=目标数值列, method=zscore|iqr, direction=both|high|low,
    mode=flag 追加 {col}_异常 与 {col}_偏离 两列 / filter 仅保留异常行 / drop 删除异常行。"""
    col = m.get("col")
    if not col or col not in df.columns:
        return df
    num = pd.to_numeric(df[col], errors="coerce")
    direction = m.get("direction") or "both"
    mode = m.get("mode") or "flag"
    ok = num.notna()
    if direction == "high":
        hi_anom, lo_anom = True, False
    elif direction == "low":
        hi_anom, lo_anom = False, True
    else:
        hi_anom, lo_anom = True, True
    if m.get("method") == "iqr":
        q1, q3 = num.quantile([0.25, 0.75])
        iqr = (q3 - q1)
        mult = float(m.get("iqr_mult") or 1.5)
        lo, hi = q1 - mult * iqr, q3 + mult * iqr
        dist_hi = (num - hi).clip(lower=0)
        dist_lo = (lo - num).clip(lower=0)
        if not hi_anom:
            dist_hi = dist_hi * 0
        if not lo_anom:
            dist_lo = dist_lo * 0
        dev = (dist_hi + dist_lo) / iqr if (iqr and iqr == iqr and iqr != 0) else (dist_hi * 0)
        is_bad = (dist_hi > 0) | (dist_lo > 0)
    else:
        thr = float(m.get("z_thresh") or 3.0)
        mean, std = num.mean(), num.std()
        z = (num - mean) / std if std and std == std and std != 0 else pd.Series(0.0, index=num.index)
        is_bad = ((z >= thr) & hi_anom) | ((z <= -thr) & lo_anom)
        dev = z.abs()
    is_bad = is_bad & ok
    label = np.where(is_bad, np.where((dist_hi > 0) if (m.get("method") == "iqr") else (z > 0), "偏高", "偏低"), "正常")
    label = pd.Series(np.where(ok, label, "正常"), index=df.index)
    if mode == "filter":
        return df[is_bad.fillna(False)].reset_index(drop=True)
    if mode == "drop":
        return df[~is_bad.fillna(False)].reset_index(drop=True)
    nm = m.get("name") or f"{col}_异常"
    dvn = (m.get("devname") or f"{col}_偏离") if nm != f"{col}_异常" else f"{col}_偏离"
    out = df.copy()
    out[nm] = label
    out[dvn] = pd.Series(dev.where(ok), index=df.index).astype(float)
    return out


def _cond_mask(s, op, value):
    """把一条可视化筛选条件的匹配掩码作用到系列上。op ∈ 文本/数值/空值/包含 等，见前端。"""
    num_ops = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
    if op == "==":  # IT-095：兼容前端 == 写法，归一化到 =
        op = "="
    if op in num_ops:
        num = float(value)
        return num_ops[op](pd.to_numeric(s, errors="coerce"), num)
    if op == "=":
        return s.astype(str) == str(value)
    if op == "!=":
        return s.astype(str) != str(value)
    if op == "contains":
        return s.astype(str).str.contains(str(value), case=False, na=False)
    if op == "not_contains":
        return ~s.astype(str).str.contains(str(value), case=False, na=False)
    if op == "empty":
        return s.isna() | (s.astype(str).str.strip() == "")
    if op == "not_empty":
        return ~(s.isna() | (s.astype(str).str.strip() == ""))
    if op == "in":
        items = [str(x).strip() for x in str(value or "").split(",") if str(x).strip()]
        return s.astype(str).isin(items) if items else pd.Series([False] * len(s), index=s.index)
    if op == "not_in":  # IT-094：值集合排除（filter_by_values 排除模式）
        items = [str(x).strip() for x in str(value or "").split(",") if str(x).strip()]
        return ~s.astype(str).isin(items) if items else pd.Series([True] * len(s), index=s.index)
    raise ValueError(f"不支持的筛选运算符：{op}")


def _do_filter(df, m):
    """筛选：优先用可视化条件列表（filters 数组 + and/or 逻辑），兼容旧的内嵌表达式 expr。"""
    filters = m.get("filters") or []
    if filters:
        logic = str(m.get("logic") or "and").lower()
        valid = [f for f in filters if f.get("col") and (f.get("op") or "") not in {"", None}]
        if not valid:
            raise ValueError("筛选方法需至少填一条条件（列 + 运算符 + 值）")
        keep = None
        for f in valid:
            col = str(f["col"])
            if col not in df.columns:
                raise ValueError(f"筛选列「{col}」在该步骤不存在")
            try:
                mask = _cond_mask(df[col], f.get("op"), f.get("value"))
            except (TypeError, ValueError) as ex:
                raise ValueError(f"条件「{col} {f.get('op')} {f.get('value')}」无法解析为数值/文本：{ex}")
            keep = mask if keep is None else ((keep & mask) if logic == "and" else (keep | mask))
        return df[keep.fillna(False).astype(bool)].reset_index(drop=True)
    expr = (m.get("expr") or "").strip()
    if not expr:
        raise ValueError("筛选方法需填写条件，例：收入 > 100000")
    mask = _safe_eval(expr, df)
    if isinstance(mask, (int, float, bool)):
        mask = pd.Series([bool(mask)] * len(df), index=df.index)
    else:
        mask = mask.fillna(False).astype(bool)
    return df[mask].reset_index(drop=True)


def _do_select(df, m):
    """取列：只保留选择的列。"""
    cols = [c for c in (m.get("cols") or []) if c in df.columns]
    if not cols:
        raise ValueError("取列方法需至少选择 1 列")
    return df[cols].copy()


def _do_hstack(df, m, ref_frames=None):
    """横向拼接（IT-199 · KNIME 缺口第二批）：两表按行号左右拼成一张，不按键。

    align：pad(默认)=行数不齐时短表底部补空行；trim=截断到较短表的行数。
    重名列自动加后缀（默认 _附）避免歧义；参考表自带的 RowID 列不带过来（保留本表的）。
    """
    ref_table = m.get("ref_table") or ""
    if not ref_table or ref_table not in (ref_frames or {}):
        raise ValueError("横向拼接需选择有效的参考表")
    ref = ref_frames[ref_table]
    if ref is None:
        raise ValueError(f"参考表「{tbl_cn(ref_table)}」为空")
    align = m.get("align") or "pad"
    suffix = str(m.get("suffix") or "_附")
    a = df.reset_index(drop=True).copy()
    b = ref.reset_index(drop=True).copy()
    if "RowID" in b.columns:
        b = b.drop(columns=["RowID"])
    if align == "trim":
        n = min(len(a), len(b))
        a, b = a.iloc[:n].reset_index(drop=True), b.iloc[:n].reset_index(drop=True)
    dup = set(a.columns) & set(b.columns)
    if dup:
        b = b.rename(columns={c: c + suffix for c in dup})
    return pd.concat([a, b], axis=1)


def _do_fuzzy_match(df, m, ref_frames=None):
    """模糊匹配另一表（IT-196 · KNIME 缺口清单第一批）：本表文本列 vs 参考表列的近似匹配。

    用 difflib（标准库，零新增依赖）做相似度匹配：对本表每个不重复取值，在参考列的
    不重复取值里找最佳匹配；相似度 ≥ threshold 才算命中。
    输出两列：最佳匹配值（默认「{本列}_匹配」）+ 相似度（0~1，默认「{匹配列}_相似度」）。
    未命中留空。典型场景：企业名称写法不一的两张表做台账关联（「华兴科技」≈「华兴科技有限公司」）。
    """
    import difflib
    col = m.get("col"); ref_table = m.get("ref_table") or ""; ref_col = m.get("ref_col") or ""
    thr = float(m.get("threshold") or 0.6)
    nc = str(m.get("name") or "").strip() or f"{col}_匹配"
    sc = str(m.get("score_name") or "").strip() or f"{nc}_相似度"
    if col not in df.columns:
        raise ValueError("模糊匹配另一表需选择本表列")
    if not ref_table or ref_table not in (ref_frames or {}):
        raise ValueError("模糊匹配另一表需选择有效的参考表")
    ref = ref_frames[ref_table]
    if ref is None or ref_col not in ref.columns:
        raise ValueError(f"参考表「{tbl_cn(ref_table)}」中没有列「{ref_col}」，请重新选择")
    ref_vals = [str(v) for v in ref[ref_col].dropna().unique()
                if str(v).strip() and str(v).lower() != "nan"]
    if not ref_vals:
        raise ValueError(f"参考表「{tbl_cn(ref_table)}」的列「{ref_col}」没有可用取值")
    _cache = {}

    def _best(x):
        x = str(x)
        if x in _cache:
            return _cache[x]
        if not x.strip() or x.lower() == "nan":
            _cache[x] = ("", 0.0)
            return _cache[x]
        hit = difflib.get_close_matches(x, ref_vals, n=1, cutoff=thr)
        if hit:
            _cache[x] = (hit[0], round(difflib.SequenceMatcher(None, x, hit[0]).ratio(), 3))
        else:
            _cache[x] = ("", 0.0)
        return _cache[x]

    # 只对不重复取值算一次（大表去重后通常几百~几千个取值，逐行会浪费）
    uniq = {v: _best(v) for v in pd.unique(df[col].astype(str))}
    df = df.copy()
    df[nc] = df[col].astype(str).map(lambda x: uniq[x][0])
    if m.get("with_score", True):
        df[sc] = df[col].astype(str).map(lambda x: uniq[x][1])
    return df


def _do_date_format(df, m):
    """日期格式化（IT-196 · KNIME 缺口清单第一批）：把日期列转成指定格式的文本列。

    fmt 用 strftime 写法（%Y-%m-%d 等）；fmt_custom 非空时优先于预设 fmt。
    解析失败的值输出空串，不报错。
    """
    col = m.get("col")
    fmt = str(m.get("fmt_custom") or "").strip() or str(m.get("fmt") or "%Y-%m-%d")
    nc = str(m.get("name") or "").strip() or f"{col}_文本"
    if col not in df.columns:
        raise ValueError("日期格式化需选择日期列")
    dt = pd.to_datetime(df[col], errors="coerce")
    df = df.copy()
    df[nc] = dt.dt.strftime(fmt).fillna("")
    return df


def _do_match_ref(df, m, ref_frames=None):
    """匹配另一表：保留本表某列的值是否出现在『参考表某列』的行（等价 SQL IN / NOT IN）。
    mode：in 保留出现在参考列的行（取交集）；not_in 保留未出现的行（取差集）。"""
    col = m.get("col"); ref_table = m.get("ref_table") or ""; ref_col = m.get("ref_col") or ""
    mode = m.get("mode") or "in"
    if col not in df.columns:
        raise ValueError("匹配另一表需选择本表列")
    if not ref_table or ref_table not in (ref_frames or {}):
        raise ValueError("匹配另一表需选择有效的参考表")
    ref = ref_frames[ref_table]
    if ref is None or ref_col not in ref.columns:
        raise ValueError(f"参考表「{tbl_cn(ref_table)}」中没有列「{ref_col}」，请重新选择")
    vals = set(ref[ref_col].dropna().astype(str))
    mask = df[col].astype(str).isin(vals)
    if mode == "not_in":
        mask = ~mask
    return df[mask].reset_index(drop=True)


def _do_mapping(df, m, ref_frames=None):
    """映射：用参考映射表的『键列→值列』把本表某列的值翻译成另一套词。
    支持填拆分符（sep）：把格内多值按 sep 拆开逐项映射再按 rsep 拼回（如 A,B → 甲,乙）。
    miss：keep=未匹配保留原值；blank=未匹配填空。"""
    col = m.get("col"); ref = m.get("ref_table") or ""; kc = m.get("ref_key") or ""; vc = m.get("ref_val") or ""
    name = (m.get("name") or "").strip(); sep = m.get("sep") or ""; rsep = m.get("rsep") or sep
    miss = m.get("miss") or "keep"
    if col not in df.columns:
        raise ValueError("映射需选择本表待映射列")
    if not name:
        raise ValueError("映射需填写结果列名")
    if not ref or ref not in (ref_frames or {}):
        raise ValueError("映射需选择有效的参考映射表")
    rdf = ref_frames[ref]
    if rdf is None or kc not in rdf.columns or vc not in rdf.columns:
        raise ValueError(f"参考映射表「{tbl_cn(ref)}」缺少键列或值列，请重新选择")
    mp = {}
    for k, v in zip(rdf[kc].astype(str), rdf[vc].astype(str)):
        kk = str(k).strip()
        if kk:
            mp[kk] = str(v)

    def _one(raw):
        if raw is None or (isinstance(raw, float) and pd.isna(raw)):
            return raw if miss == "keep" else ""
        s = str(raw)
        if sep:
            out = [mp[t.strip()] if t.strip() in mp else (t.strip() if miss == "keep" else "")
                   for t in s.split(sep)]
            return rsep.join(out)
        return mp.get(s, s if miss == "keep" else "")

    out = df.copy()
    out[name] = df[col].map(_one)
    return out


def _do_format(df, m):
    """列格式：把数值列按百分比 / 小数位 / 千分位格式化为文本列。"""
    col = m.get("col"); mode = m.get("mode") or "decimal"; dec = int(m.get("decimals") or 0)
    name = (m.get("name") or "").strip() or col
    if col not in df.columns:
        raise ValueError("格式需选择数值列")
    s = pd.to_numeric(df[col], errors="coerce")
    x100 = bool(m.get("x100"))

    def _fmt(v):
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return ""
        v = float(v)
        if mode == "percent":
            return f"{(v * 100 if x100 else v):.{dec}f}%"
        if mode == "thousands":
            return f"{v:,.{dec}f}"
        return f"{v:.{dec}f}"

    out = df.copy()
    out[name] = s.map(_fmt)
    return out


def _do_py_script(df, m):
    """Py 脚本：在受限命名空间执行用户代码，取执行后赋值的 result 作为新列。最灵活。

    🔧 v758：加超时保护（signal.alarm，默认 30 秒，方法配置 timeout 可覆盖）。
    此前 exec 无任何时限——方法链里一段 while True: pass 会把请求线程永久挂死
    （画布上的 py 节点走 py_run 子进程沙箱本就有 20s 超时，这条方法链内的原来裸奔）。
    signal.alarm 仅主线程可用（Flask threaded 下执行到这里的正是各请求线程）；
    Windows 无 SIGALRM，静默跳过保持原行为。"""
    import signal
    code = m.get("code") or ""; name = (m.get("name") or "").strip()
    if not name:
        raise ValueError("Py 脚本需填写结果列名")
    if not code.strip():
        raise ValueError("Py 脚本需填写代码")
    try:
        timeout = int(m.get("timeout") or 30)
    except (TypeError, ValueError):
        timeout = 30
    env = {"df": df, "pd": pd, "np": np}
    old_handler = None
    use_alarm = hasattr(signal, "SIGALRM") and timeout > 0

    class _ScriptTimeout(Exception):
        pass

    def _on_alarm(signum, frame):
        raise _ScriptTimeout()

    try:
        if use_alarm:
            old_handler = signal.signal(signal.SIGALRM, _on_alarm)
            signal.alarm(timeout)
        try:
            exec(code, env)
        except _ScriptTimeout:
            raise ValueError(f"Py 脚本执行超时（>{timeout} 秒）——请检查代码里是否有死循环或超大数据量的操作")
        except Exception as e:
            raise ValueError(f"Py 脚本执行出错（{type(e).__name__}）：{e}")
    finally:
        if use_alarm:
            signal.alarm(0)
            if old_handler is not None:
                signal.signal(signal.SIGALRM, old_handler)
    if "result" not in env:
        raise ValueError("Py 脚本需在代码末尾给 result 赋值（列表 / Series / 数组）")
    res = env["result"]
    if res is None or (hasattr(res, "__len__") and len(res) != len(df)):
        raise ValueError("result 的长度必须与本表行数一致")
    out = df.copy()
    out[name] = res
    return out


def _do_regex_extract(df, m):
    """正则提取：用正则从源列提取一段文本放到新列（无捕获组＝取整段匹配，单组＝取该组）。"""
    col = m.get("col"); name = (m.get("name") or "").strip(); pattern = (m.get("pattern") or "").strip()
    if col not in df.columns:
        raise ValueError("正则提取需选择源列")
    if not name:
        raise ValueError("正则提取需填写目标列名")
    if not pattern:
        raise ValueError("正则提取需填写正则表达式")
    # str.extract 要求至少一个捕获组：无捕获组时自动把整段正则为第 1 组（含非捕获组/转义括号时自动补）
    probe = re.sub(r'\\.|\(\?:|\(\?[iLmsux]*[=!<]', "", pattern)
    use = pattern if "(" in probe else "(" + pattern + ")"
    try:
        extracted = df[col].astype(str).str.extract(use, expand=False)
    except Exception as e:
        raise ValueError(f"正则表达式无效：{e}")
    clean = extracted.map(lambda v: "" if (v is None or (isinstance(v, float) and pd.isna(v))) else str(v))
    out = df.copy()
    out[name] = clean
    return out


def _do_astype(df, m):
    """类型转换：某列转 str/int/float。"""
    col = m.get("col"); dtype = m.get("dtype") or "str"
    if col not in df.columns:
        raise ValueError("类型转换需选择列")
    t = {"str": str, "str_": str, "int": "Int64", "float": "float64"}.get(dtype, str)
    try:
        out = df.copy()
        out[col] = out[col].astype(t)
        return out
    except Exception:
        raise ValueError(f"列「{col}」无法转换为类型 {dtype}（可能有无法解析的值）")


def _do_round(df, m):
    """舍入：某数值列四舍五入到指定位数。"""
    col = m.get("col"); dec = int(m.get("decimals") or 0)
    if col not in df.columns:
        raise ValueError("舍入需选择列")
    out = df.copy()
    try:
        out[col] = pd.to_numeric(out[col], errors="coerce").round(dec)
    except Exception:
        raise ValueError(f"列「{col}」不是可舍入的数值")
    return out


def _do_auto_cast(df, m):
    """自动类型转换（KNIME Auto Type Cast）：逐列自动推断并转换类型。
    文本数字→数值（全整数自动升 Int64）；日期格式→datetime；true/false/是/否→bool；其余保持文本。
    cols=指定列（留空=全部）；strict=true 时解析失败即报错，默认宽松（失败保持原值）。"""
    cols = m.get("cols")
    if isinstance(cols, str):
        cols = [c.strip() for c in cols.split(",") if c.strip() and c.strip() in df.columns]
    else:
        cols = [c for c in (cols or list(df.columns)) if c in df.columns]
    strict = bool(m.get("strict"))
    out = df.copy()
    for c in cols:
        s = out[c]
        if pd.api.types.is_datetime64_any_dtype(s) or pd.api.types.is_bool_dtype(s) or pd.api.types.is_numeric_dtype(s):
            continue  # 已是目标类型
        if s.dtype != "object":
            continue
        sample = s.dropna().astype(str).str.strip()
        if sample.empty or sample.str.len().eq(0).all():
            continue  # 全空
        # ① 布尔（true/false/yes/no/是/否 覆盖 ≥90%）
        low = sample.str.lower()
        bool_map = {"true": True, "false": False, "yes": True, "no": False, "是": True, "否": False}
        if low.isin(set(bool_map)).mean() >= 0.9:
            out[c] = s.astype(str).str.strip().str.lower().map(bool_map)
            continue
        # ② 数值（去掉千分位逗号/货币符号后解析，解析成功覆盖 ≥90%），全整数自动升级 Int64
        cleaned = sample.str.replace(r"[¥￥$,，\s]", "", regex=True)
        num = pd.to_numeric(cleaned, errors="coerce")
        if num.notna().mean() >= 0.9:
            if num.notna().all():
                out[c] = num.astype("Int64") if num.eq(num.round()).all() else num
            elif strict:
                raise ValueError(f"列「{c}」含无法解析为数值的值，请先清洗")
            else:
                out[c] = num.astype(object).where(num.notna(), s.astype(object))
            continue
        # ③ 日期（先判断形态：≥90% 含 4 位年份分隔符才尝试；解析覆盖 ≥90% 才转换，避免文本/分数列误转成 NaT 日期）
        date_like = sample.str.contains(r"(?:19|20)\d{2}[-/年\.]", regex=True, na=False)
        if date_like.mean() >= 0.9:
            cleaned_d = sample.str.replace("年", "-").str.replace("月", "-").str.replace("日", "").str.replace("/", "-", regex=False)
            dt = pd.to_datetime(cleaned_d, errors="coerce")
            if dt.notna().mean() >= 0.9:
                out[c] = dt
                continue
        # ④ 其余保持文本
        if strict:
            raise ValueError(f"列「{c}」无法自动识别为数值/日期/布尔类型")
    return out



def _cov(v):
    """把方法参数里的字符串按内容转成 int / float；空串或 None 返回 None；否则原样返回。"""
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if s == "" or s.lower() in ("none", "null"):
            return None
        if re.match(r"^-?\d+$", s):
            return int(s)
        if re.match(r"^-?\d+\.\d+$", s):
            return float(s)
        return v
    return v


def _sd(v):
    """日期参数转 Timestamp；空则返回 None（由工具库脚本走默认日期配置）。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return pd.to_datetime(v)
    except Exception:
        return v



def _do_pd_derive(df, m, ref_frames=None):
    """派生方法：把工具库脚本里的派生口径，当作可在方法工作台复用的方法。
    预设口径（_DERIVE_PRESET）输入须是对应源表；「自定义」则填口径名 + 任意参数，
    当前节点 DataFrame 作为该口径第一个位置参数执行。需要数据已加载。
    m.dsrc 可选：指定用哪张表作为输入（否则用当前节点表）。"""
    m = m or {}
    target = m.get("target")
    # 多来源表：dsrcs（列表）优先；向后兼容单个 dsrc
    dsrcs = m.get("dsrcs") or []
    if isinstance(dsrcs, str):
        dsrcs = [s for s in (dsrcs.split(",") if dsrcs else [])]
    dsrcs = [s.strip() for s in dsrcs if s and str(s).strip()]
    if not dsrcs:
        d = (m.get("dsrc") or "").strip()
        if d:
            dsrcs = [d]
    if dsrcs:
        frames = []
        for i, k in enumerate(dsrcs):
            base = (ref_frames or {}).get(k) if isinstance(ref_frames, dict) else None
            if base is None:
                base = _resolve_frame(k)
            if base is None:
                raise ValueError(f"找不到输入表「{k}」（第 {i + 1} 张），请确认它已加载过")
            frames.append(base)
    p = m.get("params") or {}
    if not SESSION.get("data"):
        raise ValueError("请先在「加载」步骤加载数据后再套用派生方法")
    try:
        if target == "custom":
            name = (m.get("name") or "").strip()
            if not name:
                raise ValueError("自定义口径：请填写要调用的口径名（如 get_effective_visit）")
            # IT-406：口径一律走工具库脚本（analyzer 已退场）
            fn = _cal_fn(name)
            if not callable(fn):
                raise ValueError(f"工具库脚本里没有这个口径：{name}")
            kv = {}
            for r in (m.get("kvs") or []):
                k = (r.get("k") or "").strip()
                if k:
                    kv[k] = _cov(r.get("v"))
            kv.update({k: _cov(v) for k, v in p.items()})
            if frames:
                return fn(*frames, **kv)
            return fn(df, **kv)
        entry = _DERIVE_PRESET.get(target)
        if not entry:
            raise ValueError(f"未知派生口径：{target}")
        fn_name, conv = entry
        # IT-382/IT-406：预设口径也走工具库脚本（口径的家）
        fn = _cal_fn(fn_name)
        if not callable(fn):
            raise ValueError(f"工具库脚本里没有这个口径：{fn_name}")
        kwargs = {}
        for k, kind in conv.items():
            v = p.get(k)
            if v is None or (isinstance(v, str) and not v.strip()):
                kwargs[k] = None
            elif kind == "m":
                kwargs[k] = int(v)
            elif kind == "ms":
                kwargs[k] = str(int(v))
            elif kind == "i":
                kwargs[k] = int(v)
            elif kind == "d":
                kwargs[k] = _sd(v)
            else:
                kwargs[k] = v
        return fn((frames[0] if frames else df), **kwargs)
    except ValueError as ve:
        raise ve
    except Exception as e:
        raise ValueError(f"派生口径「{target}」执行失败：请确认当前表是它需要的源表。{e}") from e



def _do_make_date(df, m):
    """组合日期（IT-245）：把「年 / 月 / 日」三列合成一个真正的日期列（缺日列时按 1 号）。

    供后续排序 / 日期区间筛选 / 日期差使用；源表常把日期拆成年月日三列。两位年
    （0~99，如 26）在 y2k=True（默认）时按 2000+ 处理。
    """
    y = m.get("y"); mo = m.get("m"); d = m.get("d")
    name = (m.get("name") or "").strip() or "日期"
    if y not in df.columns or mo not in df.columns:
        raise ValueError("组合日期需选择「年列」与「月列」")
    Y = pd.to_numeric(df[y], errors="coerce")
    M = pd.to_numeric(df[mo], errors="coerce")
    D = pd.to_numeric(df[d], errors="coerce") if (d and d in df.columns) else pd.Series(1, index=df.index)
    y2k = m.get("y2k")
    if y2k is None or y2k is True or str(y2k).lower() == "true":
        Y = Y.where(~((Y >= 0) & (Y < 100)), Y + 2000)   # 26 → 2026
    parts = pd.DataFrame({
        "year": Y.round().astype("Int64"),
        "month": M.round().astype("Int64"),
        "day": D.fillna(1).round().astype("Int64"),
    })
    out = pd.to_datetime(parts, errors="coerce")
    res = df.copy()
    res[name] = out
    return res



def _do_date_add(df, m):
    """日期加减（IT-289）：基准日期列 ± N 个「天 / 周 / 月 / 年」，输出仍是日期型列。

    常用户说：账期到期日、+30 天回访提醒、合同起止顺延。N 可为负（往前推）。
    """
    col = m.get("col"); unit = (m.get("unit") or "day").lower(); name = (m.get("name") or "").strip()
    if not col:
        raise ValueError("日期加减需选择「日期列」")
    if col not in df.columns:
        raise ValueError(f"列「{col}」不存在")
    try:
        num = int(float(m.get("n")))
    except (TypeError, ValueError):
        raise ValueError("日期加减的「数量」要填整数（可负，如 -7）")
    kw = {"day": "days", "week": "weeks", "month": "months", "year": "years"}.get(unit)
    if not kw:
        raise ValueError("日期加减的「单位」只支持 天 / 周 / 月 / 年")
    cn = {"day": "天", "week": "周", "month": "月", "year": "年"}[unit]
    nc = name or f"{col}{'+' if num >= 0 else '-'}{abs(num)}{cn}"
    dt = pd.to_datetime(df[col], errors="coerce")
    df[nc] = dt + pd.DateOffset(**{kw: num})
    return df


def _do_date_trunc(df, m):
    """日期归整（IT-289）：把日期落到所在「日 / 周 / 月 / 季 / 年」的起点，仍是日期型。

    与「日期格式化」的分工：格式化产出**文本**（好看、能直接分组），归整产出**真正的日期**——
    可以继续做日期差、区间筛选、按月相减。常用户说：把签到时间归到月初再按月统计。
    """
    col = m.get("col"); unit = (m.get("unit") or "month").lower(); name = (m.get("name") or "").strip()
    if not col:
        raise ValueError("日期归整需选择「日期列」")
    if col not in df.columns:
        raise ValueError(f"列「{col}」不存在")
    freq = {"day": "D", "week": "W", "month": "M", "quarter": "Q", "year": "Y"}.get(unit)
    if not freq:
        raise ValueError("日期归整的粒度只支持 日 / 周 / 月 / 季 / 年")
    cn = {"day": "日", "week": "周一", "month": "月初", "quarter": "季初", "year": "年初"}[unit]
    nc = name or f"{col}_{cn}"
    dt = pd.to_datetime(df[col], errors="coerce")
    df[nc] = dt.dt.to_period(freq).dt.start_time
    return df

def _do_top_n_group(df, m):
    """组内前N（IT-245）：按分组列，每组取排序列表值 最大/最小 的前 N 行；不选分组列=全表前 N。

    排序键自动适配：数值/日期直接用；文本先尝试解析为数值或日期，都不行按字典序。
    并列按原行序取（method="first"），结果稳定可复现。
    """
    col = m.get("col")
    if col not in df.columns:
        raise ValueError("组内前N需选择排序列")
    n_raw = m.get("n")
    n = 10 if n_raw in (None, "") else int(float(n_raw))
    if n < 1:
        raise ValueError("每组前 N 需 ≥ 1")
    order = m.get("order") or "desc"
    by = m.get("by")
    bys = [b for b in (by if isinstance(by, (list, tuple)) else ([by] if by else [])) if b in df.columns]
    s = df[col]
    if pd.api.types.is_numeric_dtype(s) or pd.api.types.is_datetime64_any_dtype(s):
        key = s
    else:
        num = pd.to_numeric(s, errors="coerce")
        if num.notna().any():
            key = num
        else:
            dt = pd.to_datetime(s, errors="coerce")
            key = dt if dt.notna().any() else s.astype(str)
    asc = (order == "asc")
    tmp = df.assign(__n_sort=key)
    if bys:
        r = tmp.groupby(bys, dropna=False)["__n_sort"].rank(method="first", ascending=asc)
    else:
        r = tmp["__n_sort"].rank(method="first", ascending=asc)
    return df[(r <= n).values].reset_index(drop=True)


def _do_normalize(df, m):
    """归一化 / 标准化（IT-245）：数值列 Min-Max 归一化(0~1) 或 Z-score 标准化(均值0/标准差1)，新增列。

    选「按分组归一化列」时各组各自归一化；除数为 0（该列/该组无变异）时输出 NaN。
    源列保持不变，结果写入「原列名 + 后缀」新列。
    """
    cols = [c for c in (m.get("cols") or []) if c in df.columns]
    if not cols:
        raise ValueError("归一化/标准化需至少选择 1 个数值列")
    mode = m.get("mode") or "minmax"
    by = m.get("by")
    bys = [b for b in (by if isinstance(by, (list, tuple)) else ([by] if by else [])) if b in df.columns]
    suffix = m.get("suffix")
    suffix = "_归一" if suffix in (None, "") else str(suffix)
    res = df.copy()
    for c in cols:
        num = pd.to_numeric(df[c], errors="coerce")
        if bys:
            grp = num.groupby([df[b] for b in bys] if len(bys) > 1 else df[bys[0]], dropna=False)
            if mode == "zscore":
                mu = grp.transform("mean"); den = grp.transform("std").replace(0, np.nan)
            else:
                mn = grp.transform("min"); mu = mn; den = (grp.transform("max") - mn).replace(0, np.nan)
        else:
            if mode == "zscore":
                mu = num.mean(); den = num.std()
            else:
                mn = num.min(); mu = mn; den = (num.max() - mn)
            if den != den or den == 0:
                den = np.nan
        res[str(c) + suffix] = (num - mu) / den
    return res


def _do_cross_join(df, m, ref_frames=None):
    """笛卡尔积（IT-245）：本表每行 × 参考表每行 的全组合（cross join）。

    重名列默认加「右_」前缀（可自定义）；行数 = 左表行数 × 右表行数，超「上限」
    （默认 500 万）时直接报错，避免误配把内存打爆。
    """
    ref_table = m.get("ref_table") or ""
    if not ref_table or ref_table not in (ref_frames or {}):
        raise ValueError("笛卡尔积需选择有效的参考表")
    ref = ref_frames[ref_table]
    if ref is None:
        raise ValueError(f"参考表「{tbl_cn(ref_table)}」为空")
    prefix = str(m.get("prefix") or "")
    cap = int(m.get("cap") or 5000000)
    a = df.reset_index(drop=True).copy()
    b = ref.reset_index(drop=True).copy()
    if "RowID" in b.columns:
        b = b.drop(columns=["RowID"])
    total = int(len(a)) * int(len(b))
    if total > cap:
        raise ValueError(f"笛卡尔积将生成 {total:,} 行（{len(a):,} × {len(b):,}），超过上限 {cap:,} 行；请先缩小任一表或调高上限")
    dup = set(a.columns) & set(b.columns)
    if prefix:
        b = b.rename(columns={c: prefix + str(c) for c in b.columns})
    elif dup:
        b = b.rename(columns={c: "右_" + str(c) for c in dup})
    key = "__xjoin_key__"
    out = a.assign(**{key: 1}).merge(b.assign(**{key: 1}), on=key, how="inner").drop(columns=[key])
    return out.reset_index(drop=True)



# ══════════════════════════════════════════════════════════════════════
# IT-352：列表（list）系列方法
#   配合 IT-351 的「去重列表 unique_list」聚合一起用 —— 让"值"真正能接着算：
#     去重列表 → 展开列表（一行变多行）/ 列表整理（去重·排序·取前N…）/ 列表查找（含不含某值）
#   注：输入列既可以是**真列表**（unique_list 产出），也可以是**文本**（此时按「拆分符号」拆开）
# ══════════════════════════════════════════════════════════════════════
def _as_list(v, sep=""):
    """把一个单元格的值当列表看：真 list/tuple/set 直接用；文本按 sep 拆（sep 空则整体算一个元素）。"""
    if isinstance(v, (list, tuple, set)):
        return [x for x in v]
    if v is None:
        return []
    try:
        if isinstance(v, float) and pd.isna(v):
            return []
    except Exception:
        pass
    t = str(v)
    if not t.strip() or t.lower() == "nan":
        return []
    if sep:
        return [x.strip() for x in t.split(sep) if x.strip()]
    return [t]


def _do_ungroup_list(df, m):
    """展开列表：列表列里**每个元素单独成一行**，其余列的值复制（KNIME 的 Ungroup）。

    典型用法：把「每个客户用过的产品」这种一行一格多值的列，摊成"一行一个产品"的明细，
    之后就能正常分组、透视、出图（否则多值挤在一格里没法统计）。
    """
    col = str(m.get("col") or "").strip()
    if not col:
        raise ValueError("请选择要展开的「列表列」")
    if col not in df.columns:
        raise ValueError(f"表里没有列「{col}」")
    sep = str(m.get("sep") or "")
    out_name = str(m.get("new_col") or "").strip() or col
    drop_empty = m.get("drop_empty")
    drop_empty = True if drop_empty is None else bool(drop_empty)

    tmp = df.copy()
    _key = "__cv_lst__"
    while _key in tmp.columns:
        _key += "_"
    tmp[_key] = [_as_list(v, sep) for v in tmp[col]]
    if drop_empty:
        tmp = tmp[tmp[_key].map(len) > 0]
    if not len(tmp):
        hint = "" if sep else "（如果这一列其实是**文本**而不是真列表，请在「按什么符号拆分」里填分隔符，例如 、 或 ,）"
        raise ValueError(f"列「{col}」里没有展开出任何元素{hint}")
    out = tmp.explode(_key, ignore_index=True)
    # ⚠ IT-352 修：原来只在 out_name != col 时才 drop 原列 —— 而默认 out_name 就等于 col，
    #   于是结果里出现「产品 + 产品」**两列同名**（实测踩到）。原列表列**一律**去掉，由展开列取代它。
    out = out.drop(columns=[col])
    if out_name in out.columns:                     # 撞名保护：目标列名已被别的列占用 → 让路
        _b, _i = out_name, 2
        while f"{_b}{_i}" in out.columns:
            _i += 1
        out_name = f"{_b}{_i}"
    out = out.rename(columns={_key: out_name})
    try:                                        # 展开列放回它原来的位置
        order = [out_name if c == col else c for c in df.columns]
        out = out[[c for c in order if c in out.columns]]
    except Exception:
        pass
    return out


_LIST_OPS = {
    "unique": "去重（保留首次出现顺序）", "sort": "排序（从小到大）", "unique_sort": "去重 + 排序",
    "reverse": "反转顺序", "head": "取前 N 个", "tail": "取后 N 个", "nth": "取第 N 个",
    "len": "元素个数", "join": "拼成文本", "join_count": "拼成文本（每个值带次数）",
}


def _do_list_ops(df, m):
    """列表整理：对「列表列」本身做去重 / 排序 / 取前 N / 取第 N 个 / 数个数 / 拼成文本。"""
    col = str(m.get("col") or "").strip()
    if not col:
        raise ValueError("请选择要整理的「列表列」")
    if col not in df.columns:
        raise ValueError(f"表里没有列「{col}」")
    op = str(m.get("op") or "unique").lower()
    if op not in _LIST_OPS:
        raise ValueError("不支持的列表操作：%s（可选：%s）" % (op, "、".join(_LIST_OPS)))
    sep = str(m.get("sep") or "、")
    n = m.get("n")
    n = 1 if n in (None, "") else int(n)
    if op in ("head", "tail", "nth") and n < 1:
        raise ValueError("N 要填 1 或更大的整数（例如「取前 3 个」就填 3）")
    out_name = str(m.get("out") or "").strip() or col

    def _one(v):
        # sep 同时用于「把文本拆成列表」和「把列表拼回文本」—— 首尾一致才闭环
        # （输入是真列表时 sep 不起作用，原样处理）
        lst = _as_list(v, sep)
        if op == "len":
            return len(lst)
        if op == "unique":
            return list(dict.fromkeys(lst))
        if op == "sort":
            return sorted([str(x) for x in lst])
        if op == "unique_sort":
            return sorted(set(str(x) for x in lst))
        if op == "reverse":
            return list(reversed(lst))
        if op == "head":
            return lst[:n]
        if op == "tail":
            return lst[-n:]
        if op == "nth":
            return lst[n - 1] if 1 <= n <= len(lst) else None
        if op == "join_count":
            cnt = {}
            for it in lst:
                cnt[it] = cnt.get(it, 0) + 1
            return sep.join("%s（%s）" % (k, cnt[k]) for k in dict.fromkeys(lst))
        return sep.join([str(x) for x in lst])          # join

    r = df.copy()
    r[out_name] = [_one(v) for v in r[col]]
    return r


def _do_list_contains(df, m):
    """列表查找：这一格列表里**是否包含**某个值 / 关键词（可正则），可另出一列写清命中了哪些。

    典型用法：「客户用过的产品」列表里是否含「云」→ 打标记，再按标记分组统计（比手写条件稳）。
    """
    col = str(m.get("col") or "").strip()
    if not col:
        raise ValueError("请选择要查的「列表列」")
    if col not in df.columns:
        raise ValueError(f"表里没有列「{col}」")
    kw = str(m.get("kw") or "").strip()
    if not kw:
        raise ValueError("请填要查找的关键词（多个用逗号分隔，命中任意一个即算包含）")
    is_re = bool(m.get("regex"))
    out_name = str(m.get("out") or "").strip() or (col + "_是否包含")
    hit_name = str(m.get("hit_out") or "").strip()
    keys = [k.strip() for k in re.split(r"[,，]", kw) if k.strip()] or [kw]
    if is_re:
        try:
            for k in keys:
                re.compile(k)
        except re.error as e:
            raise ValueError("正则写法有问题（%s）—— 检查括号/方括号是否配对，或关掉「按正则匹配」" % e)
    sep = str(m.get("sep") or "")
    _num = re.compile(r"\d+")

    def _kw_in(k, t):
        if not k:
            return False
        if _num.fullmatch(k):                    # 纯数字（如 12301）加词边界，避免 123 命中 1230
            return re.search(r"(?<!\d)" + re.escape(k) + r"(?!\d)", t) is not None
        return k in t

    def _hit(v):
        got = []
        for it in [str(x) for x in _as_list(v, sep)]:
            for k in keys:
                ok = (re.search(k, it) is not None) if is_re else _kw_in(k, it)
                if ok:
                    got.append(it)
                    break
        return got

    r = df.copy()
    hits = [_hit(v) for v in r[col]]
    r[out_name] = [len(h) > 0 for h in hits]
    if hit_name:
        r[hit_name] = [("、".join(h) if h else "") for h in hits]
    return r


def apply_methods(df, methods, ref_frames=None, cancel=None):
    """按顺序对表依次套用方法（pandas 常用集）：
    rename 改名 / add 新增列 / drop 删列 / select 取列 / filter 筛选（可视化条件或表达式）/
    dedupe 去重 / dropna 剔空 / replace 替换 / match_ref 匹配另一表 / regex_extract 正则提取 /
    sort 排序 / fillna 填充 / astype 类型 / round 舍入 / groupby 分组 / pivot 透视。
    ref_frames：match_ref 需要的『参考表』字典（本表之外的所有表），None 时该法报请先提供参考表。
    cancel：可选的取消回调（返回 True 表示用户要求停止），每处理一个方法前检查一次。"""
    if not methods:
        return ensure_rowid(df)
    df = df.copy()
    df = ensure_rowid(df)
    for m in methods or []:
        _check_cancel(cancel)
        t = (m or {}).get("type")
        if t == "rename":
            df = _apply_edit(df, {"action": "rename", "col": m.get("col"), "to": m.get("to")})
        elif t == "add":
            df = _apply_edit(df, {"action": "add", "col": m.get("name"), "expr": m.get("expr")})
        elif t == "drop":
            col = m.get("col")
            if col and col in df.columns:
                df = df.drop(columns=[col])
        elif t == "select":
            df = _do_select(df, m)
        elif t == "filter":
            df = _do_filter(df, m)
        elif t == "dedupe":
            df = _do_dedupe(df, m)
        elif t == "dropna":
            df = _do_dropna(df, m)
        elif t == "replace":
            df = _do_replace(df, m)
        elif t == "match_ref":
            df = _do_match_ref(df, m, ref_frames)
        elif t == "fuzzy_match":  # IT-196：模糊匹配另一表（近似关联）
            df = _do_fuzzy_match(df, m, ref_frames)
        elif t == "date_format":  # IT-196：日期格式化（日期→指定格式文本）
            df = _do_date_format(df, m)
        elif t == "hstack":  # IT-199：横向拼接（两表按行号左右拼，不按键）
            df = _do_hstack(df, m, ref_frames)
        elif t == "mapping":
            df = _do_mapping(df, m, ref_frames)
        elif t == "format":
            df = _do_format(df, m)
        elif t in ("py_script", "py_node"):   # py_node=前端方法库统一名（v551 合并），py_script=旧名，等价兼容
            df = _do_py_script(df, m)
        elif t == "regex_extract":
            df = _do_regex_extract(df, m)
        elif t == "sort":
            df = _do_sort(df, m)
        elif t == "custom_sort":
            df = _do_custom_sort(df, m)
        elif t == "fillna":
            df = _do_fillna(df, m)
        elif t == "astype":
            df = _do_astype(df, m)
        elif t == "round":
            df = _do_round(df, m)
        elif t == "groupby":
            df = _do_groupby(df, m)
        elif t == "pivot":
            df = _do_pivot(df, m)
        elif t == "row_to_columns":  # Row to Column Names：用某行的值当新表头
            df = _do_row_to_columns(df, m)
        elif t == "sumifs":  # IT-094：条件汇总（SUMIFS/COUNTIFS）
            df = _do_sumifs(df, m, ref_frames)
        elif t == "concat_tables":  # IT-094：纵向拼接多表
            df = _do_concat_tables(df, m, ref_frames)
        elif t == "diff_tables":  # IT-153：表 diff 对比（新增/删除/修改）
            df = _do_diff_tables(df, m, ref_frames)
        elif t == "loop":  # IT-022：KNIME 式循环（计数/组 + 行堆叠合并 + 流变量 @var）
            df = _do_loop(df, m, ref_frames, cancel)
        elif t == "breakpoint":  # IT-155：断点 / 截断观测点（物化中间表快照，透传数据）
            df = _do_breakpoint(df, m)
        # ── 新增方法（v0.3.24）──
        elif t == "reorder":
            order = m.get("cols") or []
            if order:
                rest = [c for c in df.columns if c not in order]
                df = df[order + rest]
        elif t == "transpose":
            df = df.T.reset_index()
            df.columns = [str(c) for c in df.columns]
        elif t == "regex_replace":
            col = m.get("col"); pat = m.get("pattern"); repl = m.get("repl") or ""
            nc = m.get("name")
            if col and col in df.columns and pat:
                s = df[col].astype(str).str.replace(pat, repl, regex=True)
                df[nc or col] = s
        elif t == "trim":
            cols = m.get("cols") or list(df.columns)
            for c in cols:
                if c in df.columns and df[c].dtype == "object":
                    df[c] = df[c].astype(str).str.strip()
        elif t == "case_convert":
            col = m.get("col"); mode = m.get("mode") or "lower"
            if col and col in df.columns:
                s = df[col].astype(str)
                df[col] = s.str.lower() if mode == "lower" else (s.str.upper() if mode == "upper" else s.str.title())
        elif t == "string_pad":
            col = m.get("col"); w = int(m.get("width") or 1); side = m.get("side") or "left"; fc = m.get("fillchar") or "0"
            if col and col in df.columns:
                df[col] = df[col].astype(str).str.pad(w, side=side, fillchar=fc)
        elif t == "concat_cols":
            cols = m.get("cols") or []; sep = m.get("sep") or ""; nc = m.get("name") or "拼接"
            if cols:
                df[nc] = df[cols].astype(str).agg(sep.join, axis=1)
        elif t == "query":
            expr = m.get("expr")
            if expr:
                df = df.query(expr).reset_index(drop=True)
        elif t == "slice_rows":
            start = int(m.get("start") or 0); end = m.get("end"); step = m.get("step")
            df = df.iloc[slice(start, end, step)].reset_index(drop=True)
        elif t == "top_n":
            col = m.get("col"); n = int(m.get("n") or 5); direction = m.get("direction") or "largest"
            if col and col in df.columns:
                df = df.nlargest(n, col) if direction != "smallest" else df.nsmallest(n, col)
                df = df.reset_index(drop=True)
        elif t == "math_formula":
            nc = m.get("name"); expr = m.get("expr")
            if nc and expr:
                df[nc] = df.eval(expr) if "=" not in expr else df.eval(expr)
        elif t == "quantile_cut":
            col = m.get("col"); q = m.get("q") or [0, .25, .5, .75, 1]; labels = m.get("labels"); nc = m.get("name") or col
            if col and col in df.columns:
                df[nc] = pd.qcut(df[col], q=q, labels=labels, duplicates="drop")
        elif t == "range_cut":
            col = m.get("col"); bins = m.get("bins") or [-1e9, 0, 1e9]; labels = m.get("labels"); nc = m.get("name") or col
            if col and col in df.columns:
                df[nc] = pd.cut(df[col], bins=bins, labels=labels)
        elif t == "cumulative":
            # IT-143：分组累计 + 滚动累加。window 填 N → 滚动窗口累加；by 分组列 → 按维度分组累计
            col = m.get("col"); func = m.get("func") or "cumsum"; nc = m.get("name") or f"{func}_{col}"
            if col and col in df.columns:
                # 聚合值列先转数值（剪贴板/文本导入的数字常为 object 字符串，直接 cumsum/rolling 会报 object dtype 错）
                s = df[col]
                if s.dtype == "object":
                    num_s = pd.to_numeric(s, errors="coerce")
                    if num_s.notna().mean() >= 0.9:
                        df[col] = num_s
                    s = df[col]
                by = m.get("by")
                bys = []
                if isinstance(by, str):
                    bys = [c.strip() for c in by.split(",") if c.strip() in df.columns]
                elif by:
                    bys = [c for c in by if c in df.columns]
                wv = m.get("window")
                w = int(wv) if str(wv).strip().isdigit() and int(wv) > 0 else 0
                def _roll_fn(f):  # 滚动窗口没有 cumprod，退化为求和
                    return f if f in ("sum", "max", "min", "mean") else "sum"
                if bys:
                    g = df.groupby(bys, sort=False, observed=True)[col]
                    if w:
                        df[nc] = g.transform(lambda s: getattr(s.rolling(w, min_periods=1), _roll_fn(func))())
                    else:
                        fn = getattr(g, func, None)
                        df[nc] = fn() if fn is not None else g.transform(lambda s: s.cumsum())
                elif w:
                    r = df[col].rolling(w, min_periods=1)
                    df[nc] = getattr(r, _roll_fn(func))()
                else:
                    fn = getattr(df[col], func, None)
                    if fn: df[nc] = fn()
        elif t == "rolling":
            # IT-152：滚动聚合增强 —— window+func+by 分组+order 排序列
            col = m.get("col"); w = int(m.get("window") or 3); func = m.get("func") or "mean"; nc = m.get("name")
            bys = [c for c in (m.get("by") or []) if c in df.columns] if m.get("by") else []
            order = m.get("order") or ""
            if not nc:
                nc = f"{col}_滚动{func}" if func != "mean" else f"{col}_滚动均值"
            if col in df.columns:
                src = pd.to_numeric(df[col], errors="coerce")
                def _win(s, f=func, win=w):
                    r_ = s.rolling(win, min_periods=1)
                    return getattr(r_, f)() if hasattr(r_, f) else r_.apply(getattr(np, f, np.mean))
                if bys:
                    # 🔧 修组内滚动：原来写的是 groupby().rolling().apply(_win) —— 外层 apply
                    #    要求回调返回单个数，而 _win 返回一整列（双层滚动），运行必抛
                    #    TypeError: cannot convert the series to <class 'float'>。
                    #    改为 transform(_win)：_win 在每组 Series 上做**单层**滚动，
                    #    返回与组等长的列，transform 负责对齐回原行序（与上面 cumulative
                    #    分支的组内套路一致）。
                    df2 = df.copy()
                    df2["__src"] = src
                    key = df2[bys].astype(str).agg("|".join, axis=1)
                    if order and order in df.columns:
                        df2 = df2.assign(__key=key.values).sort_values(["__key", order], kind="mergesort")
                        df2[nc] = df2.groupby("__key", sort=False)["__src"].transform(_win)
                        df2 = df2.sort_index()
                        df[nc] = df2[nc].values
                    else:
                        df[nc] = df2.groupby(key, sort=False)["__src"].transform(_win).values
                else:
                    if order and order in df.columns:
                        df2 = df.copy()
                        df2["__src"] = src
                        df2 = df2.sort_values(order, kind="mergesort")
                        df2[nc] = df2["__src"].rolling(w, min_periods=1).apply(_win)
                        df2 = df2.sort_index()
                        df[nc] = df2[nc].values
                    else:
                        df[nc] = _win(src)
        elif t == "to_datetime":
            col = m.get("col"); fmt = m.get("format"); nc = m.get("name") or col
            if col and col in df.columns:
                df[nc] = pd.to_datetime(df[col], format=fmt, errors="coerce")
        elif t == "date_component":
            col = m.get("col"); comp = m.get("comp") or "year"; nc = m.get("name") or f"{comp}_{col}"
            if col and col in df.columns:
                dt = pd.to_datetime(df[col], errors="coerce")
                df[nc] = getattr(dt.dt, comp, None) if hasattr(dt.dt, comp) else None
        elif t == "date_diff":
            cs = m.get("col_start"); ce = m.get("col_end"); unit = m.get("unit") or "D"; nc = m.get("name") or f"diff_{cs}_{ce}"
            if cs and ce and cs in df.columns and ce in df.columns:
                ds = pd.to_datetime(df[cs], errors="coerce"); de = pd.to_datetime(df[ce], errors="coerce")
                delta = (de - ds)
                if unit == "D": df[nc] = delta.dt.days
                elif unit == "h": df[nc] = (delta.dt.total_seconds() / 3600).round(0)
                elif unit == "M": df[nc] = (delta.dt.days / 30.44).round(1)
        elif t == "date_between":
            col = m.get("col"); start = m.get("start"); end = m.get("end")
            if col and col in df.columns and start and end:
                dt = pd.to_datetime(df[col], errors="coerce")
                df = df[dt.between(start, end)].reset_index(drop=True)
        elif t == "melt":
            id_vars = m.get("id_vars") or []; value_vars = m.get("value_vars") or []
            vn = m.get("var_name") or "变量"; vln = m.get("value_name") or "值"
            df = df.melt(id_vars=id_vars, value_vars=value_vars or None, var_name=vn, value_name=vln)
        elif t == "crosstab":
            idx = m.get("index"); col = m.get("columns"); vals = m.get("values"); agg = m.get("agg") or "size"
            margins = m.get("margins", True); mn = m.get("margins_name") or "总计"
            if isinstance(vals, (list, tuple)):   # IT-236：前端区域模型是数组，取第一个；兼容旧单值
                vals = vals[0] if vals else None
            if isinstance(idx, (list, tuple)):
                idx = idx[0] if idx else None
            if isinstance(col, (list, tuple)):
                col = col[0] if col else None
            fl = m.get("filters")
            if fl:
                df, _n = _apply_filters(df, fl)   # IT-236：与 pivot 一致——筛选器先筛行再交叉
            if idx and col:
                kw = {"margins": margins, "margins_name": mn}
                if vals and vals in df.columns:
                    kw["values"] = df[vals]; kw["aggfunc"] = agg
                ct = pd.crosstab(df[idx], df[col], **kw)
                df = ct.reset_index()
        elif t == "rule_engine":
            # IT-276：改用 KNIME 原版语义（有序规则 / 第一条命中 / 无命中给缺失值）
            df = _do_rule_engine(df, m)
        elif t == "string_manipulation":
            df = _do_string_manipulation(df, m)
        elif t == "string_multi":
            df = _do_string_multi(df, m)
        elif t == "column_expressions":
            df = _do_column_expressions(df, m)
        elif t == "add_constant":
            nc = m.get("name") or "常量"; val = m.get("value")
            df[nc] = val
        elif t == "shift":
            # IT-143：direction=up 上移(前移)，down 下移(滞后)；兼容旧 periods 正负写法
            col = m.get("col"); p = int(m.get("periods") or 1); nc = m.get("name") or f"shift_{col}"
            if m.get("direction") == "up":
                p = -abs(p)
            elif p < 0:  # 旧写法负值=前移
                p = p
            if col and col in df.columns:
                df[nc] = df[col].shift(p)
        elif t == "one_to_many":
            # IT-143：一行转多行。explode=按分隔符拆多行；repeat=复制行(固定次数或按列值)
            mode = m.get("mode") or "explode"; col = m.get("col"); rn = m.get("row_no") or ""
            if mode == "explode":
                if col and col in df.columns:
                    sep = m.get("sep"); sep = "," if sep is None or sep == "" else str(sep)
                    df[col] = df[col].astype("object").fillna("").astype(str).str.split(sep)
                    out = df.explode(col)  # 保留 index，便于生成组内行号
                    if rn:
                        out.insert(0, rn, out.groupby(level=0).cumcount() + 1)
                    df = out.reset_index(drop=True)
            else:
                n = int(m.get("n") or 2)
                cnt = None
                if col and col in df.columns:
                    cnt = pd.to_numeric(df[col], errors="coerce").fillna(1).clip(lower=1).astype(int)
                if cnt is not None:
                    ridx = df.index.repeat(cnt.to_numpy())
                    out = df.loc[ridx].reset_index(drop=True)
                    if rn:
                        s = pd.Series(ridx).reset_index(drop=True)
                        out.insert(0, rn, s.groupby(s).cumcount() + 1)
                else:
                    out = pd.concat([df] * n, ignore_index=True) if n > 0 else df.iloc[0:0].reset_index(drop=True)
                    if rn:
                        out.insert(0, rn, list(range(1, n + 1)) * len(df))
                df = out
        elif t == "regex_filter":
            # IT-143：正则筛行（编译缓存提速）。keep=match 保留匹配行 / not_match 保留不匹配行
            col = m.get("col"); pattern = m.get("pattern"); keep = m.get("keep") or "match"
            ig = bool(m.get("ignorecase"))
            if col and col in df.columns and pattern:
                pat = _get_regex(pattern, ig)
                mask = df[col].astype(str).str.contains(pat, na=False)
                df = df[mask if keep == "match" else ~mask].reset_index(drop=True)
        elif t == "prev_diff":
            # IT-144：同比/环比计算
            df = _do_prev_diff(df, m)
        elif t == "row_number":
            # IT-144：分组内行序号
            df = _do_row_number(df, m)
        elif t == "restore_order":
            # IT-183：按 RowID 还原原始行序（排序/筛选后找回源顺序）
            if ROWID in df.columns:
                df = df.sort_values(ROWID, kind="mergesort").reset_index(drop=True)
        elif t == "pick_rowid":
            # IT-183：按 RowID 定位取指定行（整数逗号列表）
            col = m.get("col") or ROWID
            vals = [int(x) for x in str(m.get("values") or "").split(",") if str(x).strip()]
            if vals and col in df.columns:
                key = pd.to_numeric(df[col], errors="coerce")
                df = df[key.isin(vals)].reset_index(drop=True)
        elif t == "clean_text":
            # IT-144：文本多效清洗
            df = _do_clean_text(df, m)
        elif t == "fuzzy_dedup":
            # IT-151：模糊去重（近似重复行检测）
            df = _do_fuzzy_dedup(df, m)
        elif t == "mask":
            # IT-151：敏感数据脱敏（手机号/身份证/邮箱/姓名/整段打码）
            df = _do_mask(df, m)
        elif t == "dq_report":
            # IT-151：数据质量体检（逐列统计报告）
            df = _do_dq_report(df, m)
        elif t == "share":
            # IT-152：组内占比 / 帕累托累计占比 / 组内名次
            df = _do_share(df, m)
        elif t == "anomaly":
            # IT-153：异常检测（z-score / IQR 离群点标记）
            df = _do_anomaly(df, m)
        elif t == "stack_unstack":
            direction = m.get("direction") or "stack"; level = int(m.get("level") or 0)
            if direction == "stack":
                df = df.stack(level=level, future_stack=True).reset_index()
            else:
                df = df.unstack(level=level).reset_index()
            df.columns = [str(c) for c in df.columns]
        # ── 集成 pandas×KNIME 新增方法（v0.3.30）──
        elif t == "set_index":
            c = m.get("col")
            if c and c in df.columns:
                df = df.set_index(c)
        elif t == "reset_index":
            df = df.reset_index()
        elif t == "head":
            df = df.head(int(m.get("n") or 5))
        elif t == "tail":
            df = df.tail(int(m.get("n") or 5))
        elif t in ("regex_split", "split_to_columns"):
            c = m.get("col"); sep = m.get("sep") or ","; names = m.get("names")
            if c and c in df.columns and sep:
                parts = df[c].astype(str).str.split(sep, expand=True, n=-1)
                base = names or ""
                nl = [s.strip() for s in base.split(",") if s.strip()]
                if nl:
                    full = nl + [f"{c}{i}" for i in range(len(nl), parts.shape[1])]
                    parts.columns = full[:parts.shape[1]]
                df = pd.concat([df, parts], axis=1)
        elif t == "string_to_number":
            c = m.get("col"); dt = m.get("dtype") or "float"
            if c and c in df.columns:
                s = pd.to_numeric(df[c], errors="coerce")
                df[c] = s.astype("Int64") if dt == "int" else s.astype(float)
        elif t == "auto_cast":  # IT-141：KNIME Auto Type Cast 自动类型转换
            df = _do_auto_cast(df, m)
        elif t == "filter_by_values":
            c = m.get("col"); mode = m.get("mode") or "in"
            vals = [v.strip() for v in (m.get("values") or "").split(",") if v.strip()]
            if c and c in df.columns and vals:
                mask = df[c].astype(str).isin(vals)
                df = df[mask if mode != "not_in" else ~mask].reset_index(drop=True)
        elif t == "shuffle":
            df = df.sample(frac=1, random_state=42).reset_index(drop=True) if len(df) else df
        elif t == "sample":
            smode = m.get("smode") or "n"; seed = 42 if m.get("seed") else None
            try:
                df = df.sample(n=int(m.get("n") or 100), random_state=seed) if smode == "n" \
                     else df.sample(frac=float(m.get("n") or 0.1), random_state=seed)
            except ValueError:
                pass
            df = df.reset_index(drop=True)
        elif t == "group_concat":
            by = m.get("by"); c = m.get("col"); sep = m.get("sep") or "、"; out = m.get("out") or "text"; nc = m.get("name") or "拼接结果"
            if by and c and by in df.columns and c in df.columns:
                def _cat(grp):
                    items = grp.astype(str).tolist()
                    if out == "count":
                        return str(len(items))
                    seen, outl = [], []
                    for v in items:
                        if v not in seen:
                            seen.append(v); outl.append((v, items.count(v)))
                    if out == "both":
                        return sep.join(a if b == 1 else f"{a}（{b}）" for a, b in outl)
                    return sep.join(a for a, _ in outl)
                g = df.groupby(by).agg({c: _cat})
                g = g.rename(columns={c: nc}).reset_index()
                df = g
        elif t == "group_count":
            by = m.get("by"); what = m.get("what") or "rows"; nc = m.get("name") or "计数"
            if by and by in df.columns:
                g = df.groupby(by).size().reset_index(name=nc) if what == "rows" \
                    else df.groupby(by).nunique().iloc[:, 0].reset_index(name=nc)
                df = g
        elif t == "make_date":   # IT-245：年/月/日 → 日期列
            df = _do_make_date(df, m)
        elif t == "date_add":    # IT-289：日期 ± N 天/周/月/年（仍是日期型）
            df = _do_date_add(df, m)
        elif t == "date_trunc":  # IT-289：日期归整到 日/周/月/季/年 起点（仍是日期型）
            df = _do_date_trunc(df, m)
        elif t == "top_n_group":  # IT-245：组内前N（每组 Top N 行）
            df = _do_top_n_group(df, m)
        elif t == "normalize":   # IT-245：归一化 / 标准化
            df = _do_normalize(df, m)
        elif t == "cross_join":  # IT-245：笛卡尔积（两表全组合）
            df = _do_cross_join(df, m, ref_frames)
        elif t == "ungroup_list":
            df = _do_ungroup_list(df, m)
        elif t == "list_ops":
            df = _do_list_ops(df, m)
        elif t == "list_contains":
            df = _do_list_contains(df, m)
        elif t == "derive":
            # 派生方法：套用工具库脚本里的派生口径（选 dsrc 表，缺省当前节点表）
            df = _do_pd_derive(df, m, ref_frames)
        elif t == "vlookup":
            key = m.get("key"); ref_table = m.get("ref_table") or ""; ref_key = m.get("ref_key") or ""
            sel = [c for c in (m.get("select_cols") or []) if c and c != ref_key]
            prefix = m.get("prefix") or ""
            if key not in df.columns:
                raise ValueError("关联带列需选择本表关联列")
            if not ref_table or ref_table not in (ref_frames or {}):
                raise ValueError("关联带列需选择有效的参考表")
            rdf = ref_frames[ref_table]
            if rdf is None or ref_key not in rdf.columns:
                raise ValueError(f"参考表「{tbl_cn(ref_table)}」中没有关联列「{ref_key}」")
            sel = [c for c in sel if c in rdf.columns]
            if not sel:
                raise ValueError("关联带列需至少选择要从参考表带回的 1 列")
            right = rdf[[ref_key] + sel].copy()
            right[ref_key] = right[ref_key].astype(str)
            right = right.drop(columns=[ref_key]).rename(columns={c: prefix + str(c) for c in sel})
            right["_vlookup_key"] = rdf[ref_key].astype(str)
            df = df.copy()
            df["_vlookup_key"] = df[key].astype(str)
            df = df.merge(right, on="_vlookup_key", how="left").drop(columns=["_vlookup_key"])
            df = df.reset_index(drop=True)
        elif t == "substring":
            col = m.get("col"); mode = m.get("mode") or "left"; name = (m.get("name") or "").strip()
            if col not in df.columns:
                raise ValueError("提取子串需选择源列")
            s = df[col].astype(str)
            L = int(m.get("length") or 0)
            if mode == "left":
                res = s.str[:L]
            elif mode == "right":
                res = s.str[-L:]
            else:
                start = int(m.get("start") or 0)
                res = s.str[start:start + L] if L else s.str[start:]
            df[name or (col + "_子串")] = res
        elif t == "rank":
            col = m.get("col"); name = (m.get("name") or "").strip()
            if col not in df.columns:
                raise ValueError("排名需选择数值列")
            df[(name or (col + "_排名"))] = pd.to_numeric(df[col], errors="coerce").rank(
                ascending=(m.get("order") != "desc"), method=(m.get("ties") or "min"))
        elif t:
            raise ValueError(f"未知方法类型：{t}")
    # IT-183：行保持型方法 RowID 随行保留；新生成行（聚合/透视等）补发全新 RowID
    return ensure_rowid(df)


