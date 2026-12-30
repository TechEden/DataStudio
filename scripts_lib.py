# -*- coding: utf-8 -*-
"""第7批·脚本库（IT-180/181/182）后端。

统一脚本库：所有「能出表」的脚本收进 scripts/lib/ 下，每个 .py 约定义：

    def run(df=None, *, 从=..., 到=..., 分组列=..., 阈值=...) -> df:

约定：
  - 第一个形参 `df`（或无名位置参）＝输入表；可留 default None（＝不强依赖输入表）。
  - 其余形参＝可改参数，类型注解决定前端生成什么输入框：
        bool → 勾选框；int → 整数框；float → 数字框；date/日期 → 日期框；
        Literal[...] 或 带 choices 元组默认值 → 下拉；其余 → 文本框。
  - 函数返回要么是 DataFrame，要么是 (DataFrame, 结果说明字符串)。
  - 运行结果注册为内存新表（名列 `lib_xxx`，可自动/手动命名），供整合/可视化/拆分等复用。

权限（轻口令）：编辑 / 保存写回需要口令；查看、填参数、运行出表不设限。
口令存本地文件 scripts/.editor_token；文件不存在视为「未设锁」（本地直跑，默认放开）。

遗留 user_scripts/ 仍按子进程原样运行（不作为参数脚本），只列在清单里兼容。
"""
import os
import re
import io
import sys
import json
import types
import contextlib
import threading
import traceback
from datetime import date, datetime, time as dtime


def _project_dir():
    return os.path.dirname(os.path.abspath(__file__))


LIB_DIR = os.path.join(_project_dir(), "scripts", "lib")
# v748（IT-455）：`user_scripts/` 已退役 —— 与 `scripts/lib/` 合并为**单一「脚本包」**。
#   常量保留（不删）：`_rename_script` 的引用追溯、`_module_pyfile` 的模块解析都访问它，
#   且两处分别在 try/except 与 os.path.isfile 保护下，目录不存在也安全。
LEGACY_DIR = os.path.join(_project_dir(), "user_scripts")
TOKEN_FILE = os.path.join(LIB_DIR, ".editor_token")

MAX_RUN_SEC = 600
MAX_RESULT_ROWS_GUARD = 2000000


def _ensure_dirs():
    # v748：不再创建 user_scripts/ —— 该目录已退役，脚本库只剩唯一目录 scripts/lib/
    os.makedirs(LIB_DIR, exist_ok=True)


# ────────────────────────── 类型/注解 → 参数元信息 ──────────────────────────
_KIND_ALIAS = {
    "bool": "bool", "int": "int", "float": "float", "str": "str",
    "date": "date", "datetime": "date",
}


def _annot_kind(annot):
    """把类型注解映射成前端表单种类。返回 (kind, choices)。"""
    choices = None
    if annot in (str, int, float, bool):
        return _KIND_ALIAS.get(getattr(annot, "__name__", "")), choices
    # Literal[...] → 枚举下拉
    if getattr(annot, "__name__", "") == "Literal":
        try:
            n = list(getattr(annot, "__args__", []) or [])
            if n:
                return "select", [str(x) for x in n]
        except Exception:
            pass
    if annot in (date, datetime, dtime):
        return "date", choices
    if getattr(annot, "__name__", "") in ("DataFrame", "Optional"):
        return "df", choices
    return "str", choices


def _default_kind(v):
    if v is None:
        return "str", None
    # 默认值为集合/元组 → 下拉候选
    if isinstance(v, (list, tuple)) and v:
        return "select", [str(x) for x in v]
    if isinstance(v, bool):
        return "bool", None
    if isinstance(v, int):
        return "int", None
    if isinstance(v, float):
        return "float", None
    if isinstance(v, (date, datetime, dtime)):
        return "date", None
    return "str", None


def _jsonable(v):
    """把签名里的默认值转成「前端能直接用」的字面量。

    ⚠ IT-333 修（真 bug）：`date(2025, 1, 1)` 这类默认值原先原样塞进 JSON，
    flask 会把 date 序列化成 RFC822 字符串 "Wed, 01 Jan 2025 00:00:00 GMT"，
    前端 `<input type="date">` 拿它当 value → 浏览器报
      The specified value "Wed, 01 Ja" does not conform to the required format, "yyyy-MM-dd"
    并且日期框实际是空的（用户以为「默认值丢了」）。统一在这里转成 "YYYY-MM-DD"。
    """
    if v is None:
        return None
    if isinstance(v, (date, datetime, dtime)):
        return str(v)[:10]
    if isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def _coerce(kind, raw):
    if raw is None or raw == "":
        return None
    if kind == "bool":
        return str(raw).lower() in ("1", "true", "yes", "on", "是", "√")
    if kind == "int":
        return int(str(raw).replace(",", ""))
    if kind == "float":
        return float(str(raw).replace(",", ""))
    if kind == "date":
        return str(raw)[:10]
    return str(raw)


def introspect_file(path):
    """导入单个 .py 的 run 签名。返回 {params:[...]} 或 None（没有 run）。"""
    src = _read(path)
    if not src:
        return None
    ns = {"__name__": "__lib_scan_check__"}
    try:
        exec(compile(src, path, "exec"), ns)
    except Exception:
        return {"params": [], "broken": True, "broken_err": traceback.format_exc(limit=3)}
    fn = ns.get("run")
    if not callable(fn):
        return None
    try:
        import inspect
        sig = inspect.signature(fn)
        params = []
        for i, (name, p) in enumerate(sig.parameters.items()):
            if p.kind == p.VAR_KEYWORD:
                continue
            if name == "df" or (i == 0 and p.kind == p.POSITIONAL_OR_KEYWORD):
                params.append({"name": name, "role": "input", "required": p.default is p.empty,
                               "kind": "df"})
                continue
            ann = p.annotation if p.annotation is not p.empty else None
            has_default = p.default is not p.empty and p.default is not None
            dft = (p.default if has_default else None)
            if ann is not None:
                kind, choices = _annot_kind(ann)
            else:
                # 无注解：按默认值类型启发式兜底
                kind, choices = _default_kind(dft)
                if choices:
                    kind = "select"
            if kind == "str" and has_default and isinstance(dft, (list, tuple)) and dft:
                kind, choices = "select", list(dft)
            # IT-397：**显式写 `= None` 也是"有默认值"，应算可选**。
            #   本项目脚本一律用 `=None` 表示"不填就不过滤 / 走全量"（内部自己 `if x:` 处理），
            #   原来按 `dft is None` 判必填，会把「一线拜访 / 公开招投标 / 商机表 / 有效拜访 /
            #   月均拜访分类 / 客户指标 / 拜访清洗…」的日期与可选参数全标成红星 ——
            #   用户界面上看到"必填"，其实根本不用填（实测 8 个脚本中招）。
            required = p.default is p.empty
            params.append({
                "name": name, "role": "param",
                "kind": kind or "str", "choices": choices or None,
                "required": required,
                # IT-333：默认值统一转成 JSON 安全字面量（date → "YYYY-MM-DD"），
                #   否则前端 date 输入框拿到 RFC822 串既报警告又显示空。
                "default": (_jsonable(dft) if not isinstance(dft, (list, tuple)) else None),
                "help": (dft if has_default and isinstance(dft, str) and False else None),
            })
        # IT-378：脚本可声明「原函数名/原口径名」—— 中文名是后起的，用户要能对照回原名。
        #   写法（模块级常量，str 或 list[str]）：
        #       CALIBER = "process_visit_log"
        #       CALIBER = ["account_dict", "business_dict"]
        try:
            _cal = ns.get("CALIBER")
        except Exception:
            _cal = None
        if isinstance(_cal, (list, tuple)):
            _cal = [str(x) for x in _cal if str(x).strip()] or None
        elif _cal is not None:
            _cal = str(_cal).strip() or None
        return {"params": params, "caliber": _cal}
    except Exception:
        return {"params": [], "broken": True, "broken_err": traceback.format_exc(limit=3)}


def _read(path):
    try:
        with io.open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None


# 目录扫描缓存：只对 mtime 变化的脚本重新 introspect（read+compile 较慢），
# 其余直接复用上次签名，避免每次 /api/slib 全量重扫造成工具页加载卡顿。
_SCAN_CACHE = {}


def _scan_lib_dir():
    _ensure_dirs()
    out = []
    for fn in sorted(os.listdir(LIB_DIR)):
        if not fn.endswith(".py"):
            continue
        p = os.path.join(LIB_DIR, fn)
        stem = fn[:-3]
        mtime = os.path.getmtime(p)
        cached = _SCAN_CACHE.get(fn)
        if cached is not None and cached[0] == mtime:
            sig = cached[1]
        else:
            sig = introspect_file(p) or {}
            _SCAN_CACHE[fn] = (mtime, sig)
        out.append({
            "name": fn, "stem": stem, "lib": True, "legacy": False,
            "mtime": mtime,
            "params": sig.get("params", []),
            "caliber": sig.get("caliber"),
            "broken": sig.get("broken", False),
            "broken_err": sig.get("broken_err", ""),
        })
    return out


# ─────────────────────────────────────────────────────────────────────────────
# v748（IT-455）：`user_scripts/` 目录**已退役**。
#   由来 —— 它是项目**最早**放脚本的地方（脚本按子进程「原样跑」，不做参数表单）；
#   后来 IT-180/181/182 建了规范脚本库 `scripts/lib/`（每脚本一个 run 签名，前端按注解
#   自动生成参数表单）。规范库建成后，旧目录里只剩 3 个**内置工具的引擎实现**
#   （它们是被工具调用、不属于「参数脚本」），就一直留着兼容。
#   现状 —— 那 3 个内置工具（拜访处理 / 宽表拼接 / 客情拜访匹配）已由用户 2026-10-04
#   确认整条退役（已改用自建 VBA），引擎脚本已移出工作区。
#   ⇒ 两个目录合并为**单一「脚本包」`scripts/lib/`**：这就是用户要的
#     「所有脚本放一个文件夹，删了就没了、加了就出现」。
#   ⚠ `_LEGACY_KINDS`（IT-309 的观感标注）随之删除 —— 它标注的正是那 3 个已归档脚本。
# ─────────────────────────────────────────────────────────────────────────────


def _scan_legacy():
    """v748：`user_scripts/` 已退役，恒返回空列表（不再扫描任何遗留目录）。"""
    return []


def list_scripts():
    """脚本库清单 = **唯一目录** `scripts/lib/`（脚本包）的内容。

    目录里有什么就列什么 ⇒ 「删即消失、新增即出现」天然成立。
    """
    return _scan_lib_dir()


# ══════════════════════════════════════════════════════════════════════════════
# IT-381：脚本「分类」—— 用户自己配、自己改名，落在 configs/scripts.json
#   用户 2026-09-27：「脚本库的分类要自己配置、还要可以重命名，最后这个要放入配置文件中」；
#                    「派生现在就剩 1 个脚本了，以后就没有派生这么一说了，就都叫脚本了，
#                      只不过我自己想分类。」
#   ⇒ 不再有「派生 / 库脚本 / 遗留」这种内置分组；分组完全由下面这份配置决定。
#   结构：{"cats":[{"key":"c1","name":"拜访类"}], "assign":{"拜访清洗.py":"c1"}}
# ══════════════════════════════════════════════════════════════════════════════
CATS_FILE = os.path.join(_project_dir(), "configs", "scripts.json")


def script_catalog(assign=None, cats=None):
    """脚本目录（**只读参考**）：每个脚本 → 原函数名 / 来源目录 / 归到哪一类。

    IT-384：给 JSON 配置编辑器当"字典"用 —— 中文文件名是后起的，原函数名才是用户认得的那个，
    摆在一起才知道「哪个文件 = 原来哪个方法」。保存时会被忽略（只写 cats / assign）。
    IT-392：`cat` **直接给分类的中文名**（用户 2026-09-27：「里面的 cat 是不是就显示我看到的这个
    分类中文就行」）—— 不再让他看 key 代号。
    """
    if assign is None or cats is None:
        try:
            _d = load_cats()
            assign = assign if assign is not None else (_d.get("assign") or {})
            cats = cats if cats is not None else (_d.get("cats") or [])
        except Exception:
            assign = assign or {}
            cats = cats or []
    nmap = {str(c.get("key")): str(c.get("name") or c.get("key")) for c in (cats or [])}
    out = []
    try:
        items = list_scripts()
    except Exception:
        return out
    for it in items:
        cal = it.get("caliber")
        if isinstance(cal, (list, tuple)):
            cal = " / ".join(str(x) for x in cal if str(x).strip())
        name = it.get("name") or ""
        out.append({
            "file": name,
            "fn": str(cal or ""),
            "cat": nmap.get(assign.get(name, ""), ""),   # ← 中文分类名（IT-392）
            "src": "user_scripts" if it.get("legacy") else "scripts/lib",
        })
    return out


def load_cats():
    """读脚本分类配置（**一级分类**；IT-392 起不再有二级）。文件缺失/损坏一律返回空 ——
    分类只是展示层，不该拦住功能。

    IT-392（用户 2026-09-27：「分类里面不要有二次分类了吧，就1个分类就行」）：
    老文件里若有 parent（两级），这里**自动拍平**到它的顶级父项；对外只给 {key, name}。
    """
    try:
        with io.open(CATS_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        d = {}
    raw = [c for c in (d.get("cats") or []) if isinstance(c, dict) and c.get("key")]
    parent_of = {str(c["key"]): str(c.get("parent") or "") for c in raw}
    top = {str(c["key"]): c for c in raw if not (c.get("parent") or "")}

    def _top(k):
        seen = set()
        while k and k not in top and parent_of.get(k) and k not in seen:
            seen.add(k)
            k = parent_of[k]
        return k if k in top else ""

    cats = [{"key": k, "name": str(v.get("name") or k)} for k, v in top.items()]
    keys = {c["key"] for c in cats}
    assign = {}
    for k, v in (d.get("assign") or {}).items():
        if not isinstance(v, str):
            continue
        assign[str(k)] = v if v in keys else _top(v)
    # IT-384：附一份只读的脚本目录（含每个脚本的原函数名），供 JSON 编辑器对照。
    #   ⚠ 不落盘（save_cats 只写 cats / assign）—— 每次读取实时扫描，永远跟脚本库同步。
    return {"cats": cats, "assign": assign, "_catalog": script_catalog(assign, cats)}


def save_cats(cats, assign):
    """写回分类配置（先写临时文件再原子替换，避免留下半截文件）。

    IT-392：**只保留一级分类** —— 分类名要求唯一且非空（丢重复/空名，不报错），
    因为界面上是**用中文名反查 key**（用户不该看到 key 这种代号）。
    """
    clean, seen, names = [], set(), set()
    for c in (cats or []):
        if not isinstance(c, dict):
            continue
        k = str(c.get("key") or "").strip()
        nm = str(c.get("name") or "").strip()
        if not k or not nm or k in seen or nm in names:
            continue                      # 空 key / 空名 / 重 key / 重名 → 丢掉（前端会先提示）
        seen.add(k)
        names.add(nm)
        clean.append({"key": k, "name": nm})
    clean_as = {}
    for k, v in (assign or {}).items():
        k, v = str(k), str(v)
        if v in seen:
            clean_as[k] = v
    d = {"cats": clean, "assign": clean_as}
    d_dir = os.path.dirname(CATS_FILE)
    if d_dir:
        os.makedirs(d_dir, exist_ok=True)
    tmp = CATS_FILE + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(d, ensure_ascii=False, indent=2))
    os.replace(tmp, CATS_FILE)
    d["_catalog"] = script_catalog(clean_as, clean)
    return d


def code_of(name, lib):
    _ensure_dirs()
    base = LIB_DIR if lib else LEGACY_DIR
    src = _read(os.path.join(base, name))
    if src is None:
        raise FileNotFoundError(name)
    return src


def _need_input_preview(params):
    return any(p.get("role") == "input" and p.get("required") for p in params)


# ────────────────────────── 运行 ──────────────────────────
_CHAIN = 1


def run_script(name, params=None, table=None, result_name=None, timeout=None, register=True, overwrite=False):
    """register=False（IT-321）：只算不注册 —— 画布「引用工具库脚本」的预览模式，
    不往内存表里塞临时结果。其余行为与注册模式完全一致。"""
    """执行 scripts/lib/<name>.py 的 run() 并注册为内存新表。
    返回 {key, name, columns, rows, cols, preview:{columns,rows}, label}。"""
    _ensure_dirs()
    lib = True  # 运行只针对库脚本
    path = os.path.join(LIB_DIR, name)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"脚本不存在：{name}")
    src = _read(path)
    if src is None:
        raise ValueError(f"读取脚本失败：{name}")

    import pipeline as pipe
    sig = introspect_file(path) or {"params": []}
    pmeta = {p["name"]: p for p in sig.get("params", []) if p.get("role") == "param"}
    need_input = _need_input_preview(sig.get("params", []))
    df = None
    if need_input or table:
        df = pipe._resolve_frame(table) if table else pipe._resolve_frame(_default_input(pipe))
        if df is None:
            raise ValueError("该脚本需要输入表：请先选一张已加载的表")

    kwargs = {}
    for p in sig.get("params", []):
        if p.get("role") != "param":
            continue
        raw = (params or {}).get(p["name"])
        kind = p.get("kind") or "str"
        if raw is None or raw == "":
            if p.get("required"):
                raise ValueError(f"参数「{p['name']}」必填")
            # IT-321 修（真 bug）：不填的可选参数取**脚本签名里的默认值**，而不是 None ——
            #   否则像「数值达标评级」的三档标签（默认 未达标/达标/超出）会被传成 None，
            #   pd.cut(labels=[None,None,None]) 直接报「labels must be unique」。
            #   「留空 = 用脚本自己的默认」也是用户对参数表单的自然预期（工具脚本页同样受益）。
            dflt = p.get("default")
            kwargs[p["name"]] = None if (dflt is None or str(dflt) == "None") else _coerce(p.get("kind") or "str", dflt)
            continue
        if kind == "select":
            kwargs[p["name"]] = str(raw)
        else:
            kwargs[p["name"]] = _coerce(kind, raw)

    # 独立命名空间，注入常用库；超时线程守护
    ns = {"__name__": f"__lib_{name[:-3]}__" if False else "__lib_run__",
          "pd": _pd(), "np": _np(), "df": df,
          "date": date, "datetime": datetime, "time": dtime,
          "pandas": _pd()}
    try:
        exec(compile(src, path, "exec"), ns)
    except Exception:
        raise ValueError(f"脚本导入失败：{traceback.format_exc(limit=4)}")
    fn = ns.get("run")
    if not callable(fn):
        raise ValueError("脚本内没有可调用的 run() 函数")

    result_holder = {}
    except_holder = {}

    def _exec():
        try:
            result_holder["v"] = fn(df, **kwargs)
        except Exception as e:
            except_holder["e"] = e
            except_holder["tb"] = traceback.format_exc(limit=8)

    runner = threading.Thread(target=_exec, daemon=True)
    runner.start()
    runner.join(timeout or MAX_RUN_SEC)
    if runner.is_alive():
        raise TimeoutError(f"运行超过 {timeout or MAX_RUN_SEC} 秒，已终止")
    if "e" in except_holder:
        raise ValueError(f"脚本运行出错：\n{except_holder['tb']}")

    out = result_holder.get("v")
    label = ""
    if isinstance(out, tuple) and len(out) == 2:
        out, label = out
    if out is None:
        out = df
    auto_suffix = _compact(kwargs, pmeta)
    preview = pipe.df_preview(out, n=8, max_col=200) if hasattr(pipe, "df_preview") else None
    if not register:
        # IT-321：预览模式 —— 不注册、不占内存表；key 留空供前端识别
        return {"key": "", "name": name[:-3], "label": label or "",
                "columns": list(out.columns), "rows": int(out.shape[0]),
                "cols": int(out.shape[1]), "preview": preview}
    key = _register(out, name[:-3], auto_suffix, result_name, label, overwrite=overwrite)
    return {
        "key": key,
        "name": _name_of(key),
        "label": label or "",
        "columns": list(out.columns),
        "rows": int(out.shape[0]),
        "cols": int(out.shape[1]),
        "preview": preview,
    }


def run_code(code, result_name=None, timeout=None, register=True, overwrite=False):
    """IT-402：工具页「写代码调用」—— 用户像在 notebook 里一样直接写 Python：
        result = lib.月均拜访分类(min_time='2026-01-01', max_time='2026-08-31', title_func_type='ry')
    名字空间与画布 py 节点**对齐**（红线 20：新增加载路径必须先对齐已有路径注入什么）：
        lib   = pipeline._make_py_lib()   # lib.<脚本名>(df, **kw) —— 与 py 节点同一份实现
        data  = pipe.SESSION['data']      # data['表key'] 取已加载的表（与 notebook 的 data 同款）
        pd/np/pandas/date/datetime/time
    约定：把结果赋给 **result** 变量（前端模板预填好了）。run 返回 (df, label) 元组也认。
    register=False 时只算不注册（预览）。

    IT-408 追加：这里比 py 节点多两样（py 节点没有 `data`，拿不到"已加载的表"）——
        Reporter = reporter.Reporter   # 报表口径：Reporter(data).build_dept_report(...) → (明细, 报表)
        pd.read_clipboard 等照旧可用（写代码的人就在本机）
    目的是让「notebook 常用出表代码」那批模板能原样跑起来（部门维度报表要它）。
    """
    import pipeline as pipe
    if not (code or "").strip():
        raise ValueError("代码为空")
    from reporter import Reporter as _Reporter     # 延迟导入，避免与 reporter→scripts_lib 绕成循环
    ns = {
        "__name__": "__lib_code__",
        "pd": _pd(), "np": _np(), "pandas": _pd(),
        "date": date, "datetime": datetime, "time": dtime,
        "lib": pipe._make_py_lib(),
        "Reporter": _Reporter,
        "data": dict(pipe.SESSION.get("data") or {}),
    }
    result_holder, except_holder = {}, {}

    def _exec():
        try:
            exec(compile(code, "<调用代码>", "exec"), ns)
            result_holder["v"] = ns.get("result")
        except Exception:
            except_holder["e"] = True
            except_holder["tb"] = traceback.format_exc(limit=8)

    runner = threading.Thread(target=_exec, daemon=True)
    runner.start()
    runner.join(timeout or MAX_RUN_SEC)
    if runner.is_alive():
        raise TimeoutError(f"运行超过 {timeout or MAX_RUN_SEC} 秒，已终止")
    if "e" in except_holder:
        raise ValueError(f"代码运行出错：\n{except_holder['tb']}")
    out = result_holder.get("v")
    if out is None:
        raise ValueError("没找到结果：请在代码里把输出赋给 result（模板最后一行 result = lib.…）。"
                         "要出多张表可写 result = (df1, df2)。")
    label = ""
    if (isinstance(out, tuple) and len(out) == 2
            and hasattr(out[0], "columns") and isinstance(out[1], str)):
        out, label = out
    if not hasattr(out, "columns"):
        raise ValueError(f"result 不是表格（得到 {type(out).__name__}）。脚本返回多张表时写 result = (表1, 表2) 后单选一张，"
                         "或对其中一个取列：result = out[0]")
    preview = pipe.df_preview(out, n=8, max_col=200) if hasattr(pipe, "df_preview") else None
    if not register:
        return {"key": "", "name": "代码调用", "label": label or "",
                "columns": list(out.columns), "rows": int(out.shape[0]),
                "cols": int(out.shape[1]), "preview": preview}
    key = _register(out, "代码调用", "", result_name, label, overwrite=overwrite)
    return {"key": key, "name": _name_of(key), "label": label or "",
            "columns": list(out.columns), "rows": int(out.shape[0]),
            "cols": int(out.shape[1]), "preview": preview}


def _default_input(pipe):
    data = SESSION_get("data") or {}
    for k in ("wide_宽表", "t_明细", "report_报表"):
        if k in data:
            return k
    for k in list(data.keys())[:1]:
        return k
    raise ValueError("没有已加载的表可用作输入表，请先在「加载」步骤加载数据")


# ────────────────────────── 注册 / 命名 ──────────────────────────
def SESSION_get(key):
    import pipeline as pipe
    return pipe.SESSION.get(key)


def _name_of(key):
    import config as cfg
    try:
        return cfg.tbl_cn(key)
    except Exception:
        return key


def _register(df, stem, auto_suffix, result_name, label, overwrite=False):
    import pipeline as pipe
    import config as cfg
    data = SESSION_get("data")
    if data is None:
        raise RuntimeError("请先加载数据（Load），脚本结果才可落表")
    if not isinstance(data, dict):
        raise RuntimeError("内存表状态异常，无法落表")
    rn = (result_name or "").strip()
    if rn and overwrite:
        # IT-321：画布节点传 result_name=cvNodeKey(n) + overwrite → **复用同名结果表**，
        #   重复运行只覆盖自己，不堆积 lib_xxx / lib_xxx_1（对齐 IT-166 py 节点的语义）
        key = rn
    else:
        base = f"lib_{stem}{('_' + auto_suffix) if auto_suffix else ''}"
        key, n = base, 1
        while key in data:
            n += 1
            key = f"{base}_{n}"
    data[key] = pipe.ensure_rowid(df) if hasattr(pipe, "ensure_rowid") else df
    cn = rn or f"脚本·{stem}{('_' + auto_suffix) if auto_suffix else ''}"
    cfg.register_table_name(key, cn[:60])
    return key


def _compact(kwargs, pmeta):
    """把「用户实际改过（≠默认）的参数值」拼成结果表名的紧凑后缀。
    未改的列名/默认值不进后缀，避免表名被 `_日期_集团编号` 这类默认字段搞脏。"""
    parts = []
    for name, v in (kwargs or {}).items():
        if v is None or v == "":
            continue
        meta = (pmeta or {}).get(name) or {}
        dft = meta.get("default")
        if meta.get("kind") == "date":
            sv = str(v).replace("-", "")[:8]
            sdt = str(dft).replace("-", "")[:8] if dft is not None else ""
            if sv == sdt:
                continue
            s = sv
        else:
            if v == dft:
                continue  # 等于默认值 → 不进后缀
            s = str(v).replace(" ", "") if meta.get("kind") != "select" else str(v)[:6]
        if s:
            parts.append(s)
    if not parts:
        return ""
    return "_".join(parts)[:24]


# ────────────────────────── 轻口令（编辑/保存） ──────────────────────────
def token_status():
    _ensure_dirs()
    locked = os.path.isfile(TOKEN_FILE) and bool((_read(TOKEN_FILE) or "").strip())
    return {"locked": locked}


def verify_token(tok):
    _ensure_dirs()
    if not os.path.isfile(TOKEN_FILE):
        return True  # 未设口令＝放开
    cur = (_read(TOKEN_FILE) or "").strip()
    return bool(cur) and str(tok or "") == cur


def set_token(tok):
    _ensure_dirs()
    tok = (tok or "").strip()
    if not tok:
        raise ValueError("口令不能为空")
    with io.open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(f"{tok}\n")
    return True


def syntax_check(name, content):
    """IT-232：保存前语法校验——有语法错直接抛 ValueError（挡住「改坏脚本」）。"""
    try:
        compile(content, name or "script.py", "exec")
    except SyntaxError as e:
        raise ValueError(f"语法错误，未保存 —— 第 {e.lineno} 行：{e.msg}")
    return True


def save_code(name, content, token=None, lib=True, bypass=False):
    """保存写回脚本内容（需口令）。成功返回 True。
    IT-230：lib=True 写 scripts/lib/；lib=False 写 user_scripts/（遗留脚本也能在线编辑，
    例如「拜访处理」的逻辑 user_scripts/visit_processor.py；pipeline 每次运行按文件重载，保存即生效）。
    IT-232：保存前语法校验；覆盖前把上一版留一份 <name>.bak（同目录，*不被 *.py 扫描收录）。
    IT-373：bypass=True 跳过口令校验 —— 只由 app.py 在「本机直连（127.0.0.1 / ::1）」时传入；
    这些脚本本就是本机代码，用户自己经常调整，不该每次保存都输口令。其它机器访问仍走原校验。"""
    if not bypass and not verify_token(token):
        raise PermissionError("编辑口令错误（或尚未设置口令）")
    _ensure_dirs()
    if not re.fullmatch(r"[\w\-]+\.py", name):
        raise ValueError("脚本名不合法")
    syntax_check(name, content)
    base = LIB_DIR if lib else LEGACY_DIR
    os.makedirs(base, exist_ok=True)
    path = os.path.join(base, name)
    if os.path.isfile(path):                      # 留上一版备份，供「还原上一版」
        try:
            import shutil
            shutil.copyfile(path, path + ".bak")
        except Exception:
            pass
    with io.open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return True


def backup_info(name, lib=True):
    base = LIB_DIR if lib else LEGACY_DIR
    return {"has_backup": os.path.isfile(os.path.join(base, name + ".bak"))}


def restore_code(name, token=None, lib=True, bypass=False):
    """把上一版备份 <name>.bak 还原回去（需口令）。成功返回 True。
    IT-373：bypass=True 跳过口令校验（仅本机直连时由 app.py 传入）。"""
    if not bypass and not verify_token(token):
        raise PermissionError("编辑口令错误（或尚未设置口令）")
    base = LIB_DIR if lib else LEGACY_DIR
    bak = os.path.join(base, name + ".bak")
    if not os.path.isfile(bak):
        raise FileNotFoundError("没有可还原的上一版")
    import shutil
    shutil.copyfile(bak, os.path.join(base, name))
    return True


def _sub_count(path, pairs):
    """按 [(旧串, 新串)] 在**整个文件**里做精确文本替换，返回替换总条数（0 = 没动过）。

    只认整串匹配（`lib_impl("旧名"` 这种带上下文的写法），不做模糊替换 ——
    否则脚本名（中文）可能出现在注释/说明里被误改。
    """
    try:
        with io.open(path, "r", encoding="utf-8") as f:
            src = f.read()
    except Exception:
        return 0
    n = 0
    out = src
    for a, b in pairs:
        c = out.count(a)
        if c:
            out = out.replace(a, b)
            n += c
    if n:
        try:
            with io.open(path, "w", encoding="utf-8") as f:
                f.write(out)
        except Exception:
            return 0
    return n


def _reg_rename(old, new):
    """v748（IT-455）：改名要把 `scripts/lib/_registry.json` 里 `calibers[*].script` 一起改掉。

    为什么必须有它：v748 起「口径名 → 脚本实现」不再是 `pipeline.py` 里的**字面** `_CAL_SCRIPT` 块
    （那里已改成空壳 `_CAL_SCRIPT = {}`，**运行时**从注册表填），所以改名若不碰注册表：
      · py 节点的 `an.职务分级` 这类口径入口会在**重启后消失**（`_reg_script_ok` 找不到脚本 → 该条不注册）
      · 画布「派生方法」预设同理失效
    ⚠ 历史上编排调用点（`pipeline` 的按文件名取实现）是**直接按文件名**取的、不经注册表，
      所以漏改注册表的 bug 不会立刻炸 —— 只有重启后才显形，属**静默回归**。
      （v750 / IT-456 起编排与报表一律**按口径键**取实现，这条隐患已从根上消除。）

    做法：**精确文本替换** `"script": "旧名"` → `"script": "新名"`（不用 parse→dump），
    这样「改名再改回」能**逐字节还原**（it395 的硬要求；`derive_presets` 里存的是**口径键**不是文件名，不用动）。
    返回命中条数。
    """
    reg = os.path.join(LIB_DIR, "_registry.json")
    if not os.path.isfile(reg):
        return 0
    n = _sub_count(reg, [('"script": "%s"' % old, '"script": "%s"' % new)])
    if n:
        return n
    # 兜底：注册表里确实有这条、但排版被手工改成别的空格写法 ⇒ 走结构化重写（此时不保证逐字节还原）
    try:
        with io.open(reg, "r", encoding="utf-8") as f:
            data = json.load(f)
        hit = 0
        for ent in (data.get("calibers") or {}).values():
            if isinstance(ent, dict) and ent.get("script") == old:
                ent["script"] = new
                hit += 1
        if hit:
            with io.open(reg, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return hit
    except Exception:
        return 0


def rename_script(old, new, token=None, bypass=False):
    """IT-395：把 scripts/lib/ 下的脚本改名，并**把系统里所有指着它的地方一起改掉**。

    为什么需要它：脚本名在本项目里是"主键"，有几处地方记着它 ——
      ① `scripts/lib/_registry.json` 的 `calibers[*].script`（口径键 → 脚本文件名；v748 起口径映射住这里）
      ② `scripts/lib/` 里别的脚本互调（`lib_impl("脚本.py"` / `_cal("脚本")` ← 不带 .py）
      ③ `configs/scripts.json` 的 `assign` 键（脚本 → 分类）
    ⚠ v750（IT-456）：编排（pipeline）与报表（reporter）已改成**按口径键**取实现、**不再写脚本文件名**
      ⇒ 改名**不用再碰这两个文件**（改前要同步它们的 `_cal_impl("脚本.py")` / `_cal("脚本.py")`）。
    手工改必漏，漏了的表现是"某个派生表忽然算不出来"，很难查。
    ⇒ 这里一次改干净，并在动手前把相关文件各留一份备份（backup/改名备份_时间戳/）。

    返回 {"old","new","touched":[{file,n,what}],"backup","need_restart"}。
    ⚠ 口径实现全在 `scripts/lib/` 里（IT-406 起 analyzer 已退场），脚本文件改名
       对流水线是**热生效**的（`_CAL_SCRIPT` 就地更新、按文件名缓存的实现会清掉）。
    """
    if not bypass and not verify_token(token):
        raise PermissionError("编辑口令错误（或尚未设置口令）")
    _ensure_dirs()
    old = os.path.basename(str(old or "").strip())
    new = os.path.basename(str(new or "").strip())
    if new and not new.endswith(".py"):
        new += ".py"
    if not old or not new:
        raise ValueError("原名和新名都不能为空")
    if old == new:
        raise ValueError("新名字和原来一样")
    if not re.fullmatch(r"[\w\-]+\.py", new):
        raise ValueError("脚本名只能用中文 / 字母 / 数字 / 下划线 / 短横线（不能有空格、斜杠、点）")
    src = os.path.join(LIB_DIR, old)
    dst = os.path.join(LIB_DIR, new)
    if not os.path.isfile(src):
        raise FileNotFoundError("scripts/lib/ 下没有「%s」—— 只能给工具库脚本改名（user_scripts 里的内置工具实现别改）" % old)
    if os.path.exists(dst):
        raise ValueError("已经有叫「%s」的脚本了，换个名字" % new)

    root = _project_dir()
    reg_json = os.path.join(LIB_DIR, "_registry.json")
    bk = os.path.join(root, "backup", "改名备份_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    import shutil
    try:
        os.makedirs(bk, exist_ok=True)
        for p in (CATS_FILE, reg_json):
            if os.path.isfile(p):
                shutil.copyfile(p, os.path.join(bk, os.path.basename(p)))
    except Exception:
        pass                                   # 备份失败不阻断（下面每一步都返回替换条数，可事后核对）

    # IT-445：改名备份是**目录**，而 `datasrc._prune_backups` 只认「前缀 + 时间戳 + .json」的
    #   扁平文件（`glob(prefix + "_*.json")`）⇒ 目录这一路一直没轮转，实测积到 36 个。
    #   这里补上目录版轮转：只留最近 20 个，更早的挪进 backup/老备份/YYYY-MM/（移动代替删除）。
    try:
        import datasrc as _ds                          # 懒 import：避免 scripts_lib 顶层拖进 pandas
        _ds._prune_backup_dirs(_ds.BACKUP_DIR, "改名备份_", keep=20)
    except Exception:
        pass                                   # 轮转是「保洁」，失败绝不影响改名本身

    touched = []
    bare_old = old[:-3] if old.endswith(".py") else old
    bare_new = new[:-3] if new.endswith(".py") else new
    try:
        os.rename(src, dst)
        # v748（IT-455）：口径映射已搬进 `scripts/lib/_registry.json` ⇒ 必须改注册表，不是改 pipeline.py
        n = _reg_rename(old, new)
        if n:
            touched.append({"file": "scripts/lib/_registry.json", "n": n, "what": "口径注册表（脚本文件名）"})
        # v750（IT-456）：编排（pipeline）与报表（reporter）已改为**按口径键**取实现 ⇒ 代码里不再有
        #   脚本文件名，改名**不用再改这两个文件**（改前这里要替换 `_cal_impl("脚本.py")` / `_cal("脚本.py")`）。
        #   仍需同步的只剩三处：注册表（上面已做）、脚本之间互调（下面这段）、分类 assign。
        for fn in sorted(os.listdir(LIB_DIR)):
            if not fn.endswith(".py") or fn == new:
                continue
            p = os.path.join(LIB_DIR, fn)
            m = _sub_count(p, [('lib_impl("%s"' % old, 'lib_impl("%s"' % new),
                                ('_cal("%s"' % bare_old, '_cal("%s"' % bare_new)])
            if m:
                touched.append({"file": "scripts/lib/" + fn, "n": m, "what": "脚本互调"})
        try:
            for fn in sorted(os.listdir(LEGACY_DIR)):
                if not fn.endswith(".py") or fn == old:
                    continue
                p = os.path.join(LEGACY_DIR, fn)
                m = _sub_count(p, [('lib_impl("%s"' % old, 'lib_impl("%s"' % new),
                                    ('_cal("%s"' % old, '_cal("%s"' % new)])
                if m:
                    touched.append({"file": "user_scripts/" + fn, "n": m, "what": "内置工具口径调用"})
        except Exception:                              # noqa: BLE001
            pass
        cfg = load_cats()
        if old in (cfg.get("assign") or {}):
            # 保持**原来那一行的位置**换名字（不追加到末尾）—— 这样改回来文件内容逐字节还原
            asg = {}
            for k, v in cfg["assign"].items():
                if k == old:
                    asg[new] = v
                else:
                    asg[k] = v
            save_cats(cfg.get("cats") or [], asg)
            touched.append({"file": "configs/scripts.json", "n": 1, "what": "分类归属"})
        try:                                   # 内存里的口径映射就地更新 → 脚本通道免重启可用
            import pipeline as _p
            m = getattr(_p, "_CAL_SCRIPT", None)
            if isinstance(m, dict):
                for k, v in list(m.items()):
                    if isinstance(v, (list, tuple)) and v and str(v[0]) == old:
                        m[k] = (new,) + tuple(v[1:])
        except Exception:
            pass
        _impl_cache.pop(old, None)
        _impl_cache.pop(new, None)             # 清掉按文件名缓存的实现（旧名那份）
        try:
            pc = os.path.join(LIB_DIR, "__pycache__")
            if os.path.isdir(pc):
                for fn in os.listdir(pc):
                    if fn.startswith(old[:-3] + "."):
                        os.remove(os.path.join(pc, fn))
        except Exception:
            pass
    except Exception:
        try:                                   # 任何一步出问题 → 文件名 + 备份文件全部回到动手前
            if os.path.isfile(dst) and not os.path.exists(src):
                os.rename(dst, src)
            for p in (CATS_FILE, reg_json):
                b = os.path.join(bk, os.path.basename(p))
                if os.path.isfile(b):
                    shutil.copyfile(b, p)
        except Exception:
            pass
        raise

    return {"old": old, "new": new, "touched": touched,
            "backup": os.path.relpath(bk, root) if os.path.isdir(bk) else "",
            "need_restart": True}


def _pd():
    import pandas as pd
    return pd


def _np():
    import numpy as np
    return np


# ══════════════════════════════════════════════════════════════════════════════
# IT-376：脚本即实现 —— 口径**只有一份，就在脚本里**
#   用户 2026-09-27：「把 analyzer 这个类拆分成多个脚本」「我不要这个脚本本体的入口」
#   ⇒ 做法：**实现搬到脚本里**写成 _impl()；脚本的 run() 负责取数与参数；
#     调用方（pipeline / reporter / 画布 py 节点）统一用 lib_impl("脚本.py") 取实现。
#   ⇒ 界面上的「脚本本体 / 真实实现」两个概念随之消失。
#   ⚠ 为什么调 _impl 而不是 run()：run 会去 SESSION 取数据、做参数校验，而调用方是在
#     **已有数据**上算的（表直接传进来），走 _impl 才是原来的行为，也不会绕回去取数。
# ══════════════════════════════════════════════════════════════════════════════
_impl_cache = {}


def lib_impl(name, fn="_impl"):
    """返回 scripts/lib/<name> 里的实现函数（默认 `_impl`，按文件 mtime 缓存）。

    - IT-379：加 `fn` 参数 —— 一个脚本可以有多个实现出口
      （`_impl` = 主口径、`_impl_info` / `_impl_old` = 变体），口径之间互相调用时用得上。
    - 脚本没有该函数（run 自身就是实现）→ 返回 None
    - 加载失败 → 返回 None（让调用方给中文提示，而不是抛一堆 traceback 给用户）
    """
    path = os.path.join(LIB_DIR, name)
    if not os.path.isfile(path):
        return None
    try:
        mt = os.path.getmtime(path)
    except Exception:
        return None
    ent = _impl_cache.get(name)
    if ent and ent[0] == mt:
        fn_map = ent[1]
    else:
        src = _read(path) or ""
        ns = {"__name__": "__libimpl_%s__" % name[:-3], "pd": _pd(), "np": _np(),
              "date": date, "datetime": datetime, "time": dtime, "pandas": _pd()}
        try:
            exec(compile(src, path, "exec"), ns)
        except Exception:
            return None
        fn_map = {k: v for k, v in ns.items() if callable(v)}
        _impl_cache[name] = (mt, fn_map)
    return fn_map.get(fn)


# ══════════════════════════════════════════════════════════════════════════════
# IT-334「真实实现」追溯 —— 查看代码看到的是逻辑本身，不是一句引用
#   用户诉求（2026-09-20）：「工具中的脚本我想要的是点开查看代码，就是我这个函数的真实
#   代码，而不是一个引用。还有编辑的时候也可以编辑真实的代码。」
#
#   背景：当时 scripts/lib/ 里有一批脚本是**薄壳** —— 自身只有签名 + 两三行，真正干活的
#   函数在别处（老 analyzer 类 / pipeline 模块）里，例如：
#       25年拜访清洗.py:   out = ana.process_visit_log(src)
#       职务分级.py:       out[输出列] = out[职务列].apply(lambda x: classify_title(x))
#   点「查看代码」看到的就只是这一句调用 —— 用户以为脚本"没内容/是个引用"。
#
#   做法：静态解析脚本源码 → 找出它引用的项目内函数/方法 → 用 inspect.getsource 取出
#   **真实实现**（含文件与行号）→ 前端并列展示，并可直接进编辑态改这份实现。
#   注意：不复制、不内联 —— 口径仍然只有一份，避免"各存一份"分叉。
#
#   ⚠ IT-406 起：口径实现已全部搬进脚本本体（analyzer 退场），所以对**现在的脚本**而言，
#     这段机制通常找不到任何外部引用（`refs_of` 返回空），前端自然只显示脚本本体 ——
#     这正是想要的结果。机制保留：将来脚本又调了 pipeline/config 里的函数时照样能展开。
# ══════════════════════════════════════════════════════════════════════════════

# 项目根下「可追溯」的模块（脚本里 import 它们 → 能展开真实实现）
_TRACE_ROOT_MODULES = ("pipeline", "loader", "datasrc", "exprlib",
                       "utils", "config", "splitter", "reporter")

# 这些属性名是「数据/容器」而不是业务函数，展开没意义
_TRACE_SKIP = {"SESSION", "data", "frames", "columns", "shape", "copy", "get", "items",
               "keys", "values", "getattr", "setattr", "items", "update", "append"}


def _module_pyfile(modname):
    """把一个模块名解析成它的 .py 绝对路径；找不到返回 None。

    覆盖三种：项目根（pipeline/config 等）、scripts/lib/、user_scripts/。
    这样 `from 职务分级_classify_title import classify_title` 也能被追溯。
    """
    if not modname or not re.fullmatch(r"[\w\u4e00-\u9fa5.\-]+", modname):
        return None
    parts = modname.split(".")
    for base in (_project_dir(), LIB_DIR, LEGACY_DIR):
        p = os.path.join(base, *parts) + ".py"
        if os.path.isfile(p):
            return p
    return None


def _trace_refs(src, path, self_module=None):
    """静态找出源码里对「项目内函数/方法」的引用。返回 [{key,module,attr,call,line}]。

    self_module：把 `self.xxx(...)` 也当作 `self_module.xxx` 追溯（用于展开类方法内部的调用）。
    """
    import ast
    try:
        tree = ast.parse(src, path or "<script>")
    except SyntaxError:
        return []
    alias = {}      # 局部名 → 模块名（import X as y / y = SESSION.get("X")）
    fromimp = {}    # 局部名 → (模块名, 原属性名)
    if self_module:
        alias["self"] = self_module
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = (a.name or "").split(".")[0]
                if _module_pyfile(top):
                    alias[a.asname or top] = top
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if node.level == 0 and _module_pyfile(top):
                for a in node.names:
                    if a.name == "*":
                        continue
                    fromimp[a.asname or a.name] = (top, a.name)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            # ana = pipe.SESSION.get("xxx")  →  别名 ana 指向模块 xxx（老写法兼容）
            f = node.value.func
            if isinstance(f, ast.Attribute) and f.attr == "get" and node.value.args:
                a0 = node.value.args[0]
                if isinstance(a0, ast.Constant) and isinstance(a0.value, str) and _module_pyfile(a0.value):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            alias[t.id] = a0.value
    refs, seen = [], set()

    def _push(mod, attr, call, line):
        if not attr or attr.startswith("_") or attr in _TRACE_SKIP:
            return
        key = f"{mod}.{attr}"
        if key in seen:
            return
        seen.add(key)
        refs.append({"key": key, "module": mod, "attr": attr, "call": call, "line": line})

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in alias:
                _push(alias[f.value.id], f.attr, f"{f.value.id}.{f.attr}", node.lineno)
            elif isinstance(f, ast.Name) and f.id in fromimp:
                mod, attr = fromimp[f.id]
                _push(mod, attr, f.id, node.lineno)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in fromimp:
            # 函数当值用：df[列].apply(classify_title)
            mod, attr = fromimp[node.id]
            _push(mod, attr, node.id, node.lineno)
    refs.sort(key=lambda r: r["line"])
    return refs


def _resolve_impl(module, attr):
    """把 module.attr 解析成真实的函数/方法对象；解析不到返回 None。

    支持「模块级函数」（pipeline.derive_run）与「类方法」（某个类里的方法，
    脚本里写成 `别名.方法名` 时也能解析）。
    """
    import importlib
    import inspect
    try:
        mod = importlib.import_module(module)
    except Exception:
        f = _module_pyfile(module)          # scripts/lib、user_scripts 下的单文件模块
        if not f:
            return None
        ns = {"__name__": "__trace_%s__" % module}
        try:
            exec(compile(_read(f) or "", f, "exec"), ns)
        except Exception:
            return None
        obj = ns.get(attr)
        if obj is None or not callable(obj):
            return None
        return obj, f
    obj = getattr(mod, attr, None)
    if obj is None or not callable(obj):
        for _n, cls in list(vars(mod).items()):
            if inspect.isclass(cls) and getattr(cls, "__module__", "") == getattr(mod, "__name__", ""):
                m = getattr(cls, attr, None)
                if callable(m):
                    obj = m
                    break
    if obj is None or not callable(obj):
        return None
    try:
        f = inspect.getsourcefile(obj) or ""
    except TypeError:
        f = ""
    return obj, f


def _impl_source(obj, file):
    """取函数真实源码 + 行号；拿不到（C 扩展/动态生成）返回 None。"""
    import inspect
    try:
        lines, start = inspect.getsourcelines(obj)
    except (OSError, TypeError):
        return None
    src = "".join(lines)
    try:
        doc = inspect.getdoc(obj) or ""
    except Exception:
        doc = ""
    # 类的限定名（某模块.某类.方法），让用户知道它挂在哪
    qual = getattr(obj, "__qualname__", getattr(obj, "__name__", ""))
    return {"source": src, "lineno": int(start), "lines": len(lines),
            "qualname": qual, "doc": doc.split("\n")[0][:160], "file": file or ""}


def _is_project_file(path):
    """只有**项目自己**的 .py 才允许从界面改（不能顺着 getattr 改到库里去）。"""
    if not path or not path.lower().endswith(".py"):
        return False
    try:
        rp = os.path.realpath(path)
        base = os.path.realpath(_project_dir())
        return (rp == base or rp.startswith(base + os.sep)) and os.path.isfile(rp)
    except Exception:
        return False


def refs_of(name, lib=True):
    """脚本源码里引用的「项目内真实实现」清单（不含源码，只有定位信息）。"""
    src = code_of(name, lib)
    out = []
    for r in _trace_refs(src, name):
        resolved = _resolve_impl(r["module"], r["attr"])
        if not resolved:
            continue
        obj, file = resolved
        info = _impl_source(obj, file)
        if not info:
            continue
        rel = os.path.relpath(file, _project_dir()) if file else ""
        out.append({**r, "qualname": info["qualname"], "file": rel, "abs": file,
                    "lineno": info["lineno"], "lines": info["lines"],
                    "doc": info["doc"], "editable": _is_project_file(file)})
    return out


def impl_of(ref, depth=1):
    """取某条「真实实现」的源码（ref 形如 "pipeline.derive_all"）。"""
    if not ref or "." not in ref:
        raise ValueError("要指定「模块.函数」，例如 pipeline.derive_all")
    module, attr = ref.split(".", 1)
    if not _module_pyfile(module):
        raise ValueError("不认识这个模块：" + module)
    resolved = _resolve_impl(module, attr)
    if not resolved:
        raise FileNotFoundError(f"找不到实现 {ref}")
    obj, file = resolved
    info = _impl_source(obj, file)
    if not info:
        raise ValueError(f"拿不到 {ref} 的源码（可能是动态生成或来自 C 扩展）")
    rel = os.path.relpath(file, _project_dir()) if file else ""
    nested = []
    if depth and depth > 0:
        try:
            # 类方法内部常写 self.xxx(...) → 把 self 也映射到该模块，才能继续往下钻
            cls_mod = module if ("." in info["qualname"]) else None
            for r in _trace_refs(info["source"], file, self_module=cls_mod):
                if r["module"] == module and r["attr"] == attr:
                    continue
                if _resolve_impl(r["module"], r["attr"]):
                    nested.append(r)
        except Exception:
            nested = []
    return {"ref": ref, "module": module, "attr": attr, "file": rel, "abs": file,
            "lineno": info["lineno"], "lines": info["lines"], "qualname": info["qualname"],
            "doc": info["doc"], "source": info["source"], "editable": _is_project_file(file),
            "refs": nested[:20]}


def save_impl(ref, source, token=None, expect=None, bypass=False):
    """把某条「真实实现」的新源码**写回它原本所在的文件**（需口令）。
    IT-373：bypass=True 跳过口令校验 —— 只由 app.py 在「本机直连」时传入。

    只替换这一个函数的行区间，其它内容一个字节都不动。三重保险：
      ① 是项目自己的 .py（_is_project_file）
      ② 保存前语法校验（compile）
      ③ 写之前逐行核对「文件里那一段」和「刚才读出来的源码」完全一致 ——
         不一致说明有人改过 / 用了装饰器，直接拒绝，避免错位覆盖。
    覆盖前自动留 <文件>.bak 供「还原上一版」。成功返回 {file, lineno, lines}。
    """
    if not bypass and not verify_token(token):
        raise PermissionError("编辑口令错误（或尚未设置口令）")
    module, attr = (ref or "").split(".", 1) if ref and "." in ref else ("", "")
    if not module:
        raise ValueError("要指定「模块.函数」，例如 pipeline.derive_all")
    resolved = _resolve_impl(module, attr)
    if not resolved:
        raise FileNotFoundError(f"找不到实现 {ref}")
    obj, file = resolved
    if not _is_project_file(file):
        raise PermissionError("这份实现不在项目目录内，界面不允许直接改")
    info = _impl_source(obj, file)
    if not info:
        raise ValueError(f"拿不到 {ref} 的源码")
    old, start, nlines = info["source"], info["lineno"], info["lines"]
    syntax_check(file, source)
    with io.open(file, "r", encoding="utf-8") as f:
        text = f.read()
    lines = text.splitlines(keepends=True)
    seg = "".join(lines[start - 1:start - 1 + nlines])
    norm = lambda s: s.replace("\r\n", "\n").rstrip("\n")
    if expect is not None and norm(expect) != norm(old):
        raise ValueError("这份实现刚刚被改过（和你打开时看到的不一样），已取消保存 —— 请重新打开再编辑")
    if norm(seg) != norm(old):
        raise ValueError("文件内容与预期不符（可能改过、或函数带装饰器），为防错位覆盖已取消保存")
    new = source if source.endswith("\n") else source + "\n"
    out = "".join(lines[:start - 1]) + new + "".join(lines[start - 1 + nlines:])
    try:
        import shutil
        shutil.copyfile(file, file + ".bak")
    except Exception:
        pass
    with io.open(file, "w", encoding="utf-8") as f:
        f.write(out)
    # 让本次进程按新代码生效（pipeline 等是常驻模块，不刷的话改完没反应）
    try:
        import importlib
        importlib.reload(importlib.import_module(module))
    except Exception:
        pass
    return {"file": os.path.relpath(file, _project_dir()), "lineno": start,
            "lines": len(new.splitlines())}