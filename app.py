# -*- coding: utf-8 -*-
"""数据整合分析系统 · Web 版。
端点一览（详见前端）：
  GET  /                      页面
  GET  /api/config            生效配置
  POST /api/config            保存配置（备份旧的 + 立即生效）
  POST /api/load              加载 + 派生（全链路第一步）
  GET  /api/state             内存中各表状态
  GET  /api/derive/registry   派生函数清单
  POST /api/derive/run        重算派生
  POST /api/join              拼接 build_result
  POST /api/analyze           分析 build_dept_report
  GET  /api/available         可拆分/输出的候选表
  POST /api/split             按列/按行拆分内存表
  GET  /api/files?dir=...     列出输出目录文件
  GET  /download/<filename>?dir=...  下载输出文件
"""
import os
import shutil
import json
import tempfile
import time
import uuid
import threading
import re
import sys
from datetime import datetime
import traceback

from flask import (Flask, request, jsonify, render_template,
                   send_file, send_from_directory)

import config as cfg
import pipeline as pipe
import scripts_lib as slib
# 注意：不用 `from config import OUTPUT_BASE`（导入时绑定旧值，改配置后失效），统一走 cfg.OUTPUT_BASE

app = Flask(__name__)
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0  # 静态资源禁用缓存，前端改动即时可见（含调试阶段旧版本交叉验证问题）


@app.after_request
def _no_cache(resp):
    """全局禁用缓存：页面/静态资源一律 no-store，避免浏览器展示旧版本。"""
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


def ok(data=None, **kw):
    return jsonify({"ok": True, **(data or {}), **kw})


def fail(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


# Review(v665)：统一异常出口。此前 29 处接口是 fail(f"{e}\n{traceback.format_exc()}", 500)——
#   前端会弹出一长串堆栈，且 traceback 里带服务器绝对路径（/Users/...）等于把本机目录结构暴露出去。
#   现在：业务异常（参数缺失 / 文件解析 / 口径不对）→ 400 + 中文人话；意外异常 → 500 只给摘要，traceback 只进服务端日志。
_BIZ_HINT = ("缺少", "不存在", "没有", "无法", "请先", "不支持", "参数", "未找到",
             "不能", "无效", "请选择", "超出")

def fail_ex(e, default=500, hint=""):
    msg = (str(e) or "").strip() or e.__class__.__name__
    biz = isinstance(e, (ValueError, KeyError, IndexError, TypeError,
                         FileNotFoundError, PermissionError, AttributeError))
    if not biz:
        for kw in _BIZ_HINT:
            if kw in msg:
                biz = True
                break
    if biz:
        return fail(msg, 400)
    try:
        app.logger.error("接口异常：%s\n%s", msg, traceback.format_exc())
    except Exception:
        pass
    return fail("服务器内部错误：" + msg + (("（%s）" % hint) if hint else ""), default)


@app.get("/")
def index():
    return render_template("index.html")


# ───────────────────────── 配置中心 ─────────────────────────
def _income_payload():
    """IT-340：收入表「实际用的月份 + 读的那份文件」（给界面只读展示）。

    月份不再是用户手填的：从收入表登记的文件名里认（26 年取最新月；25 年取与 26 年**同期同月**，
    保证同比口径）。认不出来会带回退值 + 说明，界面上照原样显示即可。
    """
    out = {}
    for yy in ("26", "25"):
        item = {"month": "", "note": "", "file": "", "on": False}
        try:
            m, note = cfg.income_month(yy)
            item["month"], item["note"] = m, note
            f = cfg.income_file(yy)
            if f is not None:
                item["file"] = os.path.basename(str(f))
                item["on"] = True
        except Exception as e:
            item["note"] = "识别失败：{}".format(e)
        out[yy] = item
    return out


def _config_payload():
    """读取有效配置 + 名称映射，GET/POST 统一返回结构（前端保存后会据此重渲染）。"""
    eff = cfg.get_effective()
    names_data = dict(cfg.DATA_TABLE_NAMES)
    for _k, _v in eff.get("TABLE_NAME_OVERRIDES", {}).items():   # 配置中心自定义变量名并入，前端 cn() 全局生效
        names_data[_k] = _v
    categories = dict(eff.get("CATEGORIES", {}))
    user_sources = eff.get("USER_SOURCES", []) or []
    for s in user_sources:   # 自定义原始表：中文名与归类并入映射，让加载/整合/拆分一致可用
        names_data.setdefault(s["data_key"], s["name"])
        if s["category"] and s["data_key"] not in categories:
            categories[s["data_key"]] = s["category"]
    # 拜访处理默认文件是否存在（前端据此提示「文件不存在」，避免来源下拉空挂文件名）
    vc = eff.get("VISIT_CONFIG", {})
    vdir = (vc.get("input_dir") or "input/拜访处理").strip()
    if not os.path.isabs(vdir):
        vdir = os.path.join(str(cfg.PROJECT_DIR), vdir)
    vfile = vc.get("visit_file") or "拜访计划信息7.1-8.25.xlsx"
    tfile = vc.get("target_file") or "139四类清单.xlsx"
    vpath, tpath = os.path.join(vdir, vfile), os.path.join(vdir, tfile)
    return {
        "config": {
            "BASE_PATH":     eff["BASE_PATH"],
            "OUTPUT_BASE":   eff["OUTPUT_BASE"],
            "DATE_CONFIG":   eff["DATE_CONFIG"],
            "FILE_CONFIG":   eff["FILE_CONFIG"],
            "FILE_RESOLVED": eff["FILE_RESOLVED"],
            "DEPT_ORDER":    eff["DEPT_ORDER"],
            "DEPT_MAPPING":  eff.get("DEPT_MAPPING", {}),
            "DEPT_MAPPING_TARGETS": eff.get("DEPT_MAPPING_TARGETS", []),
            "SALES_DEPT":    eff.get("SALES_DEPT", list(cfg.SALES_DEPT)),
            "SORT_LISTS":    eff.get("SORT_LISTS", {}),
            "TABLE_READ":    eff.get("TABLE_READ", {}),
            "TABLE_CATEGORY": eff["TABLE_CATEGORY"],
            "VISIT_CONFIG":  eff.get("VISIT_CONFIG", {}),
            "AUTO_REFRESH_CACHE": bool(eff.get("AUTO_REFRESH_CACHE", True)),
            "CACHE_FORMAT":     eff.get("CACHE_FORMAT", "pickle"),
            "CACHE_CLEAN_OLD":  bool(eff.get("CACHE_CLEAN_OLD", False)),
        },
        "visit_files": {
            "input_dir": vdir,
            "visit_path": vpath,
            "target_path": tpath,
            "visit_exists": os.path.exists(vpath),
            "target_exists": os.path.exists(tpath),
        },
        "names": {
            "file": {k: cfg.file_cn(k) for k in cfg.FILE_TABLE_NAMES},
            "data": names_data,
            "date": dict(getattr(cfg, "DATE_TABLE_NAMES", {})),
            "col":  {},   # v659：列名不再做中文映射——界面上统一显示源文件的原始列名
        },
        # IT-340：收入表「实际用的月份」——自动从登记表的文件名里识别（当期最新月 / 对比年同期同月）。
        #   前端把它**只读**显示在统计区间里，不用用户手填；note 说明它是从哪份文件认出来的。
        "income": _income_payload(),
        "name_overrides": {
            "data": eff.get("TABLE_NAME_OVERRIDES", {}),
            "file": eff.get("FILE_NAME_OVERRIDES", {}),
        },
        "categories": categories,
        "category_order": eff.get("CATEGORY_ORDER", []),
        "category_extra": eff.get("CATEGORY_EXTRA", []),
        "file_category": eff.get("FILE_CATEGORY", {}),
        "user_sources": user_sources,
        # 用户真正自定义过读取配置的表（与默认值不同的 key），前端据此显示「已自定义」徽标
        "tr_custom": sorted(k for k, v in (eff.get("TABLE_READ") or {}).items()
                            if v != (cfg.TABLE_READ_DEFAULT or {}).get(k)),
    }


@app.get("/api/config")
def get_config():
    return ok(**_config_payload())


def _prune_backups(dirpath, prefix, keep=40):
    """备份轮转（**实现只有一份**，住在 `datasrc._prune_backups`）。

    IT-445（2026-10-02）：这里原来是**第二份逐字节相同的拷贝**（app.py 与 datasrc.py 各一份）。
    它的隐患不是「现在两份不一致」，而是「以后只改一处」—— 而这次要加的东西正好是
    「目录版轮转」（`backup/改名备份_*/` 一直没被轮转，积了 36 个），差一点就只改了 datasrc 那份，
    表现会是「保存配置时轮转正常、改名备份照旧只增不减」这种极难联想的偏差。
    ⇒ 收敛成一处，这边只留一句委托（懒 import，与 app.py 引 datasrc 的既有写法一致）。
    """
    try:
        import datasrc as ds
        return ds._prune_backups(dirpath, prefix, keep)
    except Exception:
        return 0


@app.post("/api/config")
def save_config():
    body = request.get_json(force=True) or {}
    sections = body.get("sections") or {}
    # 备份旧配置（修改前先备份；毫秒级时间戳避免同秒两次保存互相覆盖）
    #   ⚠ IT-317 修：原来这里是 `bk.mkdir(exist_ok=True)` —— 目录**已存在**时，
    #   Python 3.13（配合受限文件系统策略）会抛 `PermissionError: EEXIST`，导致
    #   **整个保存请求 500、配置一个字都没写进去**（backup/ 早就在，所以每次保存都中）。
    #   两条加固：① 目录在就直接跳过 mkdir（不再赌 exist_ok 的语义）；
    #            ② 备份整段包 try/except —— 备份是「保险」，不能因为它失败就让保存失败。
    try:
        if cfg.CONFIG_PATH.exists():
            bk = cfg.PROJECT_DIR / "backup"
            if not bk.is_dir():
                bk.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            # ⚠ IT-317 修（重要）：原来是 `os.replace(...)` —— 把 config.json **移走**当备份。
            #   后果：紧接着的 `cfg.save_user_config(sections)` 里 `_load_user_config()` 读不到原文件
            #   → 合并基准变成空 `{}` → **凡这次没提交的配置项统统被清掉**
            #   （实测丢了 FILE_CONFIG / SORT_LISTS / TABLE_READ / USER_SOURCES）。
            #   老界面每次保存都会把绝大多数 section 都提交一遍，所以这个坑一直没露出来；
            #   现在「数据源路径」那块撤掉了、不再提交 USER_SOURCES，就立刻现形。
            #   改法：备份用**复制**（原文件留着，合并基准不丢）。
            shutil.copy2(str(cfg.CONFIG_PATH), str(bk / f"config_{stamp}.json"))
            _prune_backups(bk, "config", keep=40)   # IT-321：备份轮转，别只增不减
    except Exception as _e:
        print("[warn] 配置备份失败（不影响保存）：%s" % _e)
    old_tr = dict(cfg.get_effective().get("TABLE_READ") or {})
    cfg.save_user_config(sections)
    cfg.apply_effective()
    new_tr = dict(cfg.get_effective().get("TABLE_READ") or {})
    # 读取配置有变化的表：前端据此自动 /api/reload 强制重读（改 sheet/skiprows 缓存键不变，必须 force）
    tr_changed = sorted(k for k in set(old_tr) | set(new_tr) if old_tr.get(k) != new_tr.get(k))
    return ok(**_config_payload(), saved=sections, tr_changed=tr_changed)


@app.get("/api/read_schema")
def read_schema():
    """读取某张数据源表指定 Sheet 的表头列名清单——供配置中心「列/Sheet」勾选（IT-224）。
    只读表头不读数据（nrows=0），大表也秒回；同时返回文件全部 Sheet 名供下拉选择。
    兼容 csv 源（如「26年7月网格集团客户」只有 csv 没有 Excel）。
    支持 skiprows（IT-227）：当源表第 1 行是合并标题、真实列名在第 2 行时，传 skiprows=1
    即可让预览列清单按第 2 行显示，与「跳过行数」配置、实际加载口径三处一致。"""
    key = (request.args.get("key") or "").strip()
    sheet_q = (request.args.get("sheet") or "").strip()
    skip_q = (request.args.get("skiprows") or "").strip()
    path_q = (request.args.get("path") or "").strip()
    try:
        if path_q:
            # IT-229：按「任意路径」预览（自定义数据源等用）；相对路径按 BASE_PATH 解析，缺扩展名自动探测
            path = cfg.resolved_path(path_q)
            if not os.path.exists(path):
                for _ext in (".xlsx", ".xlsm", ".xls", ".csv"):
                    if os.path.exists(path + _ext):
                        path = path + _ext
                        break
            if not os.path.exists(path):
                return fail(f"数据源文件不存在：{path}", 404)
        else:
            # IT-349：key 现在是 `customer_table` 这种（不再带 _path）；
            #   老写的 `xxx_path` 也认（FILE_CONFIG 里有别名），所以两种都试一遍。
            rel = cfg.FILE_CONFIG.get(key) or cfg.FILE_CONFIG.get(f"{key}_path")
            # IT-346：商机拆成 opportunity_cb_path / opportunity_jf_path 两条独立配置，
            #   键名与 f"{key}_path" 已经一致，这里不再需要特判（原来那个特判会把 rel 覆盖成 None）。
            if not rel:
                return fail(f"表 {key} 无固定数据源路径（如收入表按月份动态拼路径），不支持列配置", 400)
            path = cfg.resolved_path(rel)
            if not os.path.exists(path):
                return fail(f"数据源文件不存在：{path}", 404)
        sh = sheet_q or ((cfg.TABLE_READ.get(key) or {}).get("sheet") or 0)
        # 优先取前端传入的跳过行数；没传则用已保存配置里的 skiprows（弹层打开即按当前配置预览）
        if skip_q not in ("", None):
            try:
                skip = int(skip_q)
            except ValueError:
                skip = 0
        else:
            skip = int((cfg.TABLE_READ.get(key) or {}).get("skiprows", 0) or 0)
        if path.lower().endswith(".csv"):
            import pandas as pd
            df = pd.read_csv(path, nrows=0, skiprows=skip or None, encoding="utf-8")
            return ok(key=key, sheet=str(sh), sheets=[], columns=[str(c) for c in df.columns])
        from utils import read_excel_smart
        import pandas as pd
        xls = pd.ExcelFile(path)
        sheets = list(xls.sheet_names)
        if isinstance(sh, str) and sh and sh not in sheets:
            return fail(f"Sheet「{sh}」不存在。该文件包含：{('、'.join(sheets))[:200]}", 400)
        df = read_excel_smart(path, sheet_name=sh, nrows=0, skiprows=skip or None)
        return ok(key=key, sheet=str(sh), sheets=sheets, columns=[str(c) for c in df.columns])
    except Exception as e:
        return fail(f"读取表头失败：{e}", 400)


# ───────────────────────── 加载 / 派生 ─────────────────────────
@app.post("/api/load")
def do_load():
    body = request.get_json(silent=True) or {}
    try:
        force = bool(body.get("force"))
        meta = pipe.load_all(force=force)
        mode = pipe.LAST_LOAD_MODE.get("mode", "full")
        restored = pipe.LAST_LOAD_MODE.get("restored", [])
        if mode == "restore":
            note = f"已恢复 {len(restored)} 张被释放的表（只重读这些，未全量加载）"
        elif force:
            note = "已强制重读 Excel 并刷新缓存"
        else:
            note = "命中新鲜缓存直接读取；源文件本地方有改动会自动重读"
        return ok(meta=meta, state=pipe.state(), note=note, forced=force,
                  mode=mode, restored=restored)
    except Exception as e:
        return fail_ex(e)


@app.get("/api/load/progress")
def load_progress():
    """前端轮询用的加载/派生逐表进度。"""
    return ok(**pipe.load_progress())


@app.post("/api/load/free")
def load_free():
    """手动释放内存：释放指定表（keys）或全部（all）。"""
    body = request.get_json(force=True) or {}
    try:
        if body.get("all"):
            res = pipe.free_all()
        else:
            res = pipe.free_tables(body.get("keys") or [])
        return ok(**res)
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/tables/copy")
def tables_copy():
    """复制一张内存表为独立新表（画布「复制/粘贴表节点」生成数据副本，IT-056）。"""
    body = request.get_json(force=True) or {}
    try:
        res = pipe.copy_table(body.get("key") or "")
        return ok(frame=res, frames=pipe.available_frames())
    except Exception as e:
        return fail_ex(e, 400)


@app.post("/api/clipboard/import")
def clipboard_import():
    """把 Excel 剪贴板数据（前端解析成表头+行）注册为一张新表。"""
    body = request.get_json(force=True) or {}
    try:
        res = pipe.import_clipboard(body.get("headers") or [], body.get("rows") or [],
                                    name=body.get("name") or "")
        return ok(frame=res, frames=pipe.available_frames())
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/viz/columns")
def viz_columns():
    """可视化：列出某表全部列及类型（num/date/text）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.viz_columns(body.get("table") or ""))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/viz/values")
def viz_values():
    """可视化：取某列的去重值（供「值列表」筛选的下拉选项）。IT-406。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.viz_values(
            table=body.get("table") or "",
            col=body.get("col") or "",
            limit=int(body.get("limit", 300)),
        ))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/viz/data")
def viz_data():
    """可视化取数：dims=维度列，measures=[{col,agg}]，agg=none 返回明细，filters=筛选条件，extra=标记透传列。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.viz_data(
            table=body.get("table") or "",
            dims=body.get("dims") or [],
            measures=body.get("measures") or [],
            agg=body.get("agg") or "sum",
            limit=int(body.get("limit", 3000)),
            filters=body.get("filters") or [],
            extra=body.get("extra") or [],
        ))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/reload")
def reload_tables():
    """单表增量刷新（对应 jupyter 的 refresh()）：只重读个别原始表并联动派生。"""
    body = request.get_json(silent=True) or {}
    try:
        res = pipe.reload_tables(body.get("keys"))
        res["state"] = pipe.state()
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


# ══════════════════════════════════════════════════════════════════════════
# 数据源工作台（IT-310）—— 通用数据源层的接口
#
# 设计要点：
#   · 配置存 configs/datasource.json，由 datasrc.py 管理；config.py 的 FILE_CONFIG
#     由它派生，所以这里改完必须调 cfg.apply_effective() 让它立即生效（老代码零改动）。
#   · 「读一张表」走 feed：老表（FILE_CONFIG 里有）交给 pipe.reload_tables（连带派生联动）；
#     工作台新加的表（glob / 列映射）读出来直接放进会话内存，跟加载读进来的表同等待遇。
#   · 异常统一走 fail_ex（业务异常 400 中文人话、意外异常 500 只给摘要，traceback 只进日志）。
# ══════════════════════════════════════════════════════════════════════════

def _ds_register(key, df):
    """把工作台读出来的表放进会话内存（加载页/整合/可视化立刻可见）。"""
    if pipe.SESSION.get("data") is None:
        pipe.SESSION["data"] = {}
    pipe.SESSION["data"][key] = df
    try:
        pipe.SESSION["data"] = pipe.ensure_rowid_all(pipe.SESSION["data"])
    except Exception:
        pass
    loader = pipe.SESSION.get("loader")
    if loader is not None:
        try:
            loader.data[key] = df
        except Exception:
            pass
    try:
        pipe.SESSION["meta"] = pipe._collect_meta(pipe.SESSION["data"])
    except Exception:
        pass


@app.get("/api/ds/config")
def ds_get_config():
    """整份数据源配置 + 每张表的状态（文件在不在 / 缓存新不新）。

    IT-337：多返回 `base_exists` —— 数据根目录**在这台机器上到底存不存在**。
    换机器 / 数据文件夹改了名字（比如 Windows 上不叫「同步盘_2」）时，配置的路径
    仍然指向旧位置，界面上就会「每张表都找不到文件」而说不清原因。前端据此弹一条
    「没找到数据根目录，点这里选一个」的引导条，把选择权交回给用户。

    IT-432：多返回 `config_exists` —— **配置文件在不在盘上**。前端原先用「tables 是不是空」
    来判断「要不要自动生成一份出厂表」，于是**用户主动清空所有表之后，一打开数据源页就被
    塞回十几张出厂表**（一味「总能找到」的兜底）。改成：只有**文件根本不存在**（真·首次使用）
    才自动生成；文件在、只是表被清空了 → 尊重用户，显示欢迎态。
    """
    import datasrc as ds
    try:
        cfgd = ds.load_cfg()
        bp = ds.base_path_of(cfgd)
        try:
            bexists = bool(bp) and os.path.isdir(bp)
        except Exception:
            bexists = False
        return ok(config=ds.export_cfg(cfgd), tables=ds.table_status(cfgd),
                  cache=ds.cache_list(cfgd), base_path=bp, base_exists=bexists,
                  config_exists=bool(ds.CONFIG_PATH.exists()))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/config")
def ds_save_config():
    """保存整份配置（JSON 高级模式整段提交走这里）。保存后立即生效。"""
    import datasrc as ds
    body = request.get_json(force=True) or {}
    try:
        incoming = body.get("config") or {}
        # IT-432（P1 防静默清空）：编辑器整段提交时，**一份空清单覆盖掉一堆表**几乎总是
        #   事故（编辑器没载入成功 / 手一抖全删了 / 两份窗口互相盖）。这里直接拒掉并说清
        #   原因，而不是把用户几十张表的配置默默抹成空文件。真要清空，请走界面逐张删除。
        if not (incoming.get("tables") or []):
            try:
                _old_n = len((ds.load_cfg().get("tables") or []))
            except Exception:
                _old_n = 0
            if _old_n:
                return fail(
                    "这份配置里一张表都没有，而现有配置有 %d 张表 —— 已拒绝覆盖，免得把它们清掉。"
                    "（若是编辑器内容为空/没载入成功，点「撤销改动」重新载入再改；"
                    "确要清空请到左栏逐张删除）" % _old_n, 400)
        ds.save_cfg(incoming)
        cfg.apply_effective()          # 让 FILE_CONFIG / BASE_PATH 立刻生效
        return ok(tables=ds.table_status(), saved=True)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/table")
def ds_upsert_table():
    """新增或更新一张表（表单模式保存走这里）。"""
    import datasrc as ds
    body = request.get_json(force=True) or {}
    try:
        t = body.get("table") or {}
        if not str(t.get("key") or "").strip():
            return fail("表名（变量名）不能为空", 400)
        ds.upsert_table(t)
        cfg.apply_effective()
        return ok(tables=ds.table_status())
    except Exception as e:
        return fail_ex(e)


@app.delete("/api/ds/table/<path:key>")
def ds_delete_table(key):
    import datasrc as ds
    try:
        ds.delete_table(key, drop_cache=bool((request.args.get("cache") or "1") != "0"))
        cfg.apply_effective()
        return ok(tables=ds.table_status())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/resolve")
def ds_resolve():
    """IT-407（IT-404）：**只解析不读文件** —— 把 file 写法（可含通配符）解析成实际文件清单，
    给数据源页「要拼接的表」显示区做实时预览（输入即解析，比「试读一下」快，因为它不打开 Excel）。

    返回：{files:[{name,path}], count, is_glob, monthly, merge, note}
      · monthly=True 表示这批文件名都带「20XX年X月」→ 按现状（auto）只会取最新月、不拼接。
      · note 是给人看的提示（0 命中 / 用了花括号 / 月度取最新 等）。
    """
    import datasrc as ds
    body = request.get_json(force=True) or {}
    pat = str(body.get("file") or "").strip()
    merge = str(body.get("merge") or "auto").strip().lower()
    try:
        base = body.get("base_path") or ds.base_path_of()
        # 🔴 IT-407：hits 必须**始终**按 "all" 取「全部命中」（否则 auto 分支已经把月度筛成 1 个，
        #   界面就看不到"本来匹配了 13 个、只取了最新月"这件事）；picked 才是按开关挑完要读的那批。
        hits = ds.resolve_files(pat, base, "all")
        picked = ds.resolve_files(pat, base, merge)
        note = ""
        if not pat:
            note = "还没填文件路径"
        elif "{" in pat and "}" in pat:
            note = "⚠ 不支持花括号 { }（那是 bash 写法，会命中 0 个文件）；请改用字符类，例如 [24] 或 [4-6]"
        elif not hits:
            note = "0 个匹配：检查一下写法（相对「数据根目录」写，支持 * ? [ ]，花括号不支持）"
        elif len(hits) > 1 and merge == "auto" and ds._monthly_of(hits):
            note = ("这批文件名都带「20XX年X月」→ 按现状只取最新月（" + picked[-1].stem +
                    "）。想全部拼起来就把「多文件」改成「全拼」")
        picked_set = {str(p) for p in picked}
        return ok(files=[{"name": p.stem, "path": str(p), "picked": str(p) in picked_set} for p in hits],
                  count=len(hits), picked=len(picked), is_glob=ds.is_glob(pat),
                  monthly=bool(ds._monthly_of(hits)), merge=merge, note=note,
                  names=[p.stem for p in hits])
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/probe")
def ds_probe():
    """试读：不落盘、不进内存，只回匹配到的文件 / Sheet 列表 / 前几行预览。"""
    import datasrc as ds
    body = request.get_json(force=True) or {}
    try:
        res = ds.probe(body.get("file") or "", sheet=body.get("sheet"),
                       skiprows=body.get("skiprows"), base_path=body.get("base_path"))
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/read")
def ds_read():
    """按配置读一张表：走与管线链共用的文件级缓存读，注册进会话内存，回预览。"""
    import datasrc as ds
    body = request.get_json(force=True) or {}
    key = (body.get("key") or "").strip()
    force = bool(body.get("force"))
    limit = int(body.get("limit") or 0) or None
    try:
        if not key:
            return fail("请指定要读取的表", 400)
        # 默认走「通用读取」——工作台必须能独立读单表（不能要求先全量加载过）。
        #   想要系统口径（loader 里那些 usecols/dtype/sheet 参数）重读，传 via="pipeline"
        #   且此时必须已经全量加载过（那是 pipeline 的单表刷新语义）。
        if (body.get("via") or "").strip() == "pipeline":
            if pipe.SESSION.get("data") is None:
                return fail("「用系统口径重读」需要先在加载页点一次「开始加载」", 400)
            pipe.reload_tables([key])
            frames = {f["key"]: f for f in pipe.available_frames()}
            info = frames.get(key, {})
            return ok(key=key, via="pipeline", rows=info.get("rows"), cols=info.get("cols"),
                      files=[], from_cache=None, state=pipe.state())
        # IT-418：成品缓存取消后，read_table 每次都要真读原料并现场加工 —— 别再无谓读两遍。
        #   原来 limit 命中时会再读一次全表取 full（那时第二遍是"读成品 pkl 秒回"，现在会实打实
        #   把列映射/拼接重做一遍）。改成一次读完整表，预览行在内存里截。
        r = ds.read_table(key, force=force)
        full = r["df"]
        df = full.head(int(limit)) if limit else full
        # IT-313：按**数据表名**注册（street_town），而不是文件级 key（street_town_path）——
        #   浏览 / 整合 / 可视化都是按数据表名找表的，注册成文件级 key 的话下游一律找不到
        #   （表现为"读成功但预览说还没读进内存"）。一个文件出多张表的（商机）逐个注册。
        for _dk in (ds.data_keys_of(key) or [key]):
            _ds_register(_dk, full)
        preview_rows = df.head(int(body.get("preview") or 20)).astype(object)
        # 预览只给人看，统一转成字符串（空值留空）——别让 NaN / Timestamp 之类露到前端
        preview_rows = preview_rows.where(preview_rows.notna(), "").astype(str)
        return ok(key=key, from_cache=r["from_cache"], files=r["files"],
                  file_count=len(r["files"]), cached_at=r.get("cached_at"),
                  # IT-421：源文件丢失走缓存兜底时，把状态带出去，前台好提示
                  stale=bool(r.get("stale")), stale_reason=r.get("stale_reason") or "",
                  warn=r.get("warn") or "",
                  rows=int(len(full)), cols=int(full.shape[1]),
                  columns=[str(c) for c in full.columns],
                  preview=preview_rows.values.tolist(), via="datasrc", state=pipe.state())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/inspect")
def ds_inspect():
    """IT-420：数据体检 —— 扫当前已读入内存的表，逐列点名「形态混杂」（null: / 无前缀 / 空白）。

    刻意做成**点了才跑**（不做加载时自动跑）：65 万行的客户表每列都要过一遍正则，
    自动跑会让每次读表都变慢。判据是「有前缀的必须合法」，不写死 CO:（见 datasrc.inspect_table）。
    """
    import datasrc as ds
    body = request.get_json(force=True) or {}
    key = (body.get("key") or "").strip()
    try:
        if not key:
            return fail("请指定要体检的表", 400)
        if not ds.get_table(key):
            return fail(f"配置里没有这张表：{key}", 400)
        data = pipe.SESSION.get("data") or {}
        df = data.get(key)
        if df is None:
            # 表登记的是文件级 key，内存里是数据表名 —— 逐个找（IT-313 同款映射）
            for _dk in (ds.data_keys_of(key) or [key]):
                if _dk in data:
                    df = data[_dk]
                    break
        if df is None:
            return fail("这张表还没读进内存 —— 先点一次「▶ 读」，再做体检", 400)
        return ok(key=key, **ds.inspect_table(df))
    except Exception as e:
        return fail_ex(e)


@app.get("/api/ds/cache")
def ds_cache_list():
    import datasrc as ds
    try:
        return ok(**ds.cache_list())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/cache/clear")
def ds_cache_clear():
    """清缓存：给 key 清单个表，不给就整个清空（缓存删了重读即可，源文件不动）。"""
    import datasrc as ds
    body = request.get_json(silent=True) or {}
    try:
        res = ds.cache_clear((body.get("key") or "").strip() or None)
        return ok(**(res or {}), cache=ds.cache_list())
    except Exception as e:
        return fail_ex(e)


@app.get("/api/ds/export")
def ds_export():
    """导出配置（可携带：不含本机缓存目录）。"""
    import datasrc as ds
    try:
        return ok(config=ds.export_cfg())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/import")
def ds_import():
    """导入一份配置；给了 base_path 就用它当根目录，然后逐表体检。"""
    import datasrc as ds
    body = request.get_json(force=True) or {}
    try:
        data = body.get("config")
        if isinstance(data, str):
            data = json.loads(data)
        c = ds.import_cfg(data or {}, base_path=(body.get("base_path") or "").strip() or None)
        cfg.apply_effective()
        return ok(config=ds.export_cfg(c), tables=ds.table_status(c),
                  check=ds.check_files(c))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/check")
def ds_check():
    """体检：逐表检查源文件在不在，返回缺失清单（导入配置后第一件事用它）。"""
    import datasrc as ds
    body = request.get_json(silent=True) or {}
    try:
        return ok(**ds.check_files(base_path=(body.get("base_path") or "").strip() or None))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/base_path")
def ds_set_base_path():
    """改数据根目录：写进 datasource.json，同时同步到 configs/config.json 的 BASE_PATH。

    为什么要同步写两处：config.py 的 BASE_PATH 覆盖机制在 config.json 里（老入口），
    数据源工作台在 datasource.json 里。两边都写一份，勾上「换电脑只改一处」不打架。
    """
    import datasrc as ds
    body = request.get_json(force=True) or {}
    path = (body.get("base_path") or "").strip()
    try:
        if not path:
            return fail("根目录不能为空", 400)
        if not os.path.isdir(path):
            # IT-329：Windows 上「改不过去」最常见的两种，各给一句能照着做的话 ——
            #   ① 配置里还留着别的机器的路径（从 Mac 拷过来，仍是 /Users/…）
            #   ② 写的是这台机器上不存在的盘（比如 D:，但只插了 C:）
            import re as _re
            m = _re.match(r"^([A-Za-z]):[\\/]", path)
            if m and os.name == "nt" and not os.path.exists(m.group(1).upper() + ":\\"):
                return fail("这台机器上没有 %s 盘（要改的路径是 %s）。"
                            "点「修改…」后在弹出的窗口里直接点盘符切到别的盘，或把完整路径粘到上面的输入框再点「转到」。"
                            % (m.group(1).upper(), path), 400)
            return fail("这个目录不存在或读不到：%s 。"
                        "（换过电脑的话，配置里可能还留着原来那台机器的路径 —— 点「修改…」重新选一个本机目录即可）" % path, 400)
        c = ds.load_cfg()
        path = _norm_base(path)                      # IT-327：Windows 反斜杠结尾也一起去掉
        c["global_base_path"] = path
        ds.save_cfg(c)
        try:
            cfg.save_user_config({"BASE_PATH": path})
        except Exception:
            pass
        cfg.apply_effective()
        return ok(base_path=c["global_base_path"], tables=ds.table_status(c))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ds/migrate")
def ds_migrate():
    """从 config.py 内置的 18 张表生成一份 datasource.json（首次启用工作台时用）。"""
    import datasrc as ds
    try:
        if ds.CONFIG_PATH.exists() and not (request.get_json(silent=True) or {}).get("force"):
            return ok(config=ds.export_cfg(), migrated=False,
                      note="已存在 datasource.json，未覆盖（要重建请传 force=true）")
        ds.save_cfg(ds.default_cfg())
        cfg.apply_effective()
        return ok(config=ds.export_cfg(), tables=ds.table_status(), migrated=True)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/load/refresh")
def load_refresh():
    """刷新已加载数据的展示（IT-119）：仅从内存返回当前已加载表清单并联动渲染，
    供加载/分析/可视化/拆分等页面免整页刷新即可看到已读数据；不重读源文件，
    避免源文件被移走/缺失时刷新报错（原 reload 强制重读导致 FileNotFoundError）。"""
    try:
        frames = pipe.available_frames()
        keys = [f["key"] for f in frames if f.get("kind") == "source"]
        return ok(meta=pipe.state(), state=pipe.state(), frames=frames,
                  refreshed=keys,
                  note=("已刷新显示 " + str(len(frames)) + " 张内存表" if frames
                        else "当前内存中没有已加载的表"))
    except Exception as e:
        return fail_ex(e)


@app.get("/api/state")
def do_state():
    return ok(state=pipe.state())


@app.get("/api/memory")
def do_memory():
    """内存占用看板：进程总内存 + 各表内存占用（按大小降序）。"""
    return ok(**pipe.memory_stats())


@app.get("/api/derive/registry")
def derive_registry():
    return ok(derive=pipe.DERIVE_REGISTRY)


@app.get("/api/derive/sigs")
def derive_sigs():
    """各口径(工具库脚本 _impl)的签名（传什么表/参数），前端派生自定义模式展示参考。"""
    return ok(sigs=pipe.caliber_signatures())


@app.post("/api/derive/run")
def derive_run():
    body = request.get_json(force=True) or {}
    try:
        res = pipe.derive_run(body.get("keys"))
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/wb/derive")
def wb_derive():
    """派生方法 → 服务端现产一张新表并注册，前端当附表加入拼图。"""
    body = request.get_json(force=True) or {}
    try:
        res = pipe.derive_materialize(body)
        return ok(meta=res, frames=pipe.available_frames())
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/join")
def do_join():
    body = request.get_json(force=True) or {}
    try:
        res = pipe.join_run(
            main_table=body.get("main_table"),
            keep_cols=body.get("keep_cols"),
            min_day_visit=body.get("min_day_visit"),
            min_day_opp=body.get("min_day_opp"),
            min_day_public25=body.get("min_day_public25"),
            min_day_public26=body.get("min_day_public26"),
        )
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


# ───────────────────────── 分析 ─────────────────────────
@app.post("/api/analyze")
def do_analyze():
    body = request.get_json(force=True) or {}
    try:
        res = pipe.analyze_run(
            key=body.get("key", "责任部门"),
            dept_list=body.get("dept_list"),
            th_income=body.get("th_income", 100000),
            th_visit=body.get("th_visit", 10),
            main_table=body.get("main_table"),
            cols=body.get("cols"),
            source=body.get("source"),
        )
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


# ───────────────────────── 拆分 / 输出 ─────────────────────────
@app.get("/api/available")
def available():
    return ok(frames=pipe.available_frames())


# ───────────────────────── 新增：帧列表 / 预览 / 通用拼接 ─────────────────────────
@app.get("/api/frames")
def frames():
    return ok(frames=pipe.available_frames(), released=pipe.released_frames())


@app.post("/api/tables/rename")
def tables_rename():
    """为已存在表（含宽表/派生/导入）自定义中文显示名（变量名）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.rename_table(body.get("key"), body.get("name")))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/preview")
def preview():
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.preview_table(body.get("table"), n=int(body.get("n", 10))))
    except Exception as e:
        return fail(str(e), 404)


@app.post("/api/browse")
def browse():
    body = request.get_json(force=True) or {}
    try:
        return ok(** pipe.browse_table(
                    table_key=body.get("table"),
                    search=body.get("search"),
                    show_cols=body.get("show_cols"),
                    sort_by=body.get("sort_by"),
                    sort_desc=bool(body.get("sort_desc")),
                    sorts=body.get("sorts"),
                    page=int(body.get("page", 0)),
                    page_size=int(body.get("page_size", 50)),
                    search_rows=int(body.get("search_rows", 200000)),
                    filters=body.get("filters"),
                ))
    except pipe.TableNotLoaded as e:
        # IT-333：调用方声明「我是在探测这张表在不在内存里」（数据源页会按登记的多张表逐个试），
        #   这属于正常状态 —— 回 200 + not_loaded，别在浏览器控制台刷 400 红字。
        #   没声明的调用方（画布预览、完整浏览…）保持 404，语义不变、行为不回退。
        if body.get("probe"):
            return ok(not_loaded=True, reason="not_loaded", table=body.get("table"),
                      total=0, matched=0, page=0, pages=1, rows=[],
                      columns=[], columns_cn=[], filter_miss=0, message=str(e))
        return fail(str(e), 404)
    except Exception as e:
        return fail_ex(e, 404)


@app.post("/api/table/export")
def table_export():
    """画布预览下载（IT-068）：按表 key 导出全量数据，csv/tsv 文本返回。"""
    body = request.get_json(force=True) or {}
    try:
        res = pipe.table_export(body.get("table"), fmt=body.get("fmt", "csv"))
        if res.get("fmt") == "bin":
            from io import BytesIO
            return send_file(BytesIO(res["binary"]), mimetype=res["mime"],
                             as_attachment=True, download_name=res["filename"])
        return ok(**res)
    except Exception as e:
        return fail_ex(e, 400)


@app.post("/api/join/generic")
def join_generic():
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.join_generic(base=body.get("base"), steps=body.get("steps") or [],
                                      edits=body.get("edits") or []))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/join/run")
def join_run_cv():
    """画布 JOIN 节点计算（IT-043/044/051）：主表 + 多路关联 → 注册独立结果表。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.canvas_join(base=body.get("base"), joins=body.get("joins") or [],
                                     name=body.get("name"), confirm=bool(body.get("confirm")),
                                     key=(body.get("key") or "").strip() or None))
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/join/match")
def join_match():
    """画布 JOIN 匹配预览（IT-044）：统计每路关联的匹配行数/匹配率/未匹配示例。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.join_match(base=body.get("base"), joins=body.get("joins") or []))
    except Exception as e:
        return fail_ex(e, 400)


@app.post("/api/tables/materialize")
def tables_materialize():
    """画布（IT-108）：把某表『套方法后』结果注册为独立内存表，供 JOIN / 下游当作真实表引用。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.canvas_materialize(table=body.get("table"), methods=body.get("methods") or [],
                                            name=body.get("name"),
                                            key=(body.get("key") or "").strip() or None))
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/py/run")
def py_run_cv():
    """画布 Python 脚本节点执行（IT-047/G33）：多输入表 → pandas 脚本 → 结果表（沙箱：超时+内存+白名单内建）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.py_run(base=body.get("base"), tables=body.get("tables") or [],
                                script=body.get("script") or "", name=body.get("name"),
                                timeout=float(body.get("timeout", 20) or 20),
                                limit_mb=int(body.get("limit_mb", 2048) or 2048),
                                preview=bool(body.get("preview", False)),
                                key=(body.get("key") or "").strip() or None))
    except Exception as e:
        return fail_ex(e)


@app.get("/api/py/calibers")
def py_calibers():
    """py 节点的「可用口径」清单（IT-326）—— 前端据此渲染面板里的口径列表，点了往脚本里插 an.xxx。

    单一源在 pipeline._PY_CALIBERS：加口径只改那一处，这里的清单和沙箱里的 an 自动一致。
    """
    try:
        return ok(calibers=pipe.calibers_json())
    except Exception as e:
        return fail_ex(e)


# ───── 方法工作台（星型拼接：主表+多附表，每表可套方法） ─────
@app.route("/guide")
def guide_page():
    """IT-293：《使用说明书》（由 生成使用说明书.py 生成，随包发布于 docs/）。

    **IT-413 起，它是「完整·可发人版」**：自带页头与侧栏目录，多出「页头 + 目录 + 自己一套配色」。
    应用内看第 8 页那一份就够了 —— 它的独有内容（三分钟上手 / 界面结构 / 18 个任务场景）已经
    **并进《使用说明》的「先看这里」章节**，本页只在「要发人 / 贴腾讯文档」时才需要打开。
    """
    from flask import send_file
    import os as _os
    fp = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "docs", "使用说明书.html")
    if not _os.path.exists(fp):
        return ("还没有生成《使用说明书》：在项目目录执行 `python 生成使用说明书.py` 后刷新本页。", 404)
    return send_file(fp)


@app.route("/docs")
def docs_page():
    """IT-362（V7）：顶栏「8 使用说明」页 —— 1~7 各模块的图文详解（由 生成使用说明.py 生成）。

    **IT-413 起这是全系统唯一的一份说明**：/guide、/vizdoc、/manual、/caliber 四份文档的
    **独有内容**都已并进它的对应章节（先看这里 / 1 数据源 / 2 整合 / 4 可视化），左侧目录不再有
    「配套文档」分组。内容从代码抽取（方法清单 / 图表清单 / 版本号）+ 四份文档选段，
    改完功能重跑 `生成使用说明.py` 即同步。
    """
    from flask import send_file
    import os as _os
    fp = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "docs", "使用说明.html")
    if not _os.path.exists(fp):
        return ("还没有生成《使用说明》：在项目目录执行 `python 生成使用说明.py` 后刷新本页。", 404)
    return send_file(fp)


@app.route("/manual_imgs/<path:filename>")
def manual_img(filename):
    """Review(v665)：图文手册的图片。手册页 URL 是 /manual（无尾斜杠），
    HTML 里的相对路径 manual_imgs/xxx.png 会被浏览器解析成 /manual_imgs/xxx.png；
    此前没注册这条路由 → 4 张图全是 404（给新用户看的手册，图全挂）。"""
    from flask import send_from_directory
    import os as _os
    return send_from_directory(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "docs", "manual_imgs"), filename)


@app.route("/manual")
def manual_page():
    """IT-280：节点续算图文手册（表 → 节点 → 新表 → 继续加方法），随包发布于 docs/。

    **IT-413 起，应用内看它不必走这条路由**：它的正文已（带作用域样式）并进《使用说明》的
    「2 整合（画布）」章节；本页留给「单独打开 / 复制发人」用。
    """
    from flask import send_file
    import os as _os
    return send_file(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "docs", "节点续算图文手册.html"))


@app.route("/caliber")
def caliber_page():
    """IT-411：口径手册（由 `生成口径手册.py` 生成）—— 独立·可发人版。

    以前它只是项目根下一个 HTML 文件：要看得自己在访达里找路径，应用内也没有入口。
    **IT-413 起，应用内看它不必走这条路由**：《口径手册.md》的正文已并进《使用说明》的
    「1 数据源」章节；本页留给「单独打开 / 复制发人」用。
    """
    from flask import send_file
    import os as _os
    fp = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "口径手册.html")
    if not _os.path.exists(fp):
        return ("还没有生成《口径手册》：在项目目录执行 `python 生成口径手册.py` 后刷新本页。", 404)
    return send_file(fp)


@app.route("/vizdoc")
def vizdoc_page():
    """IT-411：可视化使用说明书（由 `生成可视化手册.py` 从 `可视化使用说明书.md` 渲染）。

    原来是 .md —— 浏览器看不了；现在渲染成 docs/可视化使用说明书.html。
    **IT-413 起，应用内看它不必走这条路由**：《可视化使用说明书.md》的独有章节（标记卡六位 /
    图表库 / 筛选 / 看板 / 导出 / 38 张实拍样例…）已并进《使用说明》的「4 可视化」章节；
    本页留给「单独打开 / 复制发人」用（页头 + 侧栏目录 + 自己一套配色）。
    """
    from flask import send_file
    import os as _os
    fp = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "docs", "可视化使用说明书.html")
    if not _os.path.exists(fp):
        return ("还没有生成《可视化使用说明书》：在项目目录执行 `python 生成可视化手册.py` 后刷新本页。", 404)
    return send_file(fp)


@app.route("/sample_imgs/<path:filename>")
def sample_img(filename):
    """IT-411：示例数据目录里的图片（可视化手册的 38 张实拍样例图走这里）。

    为什么要单开一条：手册 HTML 放在 docs/ 下，与 示例数据/ 不是同一层，而 Flask 默认只服务
    static/；HTML 里若写相对路径，应用内访问必然 404。send_from_directory 自带目录穿越防护。
    """
    from flask import send_from_directory
    import os as _os
    base = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "示例数据")
    return send_from_directory(base, filename)


@app.post("/api/workbench/schema")
def wb_schema():
    """IT-280：抽样测算「表 + 方法链」的输出列（透视/转置这类列名依赖数据值的方法，
    前端算不出来 → 用前 N 行真跑一遍拿列名，供配置面板的「可用列」候选使用）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(** pipe.workbench_schema(body.get("table"), body.get("methods") or [],
                                           limit=body.get("limit") or 300))
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/workbench/preview")
def wb_preview():
    """预览某表『套方法后』结果（列+前几行），用于前端挑选关联列。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(** pipe.workbench_preview(body.get("table"), body.get("methods") or []))
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/cv/export_script")
def cv_export_script_route():
    """导出画布链为可复现 Python 脚本（只含节点配置，不含结果数据）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(** pipe.cv_export_script(body))
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/cv/check_node")
def cv_check_node_route():
    """节点级数据测试：校验节点真实结果，不通过即阻断下游与导出。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(** pipe.cv_check_node(body.get("table"), body.get("methods") or [],
                                        body.get("rules") or [], body.get("base_rows")))
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/cv/lineage")
def cv_lineage_route():
    """有限血缘：逐行方法下凭 RowID 追溯源行；聚合/多表关联明确拒绝。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(** pipe.cv_lineage(body.get("table"), body.get("methods") or [], body.get("row_id")))
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/workbench/run")
def wb_run():
    body = request.get_json(force=True) or {}
    try:
        res = pipe.workbench_run(main=body.get("main"), children=body.get("children") or [],
                                 mode=body.get("mode") or "star")
        res["frame"] = pipe.frames()
        res["state"] = pipe.state()
        return ok(** res)
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail_ex(e)


# ───── 可取消的长计算任务（生成宽表 / 预览） ─────
_WB_JOBS = {}  # jid -> {_kind, cancel: Event, state, result, error, started, thread, user_cancel_callable}


def _prune_jobs(limit_age=300, max_keep=20):
    """清理已完成且超时的后台任务（_WB_JOBS），避免内存无界增长。"""
    now = time.time()
    for store in (_WB_JOBS,):
        for jid, j in list(store.items()):
            if j.get("state") in ("done", "cancelled", "error") and now - j.get("started", now) > limit_age:
                store.pop(jid, None)
        if len(store) > max_keep:
            for jid, j in sorted(store.items(), key=lambda kv: kv[1].get("started", 0)):
                if j.get("state") in ("done", "cancelled", "error"):
                    store.pop(jid, None)
                if len(store) <= max_keep:
                    break


def _wb_start(kind, payload):
    """在独立线程里跑预览/生成宽表，返回 (jid, dict)。线程里周期性检查 cancel；可被最先的轮询/取消请求打断。"""
    jid = uuid.uuid4().hex
    j = {"_kind": kind, "cancel": threading.Event(), "state": "running",
         "result": None, "error": None, "started": time.time(), "thread": None}
    _WB_JOBS[jid] = j

    def _run():
        try:
            if kind == "preview":
                res = pipe.workbench_preview(payload.get("table"), payload.get("methods") or [],
                                             page=payload.get("page"), per_page=payload.get("per"),
                                             cancel=j["cancel"].is_set)
            elif kind == "ana_preview":
                res = pipe.ana_preview(payload.get("table"), payload.get("long_source") or "",
                                       by=payload.get("by") or "", methods=payload.get("methods") or [],
                                       page=payload.get("page"), per_page=payload.get("per"),
                                       cancel=j["cancel"].is_set)
            elif kind == "replay":
                res = pipe.wb_replay(steps=payload.get("steps") or [], cancel=j["cancel"].is_set,
                                     on_progress=lambda p: j.__setitem__("progress", p))
                res["frame"] = pipe.frames()
                res["state"] = pipe.state()
            elif kind == "cv_join":   # IT-172：画布 JOIN 节点后台计算，不阻塞画布
                res = pipe.canvas_join(base=payload.get("base"), joins=payload.get("joins") or [],
                                       name=payload.get("name"), confirm=bool(payload.get("confirm")),
                                       key=(payload.get("key") or "").strip() or None)
            elif kind == "cv_py":     # IT-172：画布 Python 节点后台执行
                res = pipe.py_run(base=payload.get("base"), tables=payload.get("tables") or [],
                                  script=payload.get("script") or "", name=payload.get("name"),
                                  timeout=float(payload.get("timeout", 20) or 20),
                                  limit_mb=int(payload.get("limit_mb", 2048) or 2048),
                                  preview=bool(payload.get("preview", False)),
                                  key=(payload.get("key") or "").strip() or None)
            elif kind == "cv_mat":    # IT-172：画布物化「套方法后结果」后台生成
                res = pipe.canvas_materialize(table=payload.get("table"), methods=payload.get("methods") or [],
                                              name=payload.get("name"),
                                              key=(payload.get("key") or "").strip() or None)
            else:
                res = pipe.workbench_run(main=payload.get("main"), children=payload.get("children") or [],
                                         mode=payload.get("mode") or "star", cancel=j["cancel"].is_set,
                                         confirm=bool(payload.get("confirm")),
                                         on_progress=lambda p: j.__setitem__("progress", p))
                res["frame"] = pipe.frames()
                res["state"] = pipe.state()
            j["result"] = res
            j["state"] = "done" if not j["cancel"].is_set() else "cancelled"
        except pipe.CalculatorCancelled:
            j["state"] = "cancelled"
        except pipe.JoinSizeError as e:
            j["error"] = f"{e}"
            j["error_code"] = "join_size"
            j["size"] = {"rows": e.rows, "left_rows": e.left_rows, "right_rows": e.right_rows,
                         "left_on": e.left_on, "right_on": e.right_on}
            j["state"] = "error"
        except Exception as e:
            j["error"] = f"{e}"
            j["state"] = "error"

    j["thread"] = threading.Thread(target=_run, daemon=True)
    j["thread"].start()
    return jid, j


@app.post("/api/task/run")
def task_run():
    """IT-172：画布重节点（JOIN / Python / 物化）后台任务化——不在请求线程里同步算，画布保持可交互。
    返回 {job}，前端轮询 /api/wb/job/<jid> 取进度，POST /api/wb/job/<jid>/cancel 取消。"""
    body = request.get_json(force=True) or {}
    kind = body.get("op")
    if kind not in ("cv_join", "cv_py", "cv_mat"):
        return fail("op 需为 cv_join / cv_py / cv_mat")
    for jid, j in list(_WB_JOBS.items()):
        if j["_kind"] == kind and j["state"] == "running" and j["thread"].is_alive():
            j["cancel"].set(); j["state"] = "cancelled"
    jid, j = _wb_start(kind, body.get("payload") or {})
    return ok(job=jid, state=j["state"], op=kind)


@app.get("/api/wb/job/<jid>")
def wb_job(jid):
    _prune_jobs()
    j = _WB_JOBS.get(jid)
    if not j:
        return fail("任务不存在")
    return ok(job=jid, state=j["state"], error=j["error"], error_code=j.get("error_code"),
              size=j.get("size"), result=j["result"],
              elapsed=round(time.time() - j["started"], 2), progress=j.get("progress"),
              done=j["state"] in ("done", "cancelled", "error"))


@app.post("/api/wb/job/<jid>/cancel")
def wb_job_cancel(jid):
    _prune_jobs()
    j = _WB_JOBS.get(jid)
    if not j:
        return fail("任务不存在")
    j["cancel"].set()
    if j["state"] == "running":
        j["state"] = "cancelled"
    return ok(job=jid, state=j["state"])


@app.get("/api/loop/progress")
def loop_progress_route():
    """循环逐轮进度（IT-154）：前端在 loop 计算期间轮询。"""
    return ok(progress=pipe.loop_progress())


@app.get("/api/loop/breakpoints")
def loop_breakpoints_route():
    """断点快照（IT-155）：返回所有已命中断点的物化样本（头部）。"""
    return ok(bps=pipe.breakpoints())


@app.post("/api/loop/breakpoints/clear")
def loop_clear_breakpoints():
    """清空断点快照缓存。"""
    n = pipe.clear_breakpoints()
    return ok(cleared=n)


@app.get("/api/wb/wide")
def wb_wide_page():
    """宽表结果服务端分页：一次只取一段，支持大宽表全部翻页浏览。"""
    try:
        page = max(1, int(request.args.get("page", 1)))
        per = max(1, min(int(request.args.get("per", 20)), 100))
    except Exception:
        page, per = 1, 20
    res = pipe.wide_page(page, per)
    if res is None:
        return fail("尚无宽表，请先在「整合」页生成宽表")
    return ok(**res)


@app.post("/api/workbench/export")
def wb_export():
    """导出某表套方法后的完整数据：clip_text/csv/csvbom 返回文本，xlsx 返回二进制文件流。"""
    body = request.get_json(force=True) or {}
    try:
        res = pipe.workbench_export(body.get("table"), body.get("methods") or [],
                                    fmt=body.get("fmt", "clip_text"))
        if res["fmt"] == "bin":
            from io import BytesIO
            return send_file(BytesIO(res["binary"]), mimetype=res["mime"],
                             as_attachment=True, download_name=res["filename"])
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/workbench/stages")
def wb_probe():
    """重放拼接，返回各阶段形状（主表 → 每张附表逐张累加）；不持久化中间表。"""
    body = request.get_json(force=True) or {}
    try:
        res = pipe.workbench_probe(main=body.get("main"), children=body.get("children") or [],
                                   mode=body.get("mode") or "star")
        res["frame"] = None  # 形状接口不携带帧
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/workbench/stage")
def wb_stage():
    """取某一阶段结果：fmt 缺省时返回列+前几行；给 fmt 则导出文本/二进制供复制或下载。"""
    body = request.get_json(force=True) or {}
    try:
        idx = body.get("idx")
        if idx is None or not isinstance(idx, int):
            return fail("idx 需为阶段序号（整数）")
        res = pipe.workbench_probe(main=body.get("main"), children=body.get("children") or [],
                                   mode=body.get("mode") or "star", idx=idx)
        name = f"stage_{idx}"
        for s in res["stages"]:
            if s["idx"] == idx:
                name = s["name"].replace(" · ", "_")
        fmt = body.get("fmt")
        if fmt:
            out = pipe.workbench_probe_export(res["frame"], fmt=fmt, name=name)
            if out["fmt"] == "bin":
                from io import BytesIO
                return send_file(BytesIO(out["binary"]), mimetype=out["mime"],
                                 as_attachment=True, download_name=out["filename"])
            return ok(**out)
        frame = res["frame"]
        return ok(idx=idx, name=name, info=pipe.df_info(frame),
                  columns=list(map(str, frame.columns)),
                  rows=pipe.df_preview(frame)["rows"])
    except Exception as e:
        return fail_ex(e)


@app.get("/api/cv/templates")
def cv_templates():
    """读取画布流程模板数组（含内置范例，服务端持久化）。"""
    try:
        return ok(templates=cfg.load_cv_templates())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/cv/templates/save")
def cv_templates_save():
    """整组覆盖保存画布流程模板数组。"""
    body = request.get_json(force=True) or {}
    try:
        tpls = body.get("templates")
        if not isinstance(tpls, list):
            return fail("templates 需为数组")
        return ok(templates=cfg.save_cv_templates(tpls))
    except Exception as e:
        return fail_ex(e)


@app.get("/api/wb/trash")
def wb_trash():
    """读取回收站项数组（软删除的常用配置）。"""
    try:
        return ok(items=cfg.load_trash())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/wb/trash/save")
def wb_trash_save():
    """整组覆盖保存回收站项数组。"""
    body = request.get_json(force=True) or {}
    try:
        items = body.get("items")
        if not isinstance(items, list):
            return fail("items 需为数组")
        return ok(items=cfg.save_trash(items))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/split")
def do_split():
    body = request.get_json(force=True) or {}
    try:
        res = pipe.split_run(
            source=body.get("source"), split_column=body.get("split_column"),
            mode=body.get("mode", "by_column"), rows_per_file=body.get("rows_per_file"),
            file_suffix=body.get("file_suffix", ""), bundle=body.get("bundle", True),
            output_dir=body.get("output_dir"), multi_sources=body.get("multi_sources"),
            values=body.get("values"), per_value=body.get("per_value"))
        return ok(**res)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/split/common")
def split_common():
    """给定若干表 key，返回它们共有的列名（拆分页「加载共同列」）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.split_common(body.get("sources") or []))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/split/values")
def split_values():
    """给定若干表 key 与拆分列，返回去重值及跨表行数（拆分页「加载拆分值」）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.split_values(body.get("sources") or [], body.get("split_column")))
    except Exception as e:
        return fail_ex(e)


@app.get("/api/files")
def list_files():
    base = os.path.abspath(cfg.OUTPUT_BASE)
    dirpath = request.args.get("dir", base)
    dirpath = os.path.abspath(dirpath)
    if not (dirpath == base or dirpath.startswith(base + os.sep)):
        return fail("目录不在输出根目录内", 403)
    if not os.path.isdir(dirpath):
        return ok(files=[], dir=dirpath)
    files = []
    for root, _dirs, fnames in os.walk(dirpath):
        for f in fnames:
            if f.endswith((".xlsx", ".xls", ".csv")):
                files.append({"name": f, "path": os.path.join(root, f),
                              "dir": root, "mtime": os.path.getmtime(os.path.join(root, f))})
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return ok(files=files[:100], dir=dirpath)


@app.get("/api/ai/config")
def ai_get_config():
    try:
        return ok(config=pipe.ai_mask_config())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ai/config")
def ai_save_config():
    body = request.get_json(force=True) or {}
    if body.get("api_key") and "•" in str(body["api_key"]):
        body.pop("api_key")          # 前端传回的是打码值，保持原样
    try:
        return ok(config=pipe.ai_save_config(body))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ai/test")
def ai_test():
    try:
        return ok(**pipe.ai_test_connection())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ai/chat")
def ai_chat():
    body = request.get_json(force=True) or {}
    if not body.get("prompt"):
        return fail("请输入要问 AI 的问题", 400)
    try:
        return ok(**pipe.ai_chat(
            table_key=body.get("table"), prompt=body["prompt"],
            history=body.get("history")))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/ai/suggest")
def ai_suggest():
    """IT-365 B7：按当前表结构让 AI 给出「针对这张表」的推荐问题。"""
    body = request.get_json(force=True) or {}
    try:
        qs = pipe.ai_suggest_questions(body.get("table"), n=int(body.get("n") or 6))
        return ok(questions=qs)
    except Exception as e:
        # 推荐只是锦上添花：失败给空清单，前端回退静态问题，不弹错误吓人
        return ok(questions=[], error=str(e)[:120])


@app.post("/api/ai/export-docx")
def ai_export_docx():
    """IT-365 B3/B4：把 AI 问答导出成真正的 Word（标题/列表/表格都是真元素）。"""
    body = request.get_json(force=True) or {}
    blocks = body.get("blocks") or []
    if not blocks:
        return fail("没有可导出的内容", 400)
    try:
        fp, fname = pipe.ai_export_docx(body.get("title") or "AI 分析报告", blocks)
        from flask import send_file
        return send_file(fp, as_attachment=True, download_name=fname,
                         mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    except Exception as e:
        return fail_ex(e)


# ───── IT-269：数据源向导 + 口径包（新用户开箱即用） ─────
_SCAN_EXT = {".xlsx", ".xls", ".xlsm", ".csv"}
_SCAN_MAX = 3000
_SCAN_DEPTH = 3
_SKIP_DIRS = {"__pycache__", "node_modules", ".git", ".idea", "venv", ".venv"}
PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "configs", "profiles")
SAMPLE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "示例数据")
# IT-427：内置示例数据**固定就这两张**（原来 `wizard_sample` 扫目录全导）。
#   ① 通用表：90 行 × 12 列，覆盖 38 种图里的前 31 种；
#   ② 进阶表：36 行 × 13 列，给甘特（起止日）/ 斜率（上期本期）/ 达成（目标实际）/
#      赛马 / 方块地图（区县）这几种进阶图型用 —— 红线 36 要求「新需求另起一张表别改老表」。
#   原来的第三张「四象限图示例_客户价值矩阵」已取消：通用表本来就有 收入 + 毛利 两个数值列，
#   四象限图直接能用，没必要单养一张（教程改为指通用表，见 示例数据/四象限图_怎么配.md）。
SAMPLE_FILES = ["全图型示例_经营明细.csv", "进阶图型示例_经营明细.csv"]


def _profile_files():
    os.makedirs(PROFILE_DIR, exist_ok=True)
    out = []
    for fn in sorted(os.listdir(PROFILE_DIR)):
        if fn.endswith(".json"):
            try:
                with open(os.path.join(PROFILE_DIR, fn), encoding="utf-8") as f:
                    d = json.load(f)
                out.append({"file": fn, "id": d.get("id", fn[:-5]), "name": d.get("name", fn[:-5]),
                            "desc": d.get("desc", ""), "nSlots": len(d.get("slots") or [])})
            except Exception:
                continue
    return out


def _scan_dir(root, depth=_SCAN_DEPTH):
    root = os.path.abspath(os.path.expanduser(root or ""))
    if not root or not os.path.isdir(root):
        raise ValueError("目录不存在或不是文件夹：" + str(root))
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        if rel != "." and rel.count(os.sep) + 1 > depth:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if fn.startswith("~$") or fn.startswith("."):
                continue
            if os.path.splitext(fn)[1].lower() not in _SCAN_EXT:
                continue
            fp = os.path.join(dirpath, fn)
            try:
                sz = os.path.getsize(fp)
            except OSError:
                continue
            out.append({"path": fp, "file": fn, "name": os.path.splitext(fn)[0],
                        "size": sz, "dir": "" if rel == "." else rel})
            if len(out) >= _SCAN_MAX:
                return out
    out.sort(key=lambda x: (x["dir"], x["file"]))
    return out


def _auto_match(files, slots):
    """按文件名关键词把文件对号入座到表位：返回 {path: {slot, score}}

    打分 = 关键词长度 + 年份加成（文件名里的 20xx 与表位 key 里的年份一致 +12），
    否则「拜访记录2026」会被先出现的「visit_log_2025」抢走。
    """
    res = {}
    for f in files:
        low = (f["file"] or "").lower()
        years = set(re.findall(r"(20\d{2})", f["file"] or ""))
        best, bs = "", 0
        for sl in (slots or []):
            key = sl.get("key", "")
            for kw in (sl.get("keys") or []):
                k = str(kw).lower()
                if k and k in low:
                    sc = len(k) + (12 if any(y in key for y in years) else 0)
                    if sc > bs:
                        bs, best = sc, key
        if best:
            res[f["path"]] = {"slot": best, "score": bs}
    return res


@app.get("/api/profiles")
def profiles_list():
    """口径包清单（configs/profiles/*.json）。"""
    try:
        return ok(profiles=_profile_files(), dir=PROFILE_DIR)
    except Exception as e:
        return fail_ex(e)


@app.get("/api/profiles/get")
def profiles_get():
    """读取某个口径包全文（用于向导里的表位/列名映射）。"""
    fn = (request.args.get("file") or "").strip()
    if not fn or not fn.endswith(".json"):
        return fail("文件名不合法", 400)
    fp = os.path.join(PROFILE_DIR, os.path.basename(fn))
    if not os.path.isfile(fp):
        return fail("口径包不存在", 404)
    try:
        with open(fp, encoding="utf-8") as f:
            return ok(profile=json.load(f))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/profiles/save")
def profiles_save():
    """保存（新建/覆盖）一个口径包。body: {file, profile}

    IT-432（同 datasource / scripts 的病根）：**无条件接受空 body** 会把口径包写成 `{}`。
    实测（2026-10-01 00:17）`configs/profiles/profile.json` 就是这样变成 2 字节 `{}` 的 ——
    而空 body 落到的默认文件名正是 `profile.json`。空口径包没有任何意义，直接拒掉。
    """
    body = request.get_json(force=True) or {}
    prof = body.get("profile") or {}
    if not prof:
        return fail("口径包内容是空的 —— 已拒绝保存（空口径包没有意义，还可能覆盖掉已有的一份）。"
                    "若是页面还没载入完就点了保存，刷新重试即可。", 400)
    fn = (body.get("file") or "").strip() or (str(prof.get("id") or "profile") + ".json")
    if not fn.endswith(".json"):
        fn += ".json"
    os.makedirs(PROFILE_DIR, exist_ok=True)
    try:
        with open(os.path.join(PROFILE_DIR, os.path.basename(fn)), "w", encoding="utf-8") as f:
            json.dump(prof, f, ensure_ascii=False, indent=2)
        return ok(file=os.path.basename(fn), profiles=_profile_files())
    except Exception as e:
        return fail_ex(e)


@app.get("/api/expr/funcs")
def expr_funcs():
    """KNIME 四节点（Rule Engine/字符串表达式/多列/列表达式）配置面板用的函数清单。

    单一事实源＝exprlib.FUNC_DOC，避免前后端两套函数表对不上。
    """
    try:
        import exprlib
        return ok(funcs=exprlib.FUNC_DOC, count=len(exprlib.FUNC_DOC),
                  examples=getattr(exprlib, "FUNC_EX", {}), recipes=getattr(exprlib, "RECIPE", {}))
    except Exception as e:                                        # noqa: BLE001
        return fail_ex(e)


@app.post("/api/expr/check")
def expr_check():
    """表达式/规则语法体检。body: {text, mode: 'expr'|'rules'|'script'}

    mode=expr    一行表达式（字符串表达式节点）
    mode=rules   规则文本（规则引擎：条件 => 结果）
    mode=script  多语句脚本（列表达式：变量赋值 + 表达式）
    """
    import re as _re
    import exprlib
    body = request.get_json(force=True) or {}
    text = str(body.get("text") or "")
    mode = body.get("mode") or "expr"
    try:
        if mode == "rules":
            import pipeline
            rs = pipeline._parse_rules_text(text)
            return ok(count=len(rs), rules=[{"line": ln, "cond": c, "out": o} for c, o, ln in rs])
        if mode == "script":
            stmts = exprlib.split_statements(text)
            if not stmts:
                return fail("脚本是空的", 400)
            for st_, ln in stmts:
                m = exprlib._ASSIGN_RE.match(st_)
                exprlib.parse_expr(m.group(2) if m else st_, f"第 {ln} 行")
            refs = set()
            for st_, ln in stmts:
                m = exprlib._ASSIGN_RE.match(st_)
                try:
                    refs |= exprlib.collect_colrefs(exprlib.parse_expr(m.group(2) if m else st_))
                except Exception:                                 # noqa: BLE001
                    pass
            return ok(count=len(stmts), cols=sorted(refs))
        node = exprlib.parse_expr(text)
        return ok(cols=sorted(exprlib.collect_colrefs(node)))
    except exprlib.ExprError as e:
        return fail(str(e), 400)
    except Exception as e:                                        # noqa: BLE001
        return fail(f"{type(e).__name__}: {e}", 400)


@app.post("/api/wizard/scan")
def wizard_scan():
    """扫描目录里的表格文件。body: {dir, profile?}"""
    body = request.get_json(force=True) or {}
    try:
        files = _scan_dir(body.get("dir"))
    except Exception as e:
        return fail(str(e), 400)
    slots = (body.get("profile") or {}).get("slots") or []
    return ok(files=files, total=len(files), match=_auto_match(files, slots) if slots else {})


@app.post("/api/wizard/load")
def wizard_load():
    """批量载入选中的文件为表。body: {files:[{path,file,name}], renames?:{path:表名}}"""
    body = request.get_json(force=True) or {}
    picks = body.get("files") or []
    renames = body.get("renames") or {}
    if not picks:
        return fail("没有选择文件", 400)
    loaded, errs, frames = _batch_load(picks, renames)
    return ok(loaded=loaded, errors=errs, frames=frames,
              summary=f"成功 {len(loaded)} 张，失败 {len(errs)} 张")


@app.post("/api/wizard/sample")
def wizard_sample():
    """一键载入内置示例数据（零配置，用于没有数据也能试用）。

    IT-427：只载 `SAMPLE_FILES` 这两张 —— 原来是**扫目录**全导，目录里一旦有人落了别的表
        （临时导出、旧教程表），会被一并载进会话，表清单越滚越长。现在改成固定白名单。
    IT-431：`replace=True` ⇒ **幂等**。原来重复点「载入示例数据」会走到 `_register` 的
        `kk = key_1 / key_2` 递增分支，表清单里出现一堆 `xxx_1` 副本。
    """
    missing = [fn for fn in SAMPLE_FILES if not os.path.isfile(os.path.join(SAMPLE_DIR, fn))]
    if len(missing) == len(SAMPLE_FILES):
        return fail("示例数据目录为空：" + SAMPLE_DIR, 404)
    loaded, errs = [], []
    for fn in SAMPLE_FILES:
        fp = os.path.join(SAMPLE_DIR, fn)
        if not os.path.isfile(fp):
            if fn not in missing:
                missing.append(fn)
            continue
        try:
            with open(fp, "rb") as fh:
                content = fh.read()
            res = pipe.import_local_excel(content, fn, replace=True)
            loaded.append({"file": fn,
                           "name": res.get("name") if isinstance(res, dict) else fn,
                           "rows": (res or {}).get("rows") if isinstance(res, dict) else None})
        except Exception as e:
            errs.append({"file": fn, "error": str(e)[:200]})
    try:
        frames = pipe.available_frames()
    except Exception:
        frames = []
    return ok(loaded=loaded, errors=errs, frames=frames, missing=missing,
              summary=f"已载入示例数据 {len(loaded)} 张（重复载入为覆盖，不会生成副本）")


# ───── 加载方案 + 目录浏览（IT-306） ─────
# 用户要求：加载自己现有的表格要更方便，而且「加载配置能保存」——
#   不必每次打开都重新选一遍文件、重新认一遍表名。
# 一条「加载方案」= 数据目录 + 勾选的文件清单（含每个文件载入后的表名），
#   存成 configs/load_profiles/<id>.json，下次一键载入。
LOAD_PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "configs", "load_profiles")
_TABLE_EXT = (".xlsx", ".xls", ".xlsm", ".csv")


def _load_profile_files():
    """加载方案清单（configs/load_profiles/*.json），按最近使用时间倒序。"""
    os.makedirs(LOAD_PROFILE_DIR, exist_ok=True)
    out = []
    for fn in sorted(os.listdir(LOAD_PROFILE_DIR)):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(LOAD_PROFILE_DIR, fn), encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        picks = d.get("picks") or []
        out.append({"file": fn, "id": d.get("id", fn[:-5]), "name": d.get("name", fn[:-5]),
                    "dir": d.get("dir", ""), "note": d.get("note", ""),
                    "nFiles": len(picks), "picks": picks,
                    "createdAt": d.get("createdAt", ""),
                    "lastRunAt": d.get("lastRunAt", ""), "lastResult": d.get("lastResult", "")})
    out.sort(key=lambda x: (x.get("lastRunAt") or x.get("createdAt") or ""), reverse=True)
    return out


def _batch_load(picks, renames=None, replace=False):
    """按「磁盘路径清单」批量载入为表。wizard_load 与「一键加载方案」共用。"""
    renames = renames or {}
    loaded, errs = [], []
    for f in picks:
        fp = f.get("path") or ""
        try:
            if not fp or not os.path.isfile(fp):
                raise FileNotFoundError(fp or "（路径为空）")
            with open(fp, "rb") as fh:
                content = fh.read()
            nm = renames.get(fp) or f.get("name") or os.path.splitext(f.get("file") or "表")[0]
            res = pipe.import_local_excel(content, f.get("file") or nm, replace=replace)
            loaded.append({"file": f.get("file"), "path": fp,
                           "name": res.get("name") if isinstance(res, dict) else nm,
                           "rows": (res or {}).get("rows") if isinstance(res, dict) else None})
        except Exception as e:
            errs.append({"file": f.get("file") or fp, "error": str(e)[:200]})
    try:
        frames = pipe.available_frames()
    except Exception:
        frames = []
    return loaded, errs, frames


def _norm_base(p) -> str:
    """路径尾部规范化（IT-327 跨平台）。

    ⚠ 原来各处写的是 `rstrip("/")` —— 只去正斜杠。Windows 用户选目录时拿到的是
      `D:\\数据\\`（反斜杠结尾），去不掉 → 拼出来是 `D:\\数据\\/本地数据文件/…` 这种混合写法。
      Windows API 多半能容忍，但 glob / Path 在某些情况下会翻车，统一在这里收口。
    ⚠ 盘根要特殊处理：`D:\\` 不能退化成 `D:` —— 在 Windows 上 `D:` 表示"该盘当前目录"，
      跟盘根不是一回事。
    """
    s = str(p or "").strip()
    if not s:
        return ""
    if len(s) in (2, 3) and len(s) >= 2 and s[1] == ":" and (len(s) == 2 or s[2] in "/\\"):
        return s[0].upper() + ":\\"
    return s.rstrip("/\\")


def _win_drives() -> list:
    """Windows 上列出可用盘符（IT-327）。

    背景：用户在 Windows 上要把数据根目录改到 D 盘，而目录浏览器是从「家目录」逐层往下走的
    —— 没有盘符入口就永远到不了别的盘（"改路径改不过去"）。非 Windows 返回空列表，前端不显示。
    """
    if os.name != "nt":
        return []
    import string
    out = []
    for ch in string.ascii_uppercase:
        d = ch + ":\\"
        try:
            if os.path.exists(d):
                out.append({"name": ch + ": 盘", "path": d})
        except OSError:
            continue
    return out


@app.get("/api/local/list")
def local_list():
    """目录浏览（IT-306）：让用户点选目录/文件，不必手打长路径。
    只返回「子目录名 + 表格文件名（含大小/时间）」，不返回任何文件内容；服务仅监听本机。
    IT-327：额外返回 drives（Windows 盘符列表），让用户能跳到别的盘。"""
    raw = (request.args.get("path") or "").strip()
    home = os.path.expanduser("~")
    path = os.path.abspath(os.path.expanduser(raw or home)) if raw else os.path.abspath(home)
    # IT-333：粘进来的可能是一个**文件**路径（用户从别处复制了 xxx.xlsx）→ 退到它所在目录，
    #   而不是甩一句「目录不存在」。
    if raw and os.path.isfile(path):
        path = os.path.dirname(path)
    if not os.path.isdir(path):
        return fail("目录不存在或不可读：" + path, 400)
    dirs, files = [], []
    try:
        names = sorted(os.listdir(path))
    except PermissionError:
        return fail("没有权限读取该目录：" + path, 400)
    for nm in names:
        if nm.startswith("."):
            continue                      # 隐藏文件/目录不列（.git、.DS_Store 等）
        fp = os.path.join(path, nm)
        try:
            if os.path.isdir(fp):
                dirs.append({"name": nm, "path": fp})
            elif nm.lower().endswith(_TABLE_EXT):
                st = os.stat(fp)
                files.append({"name": nm, "path": fp, "size": st.st_size, "mtime": st.st_mtime})
        except OSError:
            continue
    files.sort(key=lambda x: x["mtime"], reverse=True)
    parent = os.path.dirname(path)
    return ok(path=path, parent=(parent if parent != path else ""), home=home,
              dirs=dirs, files=files, drives=_win_drives())


@app.get("/api/load/profiles")
def load_profiles_list():
    """加载方案清单。"""
    try:
        return ok(profiles=_load_profile_files(), dir=LOAD_PROFILE_DIR)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/load/profiles/save")
def load_profiles_save():
    """保存/覆盖一条加载方案。body: {file?, profile:{id,name,dir,picks,note}}"""
    body = request.get_json(force=True) or {}
    prof = body.get("profile") or {}
    picks = [x for x in (prof.get("picks") or []) if x and x.get("path")]
    if not picks:
        return fail("这个方案里还没有文件 —— 先扫描目录并勾选要用的表", 400)
    pid = re.sub(r"[^\w\u4e00-\u9fa5-]+", "_", str(prof.get("id") or prof.get("name") or "profile")).strip("_") or "profile"
    fn = (body.get("file") or (pid + ".json")).strip()
    if not fn.endswith(".json"):
        fn += ".json"
    old = {}
    fp = os.path.join(LOAD_PROFILE_DIR, os.path.basename(fn))
    if os.path.isfile(fp):
        try:
            with open(fp, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}
    data = {
        "id": prof.get("id") or old.get("id") or pid,
        "name": prof.get("name") or old.get("name") or pid,
        "note": prof.get("note", old.get("note", "")),
        "dir": prof.get("dir", old.get("dir", "")),
        "picks": picks,
        "createdAt": old.get("createdAt") or datetime.now().isoformat(timespec="seconds"),
        "lastRunAt": old.get("lastRunAt", ""),
        "lastResult": prof.get("lastResult", old.get("lastResult", "")),
    }
    try:
        os.makedirs(LOAD_PROFILE_DIR, exist_ok=True)
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return ok(file=os.path.basename(fn), profiles=_load_profile_files())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/load/profiles/delete")
def load_profiles_delete():
    """删除一条加载方案（只删方案配置，不动用户的表格文件）。body: {file}"""
    body = request.get_json(force=True) or {}
    fn = os.path.basename((body.get("file") or "").strip())
    if not fn.endswith(".json"):
        return fail("方案文件名不对", 400)
    fp = os.path.join(LOAD_PROFILE_DIR, fn)
    try:
        if os.path.isfile(fp):
            os.remove(fp)
        return ok(profiles=_load_profile_files())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/load/profiles/run")
def load_profiles_run():
    """按方案一键载入。body: {file} 或 {picks:[{path,file,name}]}"""
    body = request.get_json(force=True) or {}
    picks = [x for x in (body.get("picks") or []) if x and x.get("path")]
    fn = os.path.basename((body.get("file") or "").strip())
    fp = os.path.join(LOAD_PROFILE_DIR, fn) if fn else ""
    if not picks and fn:
        if not os.path.isfile(fp):
            return fail("方案不存在：" + fn, 400)
        try:
            with open(fp, encoding="utf-8") as f:
                picks = [x for x in (json.load(f).get("picks") or []) if x and x.get("path")]
        except Exception as e:
            return fail_ex(e)
    if not picks:
        return fail("这个方案里还没有文件", 400)
    # IT-306：一键载入方案时同名覆盖 —— 点几次都只有这一批表，不会越点越多
    loaded, errs, frames = _batch_load(picks, replace=True)
    # 回写「上次加载」状态，方案列表上能看出最近什么时候用过、结果如何
    if fn and os.path.isfile(fp):
        try:
            with open(fp, encoding="utf-8") as f:
                d = json.load(f)
            d["lastRunAt"] = datetime.now().isoformat(timespec="seconds")
            d["lastResult"] = "成功 %d 张%s" % (len(loaded), ("，失败 %d 张" % len(errs)) if errs else "")
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    missing = [e for e in errs if "No such file" in e.get("error", "") or "找不到" in e.get("error", "") or "路径为空" in e.get("error", "")]
    return ok(loaded=loaded, errors=errs, frames=frames, profiles=_load_profile_files(),
              summary="成功 %d 张，失败 %d 张" % (len(loaded), len(errs)),
              missing=len(missing))



# ───── 第7批·统一脚本库（人人可用的可视化脚本库，IT-180/181/182） ─────
@app.get("/api/slib/cats")
def slib_cats_get():
    """IT-381：脚本分类（用户自己配、自己改名，落 configs/scripts.json）。"""
    try:
        return ok(**slib.load_cats())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/slib/cats/save")
def slib_cats_save():
    """IT-381：保存脚本分类。body: {cats:[{key,name}], assign:{脚本名:key}}

    IT-432（与数据源配置同一病根）：**不加判断地接受空快照** 会让一份好配置被静默抹掉。
    实测（2026-10-01）`configs/scripts.json` 从「6 个分类 + 全部分配」变成
    `{"cats": [], "assign": {}}` —— 成因就是「页面还没把分类载回来就点了保存」这类时序事故，
    而它是**随包发布**的文件，装到用户机上就是「脚本库一个分类都没有」。故同样拒掉空覆盖。
    """
    body = request.get_json(force=True) or {}
    try:
        cats = body.get("cats") or []
        assign = body.get("assign") or {}
        if not cats:
            try:
                cur = slib.load_cats() or {}
            except Exception:
                cur = {}
            n_c = len(cur.get("cats") or [])
            n_a = len(cur.get("assign") or {})
            if n_c or n_a:
                return fail("这份分类是空的，而现有配置有 %d 个分类、%d 条脚本归属 —— 已拒绝覆盖，"
                            "免得把它们清掉。（若是页面还没载入完就点了保存，刷新一下重试即可）"
                            % (n_c, n_a), 400)
        return ok(**slib.save_cats(cats, assign))
    except Exception as e:
        return fail_ex(e)


@app.get("/api/slib")
def slib_list():
    """脚本库清单：扫描 scripts/lib/（参数化脚本，含签名参数）+ user_scripts/（遗留子进程脚本）。"""
    try:
        return ok(scripts=slib.list_scripts(), token=slib.token_status())
    except Exception as e:
        return fail_ex(e)


@app.get("/api/slib/code")
def slib_code():
    name = (request.args.get("name") or "").strip()
    lib = (request.args.get("lib") or "1") != "0"
    if not name:
        return fail("脚本名不能为空", 400)
    try:
        return ok(name=name, lib=lib, code=slib.code_of(name, lib), **slib.backup_info(name, lib))
    except FileNotFoundError:
        return fail("脚本不存在", 404)
    except Exception as e:
        return fail_ex(e)


@app.post("/api/slib/run")
def slib_run():
    """运行脚本库脚本：带参数 + 可选输入表 → 结果注册为内存新表并返回预览。
    body: {name, params?, table?, result_name?}"""
    body = request.get_json(force=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return fail("脚本名不能为空", 400)
    try:
        # IT-321：preview=true → 只算不注册（画布「引用工具库脚本」的运行预览，不往内存表塞临时结果）
        res = slib.run_script(name, params=body.get("params") or {},
                              table=(body.get("table") or "").strip() or None,
                              result_name=(body.get("result_name") or "").strip() or None,
                              register=not (body.get("preview") or False),
                              overwrite=bool(body.get("overwrite")))
        return ok(**res, frames=pipe.available_frames())
    except TimeoutError as e:
        return fail(str(e), 400)
    except PermissionError as e:
        return fail(str(e), 403)
    except Exception as e:
        import traceback as _tb
        _tb.print_exc()
        return fail(str(e), 400)


@app.post("/api/slib/run_code")
def slib_run_code():
    """IT-402：工具页「写代码调用」—— 用户直接写 result = lib.<脚本>(...)，与 notebook 写法一致。
    body: {code, result_name?, overwrite?, preview?}"""
    body = request.get_json(force=True) or {}
    try:
        res = slib.run_code(body.get("code") or "",
                            result_name=(body.get("result_name") or "").strip() or None,
                            register=not (body.get("preview") or False),
                            overwrite=bool(body.get("overwrite")))
        return ok(**res, frames=pipe.available_frames())
    except TimeoutError as e:
        return fail(str(e), 400)
    except Exception as e:
        import traceback as _tb
        _tb.print_exc()
        return fail(str(e), 400)


def _slib_local_unlocked():
    """IT-373：本机直连（127.0.0.1 / ::1）视为已解锁，跳过编辑口令校验。

    这些脚本本就是本机代码、用户自己也经常调整，本机保存不该每次输口令。
    ⚠ 关键是不能让"撤掉前端口令框"变成绝路：口令一旦设过**没有清除入口**，
       若前端不再传 token，就会永远 403 且界面上再无处可输入 → 彻底改不了代码。
    ⇒ 本机放行；其它机器访问仍走原口令校验（不降低远程场景的安全性）。
    """
    try:
        return request.remote_addr in ("127.0.0.1", "::1", "")
    except Exception:
        return False


@app.post("/api/slib/pwd")
def slib_pwd():
    """设置编辑口令（存 scripts/lib/.editor_token）。首次设口令用。"""
    body = request.get_json(force=True) or {}
    try:
        slib.set_token(body.get("token") or "")
        return ok(token=slib.token_status())
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/slib/save")
def slib_save():
    """保存写回脚本内容。IT-232：先语法校验，通过才落盘；覆盖前留上一版备份。
    IT-373：本机直连免口令（见 _slib_local_unlocked）。"""
    body = request.get_json(force=True) or {}
    try:
        slib.save_code((body.get("name") or "").strip(), body.get("code") or "",
                       token=body.get("token") or "", lib=bool(body.get("lib", True)),
                       bypass=_slib_local_unlocked())
        return ok(token=slib.token_status())
    except PermissionError as e:
        return fail(str(e), 403)
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/slib/rename")
def slib_rename():
    """IT-395：给脚本改名 —— 改 scripts/lib/ 下的文件名，并同步系统里所有引用它的地方。

    脚本名在本项目是"主键"。v750（IT-456）起记着它的地方只剩三处：
      ① 口径注册表 scripts/lib/_registry.json（calibers[*].script）—— 口径映射
      ② scripts/lib 内脚本互调（_cal("脚本") / lib_impl("脚本.py"）
      ③ 分类配置 configs/scripts.json 的 assign 键
    （编排 pipeline.py 与报表 reporter.py 自 v750 起**按口径键**取实现 ——
      代码里不再出现脚本文件名 ⇒ 改名不用再动任何 .py。）
    手工改必漏 ⇒ 一次改干净，改前自动备份到 backup/改名备份_时间戳/。
    IT-373：本机直连免口令。
    """
    body = request.get_json(force=True) or {}
    try:
        return ok(**slib.rename_script((body.get("old") or "").strip(),
                                       (body.get("new") or "").strip(),
                                       token=body.get("token") or "",
                                       bypass=_slib_local_unlocked()))
    except PermissionError as e:
        return fail(str(e), 403)
    except FileNotFoundError as e:
        return fail(str(e), 404)
    except Exception as e:
        return fail(str(e), 400)


@app.get("/api/slib/refs")
def slib_refs():
    """IT-334：脚本源码里引用的「项目内真实实现」清单（薄壳脚本 → 真正干活的函数在哪）。

    只有定位信息，不含源码 —— 源码走 /api/slib/impl 单独取（点哪条取哪条）。
    """
    name = (request.args.get("name") or "").strip()
    lib = request.args.get("lib", "1") != "0"
    try:
        return ok(refs=slib.refs_of(name, lib))
    except FileNotFoundError:
        return fail("找不到脚本：" + name, 404)
    except Exception as e:
        return fail(str(e), 400)


@app.get("/api/slib/impl")
def slib_impl():
    """IT-334：取某条「真实实现」的源码。ref 形如 analyzer.process_visit_log。"""
    ref = (request.args.get("ref") or "").strip()
    try:
        depth = int(request.args.get("depth", "1"))
    except Exception:
        depth = 1
    try:
        return ok(**slib.impl_of(ref, depth=depth))
    except FileNotFoundError as e:
        return fail(str(e), 404)
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/slib/impl/save")
def slib_impl_save():
    """IT-334：把「真实实现」的新源码写回它原本所在的文件。IT-373：本机直连免口令。

    只替换该函数的行区间，写前逐行核对 + 语法校验 + 自动备份 <文件>.bak。
    body: {ref, source, token, expect}
    """
    body = request.get_json(force=True) or {}
    try:
        return ok(**slib.save_impl((body.get("ref") or "").strip(), body.get("source") or "",
                                   token=body.get("token") or "", expect=body.get("expect"),
                                   bypass=_slib_local_unlocked()))
    except PermissionError as e:
        return fail(str(e), 403)
    except FileNotFoundError as e:
        return fail(str(e), 404)
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/slib/restore")
def slib_restore():
    """IT-232：把脚本还原到上一版备份。IT-373：本机直连免口令。body: {name, token, lib?}"""
    body = request.get_json(force=True) or {}
    try:
        slib.restore_code((body.get("name") or "").strip(),
                          token=body.get("token") or "", lib=bool(body.get("lib", True)),
                          bypass=_slib_local_unlocked())
        return ok(token=slib.token_status())
    except PermissionError as e:
        return fail(str(e), 403)
    except Exception as e:
        return fail(str(e), 400)



@app.post("/api/split/probe")
def split_probe():
    """Review(v665)：只看不导入——返回文件里的 Sheet 清单（名称 / 行列 / 前几列）。
    此前多 Sheet 的 Excel 只静默导入第 1 张表，用户以为整本都进来了（后面分析/拆分全是错的）。
    现在前端先探测，>1 个 Sheet 就弹出来让用户勾选。"""
    raw = request.files.get("file")
    if raw is None:
        return fail("缺少文件（字段名 file）", 400)
    try:
        return ok(**pipe.probe_local_file(raw.read(), raw.filename or "导入表"))
    except Exception as e:
        return fail_ex(e)


@app.post("/api/split/import")
def split_import():
    """接收本地 Excel/CSV 文件，解析为一张新表供拆分/拼接/浏览。"""
    raw = request.files.get("file")
    if raw is None:
        return fail("缺少文件（字段名 file）", 400)
    try:
        sheets_arg = (request.form or {}).get("sheets") or (request.form or {}).get("sheet")
        res = pipe.import_local_excel(
            raw.read(), raw.filename or "导入表",
            sheet=(request.form or {}).get("sheet"),
            sheets=([x for x in (sheets_arg or "").split("\u0001") if x] if sheets_arg else None))
        return ok(frame=res, frames=pipe.available_frames())
    except Exception as e:
        return fail_ex(e)


# ───────────────────────── 计算轨道系统（轨道1=原始拼接表 · 轨道2=分类统计 · 轨道3=临时轨道） ─────────────────────────
@app.get("/api/track/state")
def track_state():
    """返回各轨道当前状态（表名/行列数/列名/分类列）。"""
    try:
        return ok(**pipe.track_state())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/track/preview")
def track_preview():
    """预览某轨道表（前 n 行），可按列排序。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.track_preview(body.get("track"), n=int(body.get("n", 50)),
                                       sort_col=body.get("sort_col"),
                                       sort_asc=body.get("sort_asc", True)))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/track/start")
def track_start():
    """开始分类统计计算：对源表某列去重得到分类列，放入轨道2。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.track_start_category(body.get("source_table"), body.get("category_col")))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/track/aggregate")
def track_aggregate():
    """从轨道1/3 按分类聚合/统计，结果拼接至轨道2。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.track_aggregate(body.get("src_track"),
                                         body.get("cat_col"), body.get("methods") or []))
    except Exception as e:
        # IT-450：此前这里是「fail(str(e) + "\n" + <堆栈文本>, 400)」—— 全项目唯一一处把
        #   **完整堆栈**直接返给前端的接口（v665 那次「29 处裸堆栈出口收敛成 fail_ex」漏网了这一处）。
        #   两个坏处：① 用户看到一长串 Python 堆栈，完全不知道该怎么办；② 堆栈里带服务器绝对路径
        #   （/Users/…），等于把本机目录结构暴露给使用者。改走统一出口 fail_ex：
        #   业务异常 → 400 + 中文人话；意外异常 → 只给摘要，堆栈只进服务端日志。
        #   ⚠ 这条注释**特意不写出那个「取堆栈文本」的函数名** —— 回归 verify_it448_451.cjs 里有一条
        #     源码级断言正是按那个词扫这一段；注释里带上它会把断言弄红（自己制造的假阳性，v744 实测踩过一次）。
        return fail_ex(e, 400)


@app.post("/api/track/calc")
def track_calc():
    """轨道2 列间方法计算（基于现有列套方法）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.track_calc(body.get("methods") or []))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/track/load")
def track_load():
    """载入临时轨道（轨道3）。"""
    body = request.get_json(force=True) or {}
    try:
        return ok(**pipe.track_load(body.get("table")))
    except Exception as e:
        return fail(str(e), 400)


@app.post("/api/track/remove")
def track_remove():
    """关闭临时轨道（轨道3）。"""
    try:
        return ok(**pipe.track_remove())
    except Exception as e:
        return fail_ex(e)


@app.post("/api/track/export")
def track_export():
    """导出某轨道表全量数据：tsv/csv 返回文本，xlsx 返回文件流。"""
    body = request.get_json(force=True) or {}
    try:
        res = pipe.track_export(body.get("track"), fmt=body.get("fmt", "tsv"))
        if "path" in res:
            return send_file(res["path"], as_attachment=True, download_name=res["filename"])
        return ok(**res)
    except Exception as e:
        return fail(str(e), 400)


@app.get("/download/<path:filename>")
def download(filename):
    dirpath = request.args.get("dir")
    if not dirpath:
        return fail("缺少 dir 参数", 400)
    dirpath = os.path.abspath(dirpath)
    base = os.path.abspath(cfg.OUTPUT_BASE)
    if not dirpath.startswith(base + os.sep) and dirpath != base:
        return fail("输出目录未授权", 403)
    return send_from_directory(dirpath, filename, as_attachment=True)


# ═══════════════════════════════════════════════════════════════════════════
# Excel 批量工具（原独立项目「拆分工具」）—— v660 完整迁移
#   原项目是独立 Flask 应用（端口 5001），做的是**文件级**批处理：
#   上传 / 本地缓存复用、按分类单 Sheet 拆分、按分类多 Sheet 拆分、固定行数拆分、
#   文件夹 / ZIP 多表合并、公式保留策略、拆分配置复用、进度与停止、批量下载、运行日志。
#   （本系统第 5 步「拆分」是**内存表**版；两者互补：先在这里把文件整理干净，再进系统分析。）
#   迁移方式：整体作为「子应用」挂到 /excel（werkzeug DispatcherMiddleware），
#   工具源码保持原样，仅两处适配：① flask-cors 降级为可选依赖（同源不需要）
#   ② 授权校验默认关闭（原工具用于对外分发，并入本系统后无需自己给自己发授权）。
#   入口：顶栏「8 批量」；也可直接访问 http://127.0.0.1:5002/excel/
# ═══════════════════════════════════════════════════════════════════════════
XLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "xls_tool")


class _SubAppRootFix(object):
    """DispatcherMiddleware 会把 '/excel'（无尾斜杠）剥成空路径，子应用会 404；这里补成 '/'。"""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        if environ.get("PATH_INFO", "") == "":
            environ["PATH_INFO"] = "/"
        return self.wsgi_app(environ, start_response)


def _mount_xls_tool(flask_app):
    """挂载 Excel 批量工具。失败只提示，绝不影响主系统启动。"""
    if not os.path.isdir(XLS_DIR):
        print("[xls_tool] 未找到 xls_tool 目录，跳过挂载")
        return
    try:
        from werkzeug.middleware.dispatcher import DispatcherMiddleware
        if XLS_DIR not in sys.path:
            sys.path.insert(0, XLS_DIR)          # 工具内是绝对导入（from core import *），需在其根目录
        import importlib
        xls_core = importlib.import_module("core")
        xls_routes = importlib.import_module("routes")
        if not getattr(xls_core, "_routes_registered", False):
            xls_routes.register_routes(xls_core.app)
            xls_core._routes_registered = True
        # 子应用是独立的 Flask 实例，它的 debug=False → Jinja 默认**永久缓存模板**，
        # 改了 xls_tool/templates/*.html 也不会生效（主系统的 debug 不会传染过来）。打开自动重载。
        xls_core.app.config["TEMPLATES_AUTO_RELOAD"] = True
        xls_core.app.jinja_env.auto_reload = True
        flask_app.wsgi_app = DispatcherMiddleware(
            flask_app.wsgi_app, {"/excel": _SubAppRootFix(xls_core.app)}
        )
        _p = os.environ.get("WB_PORT", "5002")
        print("[xls_tool] Excel 批量工具已挂载 → http://127.0.0.1:%s/excel/" % _p)
    except Exception as e:
        print("[xls_tool] 挂载失败（主系统不受影响）：%s: %s" % (type(e).__name__, e))


_mount_xls_tool(app)


if __name__ == "__main__":
    # 端口默认 5002（特意用 WB_ 前缀而不是通用 PORT，避免被环境里无关的 PORT=5010 拉成多个端口）。
    # 「启动.py / 启动.command / 启动.bat」一键启动时会传 WB_PORT（自动避让被占用的端口）与 WB_DEBUG=0（关调试重载，双击启动更干净）。
    _port = int(os.environ.get("WB_PORT", "5002"))
    _debug = os.environ.get("WB_DEBUG", "1").strip().lower() not in ("0", "false", "no", "off")
    try:
        app.run(debug=_debug, threaded=True, host="127.0.0.1", port=_port)
    except KeyboardInterrupt:
        pass
    finally:
        # ⚠ Windows 上按 Ctrl+C / 关窗口时，控制台会看到一坨红字：
        #     Fatal Python error: _enter_buffered_busy: could not acquire lock for
        #     <_io.BufferedWriter name='<stderr>'> at interpreter shutdown, possibly due to daemon threads
        #   成因：本系统有若干**守护线程**在跑（werkzeug 每个请求一个线程，threaded=True；
        #   还有拆分/合并任务、脚本执行、备份轮转），退出瞬间只要有一个还在往 stderr 写，
        #   就撞上主线程正在收尾的 stdio 缓冲锁 → 解释器 finalize 阶段直接 Fatal。
        #   **它无害**（进程本来就要退了、数据早落盘了），但用户会以为程序崩了。
        #   处置：先把缓冲刷干净，再跳过 finalize 直接退 —— 干净退出，不再有那行红字。
        #   安全性：配置/结果都是请求内**同步落盘**（Flask 响应返回前已写完），
        #   退出时不存在"写到一半"的关键数据；备份轮转那些后台活丢了也无妨。
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(0)