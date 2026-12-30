# -*- coding: utf-8 -*-
"""内存 DataFrame 拆分器：把前端/管线里的表按列值或固定行数拆分并落盘。

与旧「拆分工具」的区别：不依赖上传目录 / session，直接对内存中的 DataFrame 操作。
- split_dataframe：单表拆分（支持 按列值 / 按固定行数）
- split_multi      ：多表合并拆分 => 1 个工作簿，按用户所选拆分列取每组 1 个 Sheet
- 输出统一套用轻量样式：宋体9、表头深底白字、冻结首行、自动筛选、自动列宽、隔行底纹
"""
import os
from datetime import datetime
import pandas as pd
import config as _cfg


def _output_base():
    """输出目录每次现取生效值：配置中心改了 OUTPUT_BASE 立即生效，不必重启。
    （旧写法 from config import OUTPUT_BASE 在 import 时绑死默认值，页面改了输出目录不生效。）"""
    try:
        return _cfg.get_effective().get("OUTPUT_BASE") or _cfg.OUTPUT_BASE
    except Exception:
        return _cfg.OUTPUT_BASE


# ────────────────────────── 样式 ──────────────────────────
def _font(size=9, bold=False, color="000000"):
    from openpyxl.styles import Font
    return Font(name="宋体", size=size, bold=bold, color=color)


def _fill(color):
    from openpyxl.styles import PatternFill
    return PatternFill("solid", fgColor=color)


def _border():
    from openpyxl.styles import Border, Side
    thin = Side(style="thin", color="D8DCE6")
    return Border(left=thin, right=thin, top=thin, bottom=thin)


def style_workbook(xlsx_path, sheet_names=None, freeze="A2", max_body_rows=20000):
    """用 openpyxl 对已生成的 xlsx 补样式（宋体9、表头、列宽、筛选、隔行底纹）。
    超过 max_body_rows 的超大表跳过逐格底纹/边框（openpyxl 逐格操作对十几万行极慢，
    只保留表头/冻结/筛选/列宽），保证出表速度。"""
    from openpyxl import load_workbook
    wb = load_workbook(xlsx_path)
    for ws in wb.worksheets:
        if sheet_names is not None and ws.title not in sheet_names:
            continue
        if ws.max_row < 1:
            continue
        big = ws.max_row > max_body_rows
        # 表头（仅第 1 行，量小总是处理）
        for cell in ws[1]:
            cell.font = _font(size=9, bold=True, color="FFFFFF")
            cell.fill = _fill("3E5BB8")
            cell.border = _border()
            cell.alignment = __import__("openpyxl.styles", fromlist=["Alignment"]).Alignment(horizontal="center", vertical="center")
        # 数据区 + 隔行底纹 + 边框（仅非超大表，避免 openpyxl 逐格处理海量单元格）
        if not big:
            for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
                for cell in row:
                    cell.font = _font(size=9)
                    cell.border = _border()
                    if cell.row % 2 == 0:
                        cell.fill = _fill("F2F5FC")
        # 自动筛选 + 冻结
        ws.auto_filter.ref = ws.dimensions
        ws.freeze_panes = freeze or "A2"
        # 列宽：采样前 200 行 + 表头（避免对整表逐格求长度）
        n = min(ws.max_row, 200)
        rows = list(ws.iter_rows(min_row=1, max_row=n))
        if rows:
            for c in range(len(rows[0])):
                vals = [r[c].value for r in rows if r[c].value is not None]
                length = min(42, (max(len(str(v)) for v in vals) if vals else 0) + 2)
                ws.column_dimensions[rows[0][c].column_letter].width = max(length, 8)
    wb.save(xlsx_path)


def _safe_name(s):
    for ch in ['/', '\\', ':', '*', '?', '"', '<', '>', '|']:
        s = s.replace(ch, '_')
    return (s or '空').strip()[:31]


def _group_key(s):
    s = _safe_name(s)
    return s if s else "空"


# ────────────────────────── 单表拆分 ──────────────────────────
def split_dataframe(df, split_column=None, output_dir=None, mode="by_column",
                    rows_per_file=None, file_suffix="", bundle=True, header_rows=0):
    output_dir = output_dir or os.path.join(_output_base(), "拆分", datetime.now().strftime("拆分_%Y%m%d_%H%M%S"))
    os.makedirs(output_dir, exist_ok=True)
    df0 = df.copy()
    if df0.index.name and df0.index.name not in df0.columns and split_column == df0.index.name:
        df0 = df0.reset_index()
    results = []

    def _write(sheetmap):
        # sheetmap: dict[sheetname -> DataFrame]
        out_name = f"拆分结果_{datetime.now().strftime('%H%M%S')}.xlsx"
        out_path = os.path.join(output_dir, out_name)
        with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
            for name, sub in sheetmap.items():
                sub.to_excel(writer, index=False, sheet_name=name)
        style_workbook(out_path, list(sheetmap.keys()))
        return out_name, out_path

    if mode == "by_rows":
        rows_per_file = int(rows_per_file or 1000)
        chunks = {}
        n = len(df0)
        for i in range(0, -(-n // rows_per_file)):
            lo, hi = i * rows_per_file, min((i + 1) * rows_per_file, n)
            chunks[_safe_name(f"rows_{lo+1}-{hi}")] = df0.iloc[lo:hi]
        fname, _ = _write(chunks)
        return [{"filename": fname, "group_value": "（连续）", "row_count": len(df0), "output_dir": output_dir}], output_dir

    # by_column：无论 bundle 与否都先成一个分sheet工作簿；bundle=False 时再拆成单文件
    if split_column not in df0.columns:
        raise ValueError(f"找不到拆分列: {split_column}（可选: {list(df0.columns)[:20]}…）")
    chunks = {}
    for val, sub in df0.groupby(df0[split_column], dropna=False):
        chunks[_group_key(str(val))] = sub.reset_index(drop=True)

    if bundle:
        fname, _ = _write(chunks)
        return [{"filename": fname, "group_value": "（合并为一个工作簿）",
                 "row_count": len(df0), "output_dir": output_dir}], output_dir
    else:
        meta = []
        for name, sub in chunks.items():
            f = f"{name}{file_suffix}.xlsx"
            with pd.ExcelWriter(os.path.join(output_dir, f), engine="openpyxl") as w:
                sub.to_excel(w, index=False, sheet_name="Sheet1")
            style_workbook(os.path.join(output_dir, f), ["Sheet1"])
            meta.append({"filename": f, "group_value": name, "row_count": len(sub), "output_dir": output_dir})
        return meta, output_dir


# ────────────────────────── 多表合并拆分 ──────────────────────────
def _split_ok_tables(tables, split_column):
    """返回 (ok: dict[名->df], skipped: list)。只保留含拆分列（列或索引名）的表。"""
    ok, skipped = {}, []
    for name, df in tables.items():
        if df is None:
            continue
        if split_column in df.columns or df.index.name == split_column:
            ok[name] = df
        else:
            skipped.append(name)
    if not ok:
        raise ValueError(f"没有任何表包含拆分列「{split_column}」")
    if skipped:
        print(f"⚠️ 跳过不含拆分列的表: {', '.join(skipped)}")
    return ok, skipped


def _table_values(df, split_column):
    if split_column in df.columns:
        return df[split_column]
    return df.index


def common_columns(tables):
    """tables: dict[名 -> DataFrame] → 全部表共有的列名（顺序按第一张表）。"""
    cols = [list(df.columns) for df in tables.values() if df is not None and len(df.columns)]
    if not cols:
        return []
    common = list(cols[0])
    for c in cols[1:]:
        common = [x for x in common if x in c]
    return common


def group_values(tables, split_column, top=500):
    """返回 split_column 在所选表中的去重值及跨表行数（降序），用于「加载拆分值」。"""
    from collections import Counter
    cnt = Counter()
    for df in tables.values():
        if df is None or split_column not in df.columns:
            continue
        for v in df[split_column].astype(str).dropna():
            cnt[v] += 1
    return [{"value": k, "rows": v} for k, v in cnt.most_common(top)]


def split_multi_files(tables, split_column, values=None, output_dir=None,
                      file_suffix="", as_source_col=True):
    """多表按列分组拆分 → 每个分组值一个 .xlsx，文件内各源表各占一个 Sheet。
    每个 Sheet 为该源表命中该值的行，并加「来源_表」列；values 为空则全部分组。
    """
    output_dir = output_dir or os.path.join(_output_base(), "拆分", datetime.now().strftime("拆分_%Y%m%d_%H%M%S"))
    os.makedirs(output_dir, exist_ok=True)
    ok, _ = _split_ok_tables(tables, split_column)
    if values:
        targets = [str(v) for v in values]
    else:
        seen = set()
        for df in ok.values():
            seen.update(str(v) for v in _table_values(df, split_column).dropna().unique())
        targets = sorted(seen)
    results, used = [], {}
    for val in targets:
        sheetmap = {}
        total = 0
        for name, df in ok.items():
            sub = df[_table_values(df, split_column).astype(str) == val]
            if sub.empty:
                continue
            s = sub.copy()
            if as_source_col:
                s.insert(0, "来源_表", name)
            sheetmap[_safe_name(name)] = s
            total += len(sub)
        if not sheetmap:
            continue
        base = _safe_name(val) or "空"
        n = used.get(base, 0)
        used[base] = n + 1
        fname = f"{base}{('_'+str(n+1)) if n else ''}{file_suffix}.xlsx"
        fpath = os.path.join(output_dir, fname)
        with pd.ExcelWriter(fpath, engine="openpyxl") as writer:
            for sname, s in sheetmap.items():
                s.to_excel(writer, index=False, sheet_name=sname)
        style_workbook(fpath, list(sheetmap.keys()))
        results.append({"filename": fname, "group_value": val, "row_count": total,
                        "sheet_count": len(sheetmap), "sheet_names": list(sheetmap.keys()),
                        "output_dir": output_dir})
    if not results:
        raise ValueError("没有匹配到任何拆分数据（请检查拆分列与所选值）")
    return results, output_dir


def split_multi(tables, split_column, output_dir=None, as_source_col=True,
                values=None, file_suffix=""):
    """tables: dict[来源名 -> DataFrame]。选 N 张表，按 split_column 分组，
    每组 1 个 Sheet；每个 Sheet 内把各表命中该组的行堆叠，加「来源_表」列。
    拆分列必须在每个表里都存在，缺列的源表会被跳过并提示。
    """
    output_dir = output_dir or os.path.join(_output_base(), "拆分", datetime.now().strftime("多表拆分_%Y%m%d_%H%M%S"))
    os.makedirs(output_dir, exist_ok=True)
    ok, _ = _split_ok_tables(tables, split_column)

    target_names = set()
    for df in ok.values():
        target_names.update(str(v) for v in _table_values(df, split_column).dropna().unique())
    if values:
        target_names = {str(v) for v in values}.intersection(target_names)

    sheetmap = {}
    for val in target_names:
        parts = []
        for name, df in ok.items():
            sub = df[_table_values(df, split_column).astype(str) == val]
            if sub.empty:
                continue
            s = sub.copy()
            if as_source_col:
                s.insert(0, "来源_表", name)
            parts.append(s)
        if parts:
            sheetmap[_group_key(val)] = pd.concat(parts, ignore_index=True)
    if not sheetmap:
        raise ValueError("没有匹配到任何拆分数据（请检查拆分列与所选值）")

    out_name = f"多表拆分_{datetime.now().strftime('%H%M%S')}{file_suffix}.xlsx"
    out_path = os.path.join(output_dir, out_name)
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        for name, sub in sheetmap.items():
            sub.to_excel(writer, index=False, sheet_name=name)
    style_workbook(out_path, list(sheetmap.keys()))
    return [{"filename": out_name, "group_value": "（N 表合并·按 拆分组 Sheet）",
             "row_count": sum(len(x) for x in sheetmap.values()),
             "output_dir": output_dir, "sheets": len(sheetmap)}], output_dir


# ────────────────────────── 固定行数拆分 ──────────────────────────
def split_fixed_rows(tables, rows_per_file, output_dir=None, file_suffix=""):
    """多表固定行数拆分：每张表按 rows_per_file 切段，每段一个文件。
    文件名：第001段_数据第1-200行_表名[suffix].xlsx
    """
    rows_per_file = int(rows_per_file or 1000)
    if rows_per_file <= 0:
        raise ValueError("每个文件的数据行数必须大于 0")
    output_dir = output_dir or os.path.join(_output_base(), "拆分", datetime.now().strftime("固定行数拆分_%Y%m%d_%H%M%S"))
    os.makedirs(output_dir, exist_ok=True)
    results = []
    for tname, df in tables.items():
        if df is None or df.empty:
            continue
        n = len(df)
        segs = -(-n // rows_per_file)
        for i in range(segs):
            lo, hi = i * rows_per_file, min((i + 1) * rows_per_file, n)
            seg = i + 1
            fname = f"第{seg:03d}段_数据第{lo+1}-{hi}行_{_safe_name(tname)}{file_suffix}.xlsx"
            fpath = os.path.join(output_dir, fname)
            with pd.ExcelWriter(fpath, engine="openpyxl") as w:
                df.iloc[lo:hi].to_excel(w, index=False, sheet_name="Sheet1")
            style_workbook(fpath, ["Sheet1"])
            results.append({"filename": fname, "group_value": f"第{seg:03d}段",
                            "row_count": hi - lo, "table": tname, "output_dir": output_dir})
    if not results:
        raise ValueError("所选表都没有可拆分的行数据")
    return results, output_dir


def preview_groups(df, split_column, top=50):
    if split_column not in df.columns and df.index.name != split_column:
        raise ValueError(f"找不到列: {split_column}")
    src = df[split_column] if split_column in df.columns else df.index
    g = src.astype(str).value_counts()
    return [{"value": str(k), "rows": int(v)} for k, v in g.head(top).items()]