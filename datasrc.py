# -*- coding: utf-8 -*-
"""数据源工作台后端（IT-310）—— 通用数据源层。

为什么单独一层
--------------
原来「哪张表从哪个文件读」只有两处：config.py 里写死的 `_default_file_config`（18 项）
+ configs/config.json 里的零散覆盖。它的问题不是不能用，而是**不可携带、不可视化**：
换台电脑要手工改 18 条绝对路径；别人拿到包根本不知道这 18 个变量是什么意思。

本模块把这件事变成一份**可导出、可导入、可页面编辑**的 datasource.json：

    {
      "version": 1,
      "global_base_path": "/…/同步盘_2",     ← 机器相关：换电脑只改这一处
      "cache_mode": "central",
      "tables": [
        { "key": "customer_table_path",      ← 变量名：老代码按它取值，必须稳定
          "label": "客户表",                  ← 显示名（工作台左栏、加载清单）
          "category": "基础资料",              ← 业务分类
          "file": "本地数据文件/客户表/8月客户表",  ← 相对 global_base_path，支持 glob
          "sheet": 0, "columns": null, "skiprows": null, "enabled": true }
      ]
    }

四条关键设计（都是跟用户讨论定下的）
------------------------------------
1. **兼容优先**：`key` 沿用老的 `xxx_path` 变量名 → config.py 的 FILE_CONFIG 由本文件派生，
   loader / pipeline / 工具库脚本一行都不用改。读不到 datasource.json 时：工作台显示**空清单**
   （IT-360，不再冒出出厂表清单），加载链回退 config.py 内置默认 —— 所以**删掉这个文件系统照样能启动**。
2. **缓存只有一份**（IT-418）：数据缓存统一走管线链那套「文件级缓存」`cache/readcache/`
   （按**源文件**存整表原样，见 `utils.read_or_convert`），本层**不再另存「成品 pkl」**。
   **源文件目录一个字节都不动**：注意不能顺手把老缓存（跟源文件同目录的 .pkl）当垃圾删 ——
   同步盘 sublime_py/ 下的 Jupyter 脚本跟本项目**共用同一套缓存命名**，删了就废了别人的东西。
3. **登记簿搬进 configs/**（IT-419）：每张表「读过没有 / 多少行多少列 / 源文件指纹 / 什么时候读的」
   这份登记簿住 `configs/datasource.meta.json` —— **跟表配置同一个目录、但是单独一个文件**。
   `cache/` 下从此只剩 `readcache/` 一个目录。为什么分开：① 它是**本机运行态**（每次读表都变），
   混进被 git 跟踪的 `datasource.json` 会让 `git status` 长期变脏、diff 里全是读取时间；
   ② 各写各的文件，才不会出现「保存配置抹掉账本 / 写账本覆盖配置」这类互相打架。
4. **可携带**：导出的配置里没有本机绝对路径（只有 global_base_path 一个机器相关字段，
   导入时让用户确认一次即可）。配合口径包，同事拿到就能跑。

本模块只负责"读"，不碰业务口径：列名别名、部门归并、派生表仍在 config.py / pipeline 里。
"""
# ⚠ IT-339 必须放在所有 import 之前（只允许在模块 docstring 之后）：
#   本文件函数签名用的是 PEP 604 的 `list[dict] | None` 写法，**这个语法要 Python 3.10+**
#   才在运行时可用。Windows 上常见的是 Python 3.9（3.9 里 `list[str]` 能用，但 `X | None` 会抛
#   `TypeError: unsupported operand type(s) for |: 'types.GenericAlias' and 'NoneType'`）。
#   这一行让注解变成**字符串**、永远不求值 —— Python 3.8+ 都能正常导入，写法一行都不用改。
#   ⚠ 别删这行来"清理代码"：删了 Windows + Py3.9 立刻白屏（`/api/ds/config` 等全部 500）。
from __future__ import annotations

import glob as _glob
import json
import os
import re
import re as _re_global
import shutil
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "configs" / "datasource.json"
BACKUP_DIR = PROJECT_DIR / "backup"
# 登记簿（IT-419）：记「每张表读过没有 / 行 / 列 / 源文件指纹 / 什么时候读的」。
#   住在 configs/ 下，但是**跟 datasource.json 分开的一个文件** —— 两个理由：
#     ① 它是**本机运行态**（每次读表都会变），混进被 git 跟踪的 datasource.json 会让
#        `git status` 长期变脏、diff 里全是跟你无关的读取时间；
#     ② 各写各的文件 ⇒ 不存在「保存配置把账本抹平 / 写账本把配置覆盖」这类互相打架。
#   它也**不进**前端「整份配置」编辑器的白名单（app.js 的 DS_TOP_KEYS），导出时还会再剥一次。
META_PATH = PROJECT_DIR / "configs" / "datasource.meta.json"
META_KEY = "_read_meta"          # 老方案（IT-419 初版）把它塞进 datasource.json 时用的键，现在只用于「见到就摘掉」
# 老位置（IT-419 之前登记簿与成品 pkl 都在这儿）。现在只在「整目录清缓存」时顺手扫一遍，
#   免得从旧版本升上来的机器留一个空壳目录。
LEGACY_CACHE_ROOT = "cache/datasrc"

# 表格类源文件后缀（与 utils._SOURCE_EXTS 保持一致）
_SOURCE_EXTS = (".xlsx", ".xlsm", ".xls", ".csv")

# IT-340：文件名里的「20XX年X月」——用来认月度快照集（见 _pick_latest_month）
_MONTH_IN_NAME_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月")


# ══════════════════════════════════════════════════════════════════════════
# 配置读写
# ══════════════════════════════════════════════════════════════════════════

def _norm_base(p) -> str:
    """路径尾部规范化（IT-327 跨平台）：正斜杠和反斜杠结尾都去掉。

    ⚠ 原写法 `rstrip("/")` 只去正斜杠 —— Windows 用户选出来的目录是 `D:\\数据\\`
      （反斜杠结尾），去不掉，拼出来就是 `D:\\数据\\/本地数据文件/…`。
    ⚠ 盘根特例：`D:\\` 不能退化成 `D:`（Windows 上 `D:` = 该盘当前目录，含义不同）。
    """
    s = str(p or "").strip()
    if not s:
        return ""
    if len(s) in (2, 3) and len(s) >= 2 and s[1] == ":" and (len(s) == 2 or s[2] in "/\\"):
        return s[0].upper() + ":\\"
    return s.rstrip("/\\")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def safe_name(s: str) -> str:
    """把表名/key 弄成安全的文件名片段（防路径穿越、防非法字符）。"""
    s = re.sub(r"[\\/:*?\"<>|\s]+", "_", str(s or "")).strip("._")
    return s or "table"


def default_cfg() -> dict:
    """从 config.py 现有 18 张表生成初始配置（**一次性迁移**用）。

    保留原变量名当 key —— 下游代码按 FILE_CONFIG[key] 取值，key 变了就全崩。
    中文名与分类尽量从现有映射里取，取不到就用 key 兜底。
    """
    import config as C
    cat_map = C.default_category_map()                      # data_key → 分类
    fk2dk = getattr(C, "FILE_KEY_TO_DATA", {}) or {}        # file_key → [data_key, …]
    names = getattr(C, "DATA_TABLE_NAMES", {}) or {}        # data_key → 中文名
    tables = []
    for k, v in getattr(C, "_default_file_config", {}).items():
        dks = fk2dk.get(k, []) or []
        dk = dks[0] if dks else ""
        label = names.get(dk, "") or k
        cat = next((cat_map.get(x) for x in dks if cat_map.get(x)), "") or "未分类"
        tables.append({
            "key": k, "label": label, "category": cat,
            "file": v, "sheet": 0, "columns": None, "skiprows": None, "enabled": True,
        })
    return {
        "version": 1,
        "global_base_path": _norm_base(getattr(C, "BASE_PATH", "") or ""),
        "cache_mode": "central",
        "profile_name": "默认",
        "tables": tables,
    }


def load_cfg() -> dict:
    """读 datasource.json；不存在 → 返回**空清单**（IT-360，不落盘）。

    此处曾自动现场生成「出厂表清单」（default_cfg）——结果新装机器数据源页冒出一排
    老命名的表，让人反复误以为「配置已经存在 / 没生效」。现在没有配置文件就是**空**，
    数据源页显示欢迎态（导入配置包 / 数据源向导 / 示例数据）。
    出厂表清单仍可用，但只走显式入口：/api/ds/migrate（按一下才生成）。
    加载链的兜底不受影响：config._file_config_effective 在清单为空时仍回退内置 FILE_CONFIG。
    """
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, encoding="utf-8") as fh:
                cfg = json.load(fh) or {}
            return _normalize_cfg(cfg)
        except Exception as e:
            # IT-432（P1 防静默清空）：**文件在、却读不出来** 是异常状态，这里**绝不能**返回空清单。
            #   原因：上游大量「读-改-写」写法 —— `c = load_cfg(); c[某字段] = x; save_cfg(c)`
            #   （改根目录、加表、删表都是这个形状）。一旦此处静默给空，那句 save 就会把用户
            #   几十张表的配置**整体抹成空文件**，而且全程没有任何报错、没有任何提示。
            #   所以：读失败就把原因抛出去，让接口报错、用户看得见、可从 backup/ 恢复。
            raise RuntimeError(
                "读不到数据源配置（%s）：%s 。文件可能已损坏 —— 可从 backup/ 里挑一份最近的 "
                "datasource_*.json 复制回 configs/datasource.json 恢复。" % (CONFIG_PATH, e))
    return _normalize_cfg({
        "version": 1,
        "global_base_path": "",          # 空 = 交给 base_path 自动探测（本地数据文件 → 同步盘 → D 盘兜底）
        "cache_mode": "central",
        "profile_name": "默认",
        "tables": [],
    })


def _normalize_outputs(outs) -> list[dict] | None:
    """「一个文件 → 多张数据表」的输出清单。每条 = 一张下游表：读哪个 Sheet、取哪些列。"""
    if not isinstance(outs, list):
        return None
    out = []
    for o in outs:
        if not isinstance(o, dict):
            continue
        dk = str(o.get("data_key") or "").strip()
        if not dk:
            continue
        sh = o.get("sheet", 0)
        if isinstance(sh, str) and sh.strip().isdigit():
            sh = int(sh.strip())
        cl = o.get("columns")
        if isinstance(cl, list) and not cl:
            cl = None
        out.append({
            "data_key": dk,
            "sheet": 0 if sh in (None, "") else sh,
            "columns": cl,
            "skiprows": o.get("skiprows") or None,
        })
        # IT-329：多输出也可以各自改名（同样是白名单，必须显式带上）
        ren = normalize_rename(o.get("rename"))
        if ren:
            out[-1]["rename"] = ren
        # IT-407（0g-②）：每条输出也能各自定 merge（白名单，同上）
        _mg = str(o.get("merge") or "").strip().lower()
        if _mg in ("all", "latest"):
            out[-1]["merge"] = _mg
    return out or None


def _usecols_of(columns) -> list[str] | None:
    """把工作台的 columns（["列"] 或 [{from,to}]）还原成 loader 认的 usecols（源列名清单）。"""
    m = normalize_columns(columns)
    return [f for f, _ in m] if m else None


def table_read_map(cfg: dict | None = None) -> dict:
    """把工作台配置还原成 loader 认的「读取口径」：{数据表key: {sheet, skiprows, usecols}}。

    为什么需要它：loader 里每个 _load_xxx 都通过 _tr(数据表key) 取「读哪个 Sheet / 跳几行 /
    取哪几列」，而那份 TABLE_READ 是手写在 config.py 里的常量。工作台（datasource.json）
    才是给人改的地方 —— 这里把它派生出来给 config.TABLE_READ 用，**loader 一行都不用改**，
    就实现了「工作台里看到的 Sheet/列，就是实际加载的口径」。

    文件 key → 数据表 key 的对应关系取 config.FILE_KEY_TO_DATA（一个文件可能产出多张数据表，
    如拜访日志的 visit_log_2025 / visit_log_25 两个别名）。
    """
    cfg = cfg or load_cfg()
    try:
        import config as C
        fk2d = getattr(C, "FILE_KEY_TO_DATA", {}) or {}
    except Exception:
        fk2d = {}
    out = {}
    for t in cfg.get("tables") or []:
        if not t.get("enabled", True):
            continue
        key = t.get("key") or ""
        outs = t.get("outputs")
        if outs:
            for o in outs:
                rec = {}
                sheet = o.get("sheet", t.get("sheet"))
                if sheet not in (None, ""):
                    rec["sheet"] = sheet            # 0 也要写：它表示"改回第 1 个 Sheet"，不能省
                if o.get("skiprows"):
                    rec["skiprows"] = int(o["skiprows"])
                elif t.get("skiprows"):
                    rec["skiprows"] = int(t["skiprows"])
                uc = _usecols_of(o.get("columns") or t.get("columns"))
                if uc:
                    rec["usecols"] = uc
                # IT-329：列改名（只改名、不筛列）—— 每条输出可以有自己的改名，没写就沿用表级的
                rc = normalize_rename(o.get("rename") or t.get("rename"))
                if rc:
                    rec["rename"] = rc
                # IT-407（0g-②）：merge 白名单（输出级优先，没有就沿用表级）
                _mg = str(o.get("merge") or t.get("merge") or "").strip().lower()
                if _mg in ("all", "latest"):
                    rec["merge"] = _mg
                out[o["data_key"]] = rec
            continue
        dks = fk2d.get(key) or [key]
        rec = {}
        sheet = t.get("sheet")
        if sheet not in (None, ""):
            rec["sheet"] = sheet
        if t.get("skiprows"):
            rec["skiprows"] = int(t["skiprows"])
        uc = _usecols_of(t.get("columns"))
        if uc:
            rec["usecols"] = uc
        rc = normalize_rename(t.get("rename"))       # IT-329
        if rc:
            rec["rename"] = rc
        # IT-407（0g-②）：merge 白名单
        _mg = str(t.get("merge") or "").strip().lower()
        if _mg in ("all", "latest"):
            rec["merge"] = _mg
        for dk in dks:
            out[dk] = dict(rec)
    return out


def _normalize_cfg(cfg: dict) -> dict:
    """补齐缺失字段、统一类型（前端可能传来 None / 数字 / 字符串混写）。"""
    cfg = dict(cfg or {})
    cfg.setdefault("version", 1)
    cfg.setdefault("profile_name", "默认")
    cfg.setdefault("cache_mode", "central")
    # IT-419：`pkl_cache_dir` 已退役（登记簿改住 configs/datasource.meta.json）—— 老配置里留着
    #   就顺手摘掉，免得前端「整份配置」编辑器里挂着一个改了没有任何作用的字段。
    cfg.pop("pkl_cache_dir", None)
    # 登记簿现在**不在**配置里。万一有配置（或前端提交）带着 `_read_meta`，一律摘掉：
    #   它是本机运行态，不该混进表配置、更不该被存下来。
    cfg.pop(META_KEY, None)
    if not cfg.get("global_base_path"):
        import config as C
        cfg["global_base_path"] = _norm_base(getattr(C, "BASE_PATH", "") or "")
    tables = []
    seen = set()
    for t in cfg.get("tables") or []:
        if not isinstance(t, dict):
            continue
        key = str(t.get("key") or "").strip()
        if not key:
            continue
        # key 去重：重名会让缓存互相覆盖（表名就是缓存文件名）
        if key in seen:
            i = 2
            while f"{key}_{i}" in seen:
                i += 1
            key = f"{key}_{i}"
        seen.add(key)
        sheet = t.get("sheet", 0)
        if isinstance(sheet, str) and sheet.strip().isdigit():
            sheet = int(sheet.strip())
        cols = t.get("columns")
        if isinstance(cols, list) and not cols:
            cols = None
        rec = {
            "key": key,
            "label": str(t.get("label") or key).strip(),
            "category": str(t.get("category") or "未分类").strip() or "未分类",
            "file": str(t.get("file") or "").strip(),
            "sheet": 0 if sheet in (None, "") else sheet,
            "columns": cols,
            "skiprows": t.get("skiprows") or None,
            "enabled": bool(t.get("enabled", True)),
        }
        # IT-329：⚠ 这里（以及 _normalize_outputs）是**字段白名单** —— 新增字段必须显式加进来，
        #   否则前端提交的值会在保存这一刻被静默丢掉（用户实测："加了改名，但配置文件里没有"）。
        ren = normalize_rename(t.get("rename"))
        if ren:
            rec["rename"] = ren
        # IT-346：纵向拼接的其它表（表级字段）—— 白名单里没它就会被静默丢掉，
        #   所以必须显式带上（历史踩过的坑：加字段漏了白名单 = "前端保存了、配置里没有"）。
        uni = [str(x).strip() for x in (t.get("union") or []) if str(x).strip()]
        if uni:
            rec["union"] = list(dict.fromkeys(uni))
        # IT-407（0g-②）：`merge` = 多文件时怎么处理（auto 现状 / all 全拼 / latest 只取最新一份）
        #   ⚠ 同样在白名单里，漏了就是"前端选了、保存后配置里没有"的静默失败。
        _mg = str(t.get("merge") or "").strip().lower()
        if _mg in ("all", "latest"):
            rec["merge"] = _mg
        # IT-346：拼接时加的「来源」列名（留空 = 不加这一列）
        _ut = str(t.get("union_tag") or "").strip()
        if _ut:
            rec["union_tag"] = _ut
        # IT-313：一个文件出多张表（典型是「商机清单」一个 xlsx 的 储备 / 交付 两个 Sheet，
        #   分别是 opportunity_cb / opportunity_jf 两张数据表）。有 outputs 时以它为准，
        #   顶层的 sheet/columns 只作默认值。
        outs = _normalize_outputs(t.get("outputs"))
        if outs:
            rec["outputs"] = outs
        tables.append(rec)
    cfg["tables"] = tables
    return cfg


def _rotate_oldest(dirpath, cand, keep):
    """把 cand 里**最旧的**那些挪进 `backup/老备份/YYYY-MM/`（移动代替删除），返回挪走几个。

    公共内核：扁平 json 版（`_prune_backups`）与目录版（`_prune_backup_dirs`）共用 ——
    两边只差「候选集怎么算」，轮转动作一字不差（分开写迟早会漂移）。

    IT-366（2026-09-26）为什么不是 unlink：
      ① 某些环境（企业终端防护 / 本机「批量删除」确认）会把 unlink() **挂起等确认**
         而不是抛异常 —— 就算放进后台线程，那个线程也永远醒不过来，还白白留一堆线程；
      ② 移动不触发删除保护，顶层目录恒定居中，历史一份不丢（归档目录想清自己清）。
    """
    import shutil as _shutil
    moved = 0
    cand = sorted(cand, key=lambda p: p.stat().st_mtime, reverse=True)
    arch = dirpath / "老备份"
    for p in cand[keep:]:
        try:
            month = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m")
            d = arch / month
            if not d.is_dir():
                d.mkdir(parents=True, exist_ok=True)
            dst = d / p.name
            if dst.exists():              # 同名（同一秒多次）→ 加后缀，不覆盖历史
                dst = d / (p.stem + "_" + datetime.now().strftime("%H%M%S%f")[:9] + p.suffix)
            _shutil.move(str(p), str(dst))
            moved += 1
        except Exception:
            pass
    return moved


def _prune_async(fn, tag="prune-backups", wait=False):
    """把轮转丢进后台守护线程跑 —— 轮转失败绝不影响调用方（保存/改名照常成功）。

    `wait=True`：当场跑完并**返回挪走几个**。生产路径一律用默认的异步（保存 / 改名不该等保洁），
      这个口子是给**验证脚本**与「一次性清存量」用的 —— 异步的话断言会跟后台线程抢跑。
    """
    if wait:
        try:
            return fn()
        except Exception:
            return 0
    import threading as _threading
    try:
        _threading.Thread(target=fn, name=tag, daemon=True).start()
    except Exception:
        pass
    return 0


def _prune_backups(dirpath, prefix, keep=40, wait=False):
    """备份轮转（扁平 json 版）：顶层只留最近 keep 份，更早的**挪进** backup/老备份/YYYY-MM/。

    ⚠ 不碰 `config_BEFORE_RESTORE_*` 这类**人工留证**文件：只认「前缀 + 纯时间戳」的名字，
      其余一律不动。
    """
    import re as _re

    def _do():
        try:
            if not dirpath.is_dir():
                return 0
            pat = _re.compile(r"^" + _re.escape(prefix) + r"_\d{8}_\d{6}(_\d{3})?$")
            cand = [p for p in dirpath.glob(prefix + "_*.json") if pat.match(p.stem)]
            if len(cand) <= keep:
                return 0
            return _rotate_oldest(dirpath, cand, keep)
        except Exception:
            return 0

    return _prune_async(_do, wait=wait)


def _prune_backup_dirs(dirpath, prefix="改名备份_", keep=20, wait=False):
    """备份轮转（目录版）：`prefix + YYYYMMDD_HHMMSS` 的**目录**只留最近 keep 个，更早的挪进老备份。

    IT-445（2026-10-02）为什么单独要它：`scripts_lib.rename_script` 每次改名都新建一个
      `backup/改名备份_<时间戳>/`（内含 pipeline.py + scripts.json），**只增不减**；
      而上面那个 `_prune_backups` 只认「前缀 + 时间戳 + `.json`」的**扁平文件**
      （`dirpath.glob(prefix + "_*.json")`），**一个目录都匹配不到** ⇒ 目录这一路完全没轮转。
      实测积到 36 个（顶层 backup/ 共 93 项、14 MB），且每跑一轮回归就再加 4 个。

    ⚠ 只认「前缀 + 纯时间戳」的**目录**：`老备份/` 自身、将来任何人工留证目录一律不动。
    """
    import re as _re

    def _do():
        try:
            if not dirpath.is_dir():
                return 0
            pat = _re.compile(r"^" + _re.escape(prefix) + r"\d{8}_\d{6}$")
            cand = [p for p in dirpath.glob(prefix + "*") if p.is_dir() and pat.match(p.name)]
            if len(cand) <= keep:
                return 0
            return _rotate_oldest(dirpath, cand, keep)
        except Exception:
            return 0

    return _prune_async(_do, tag="prune-backup-dirs", wait=wait)


def _write_cfg_file(d: dict) -> None:
    """原子写 configs/datasource.json（临时文件 + os.replace：写一半崩了不会毁掉配置）。"""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def save_cfg(cfg: dict) -> dict:
    """保存配置（先备份旧的，跟配置中心其它 section 一个规矩）。

    IT-419：登记簿住在旁边的 `datasource.meta.json`，**不在**配置里 ⇒ 这里不需要做任何保护，
    整份覆盖也碰不到它（一开始把它塞进同一个文件时，就必须靠「盘上读-改-写」防两边互相
    抹掉；改成独立文件后那一整套复杂度都省了）。只是顺手摘掉老方案留下的 `_read_meta` 键。
    """
    cfg = _normalize_cfg(cfg)
    cfg.pop(META_KEY, None)
    # IT-432：**空清单覆盖非空配置** 是高风险动作（误点保存 / 读到空态又写回 / 竞态），
    #   正常业务里几乎不会发生。这里不求拦住（拦截在接口层），只留一条**带调用栈**的审计，
    #   无论从哪条代码路径进来，都能在 _debug/server_run.log 里抓到「谁把人配置写空了」。
    if not (cfg.get("tables") or []) and CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, encoding="utf-8") as _fh:
                _old = json.load(_fh) or {}
            _n_old = len(_old.get("tables") or [])
            if _n_old:
                import traceback as _tb
                print("[cfg-wipe] ⚠ 空清单（0 表）正在覆盖 %d 张表的配置！调用栈：\n%s"
                      % (_n_old, "".join(_tb.format_stack()[-10:])), flush=True)
        except Exception:
            pass
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if CONFIG_PATH.exists():
        if not BACKUP_DIR.is_dir():          # IT-317：目录已存在时 mkdir(exist_ok=True) 在 Python 3.13 会抛 EEXIST
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        try:
            shutil.copy2(CONFIG_PATH, BACKUP_DIR / f"datasource_{stamp}.json")
            _prune_backups(BACKUP_DIR, "datasource", keep=40)   # IT-321/IT-366：轮转（超出按月归档，不真删）
        except Exception:
            pass
    _write_cfg_file(cfg)
    return cfg


def file_config_from_cfg(cfg: dict | None = None) -> dict:
    """派生给 config.py 用的 FILE_CONFIG（key → file），实现老代码零改动兼容。"""
    cfg = cfg or load_cfg()
    return {t["key"]: t["file"] for t in cfg.get("tables", []) if t.get("file")}


def base_path_of(cfg: dict | None = None) -> str:
    cfg = cfg or load_cfg()
    return _norm_base(cfg.get("global_base_path") or "")


def category_of(key: str, cfg: dict | None = None) -> str:
    cfg = cfg or load_cfg()
    for t in cfg.get("tables", []):
        if t["key"] == key:
            return t.get("category") or "未分类"
    return "未分类"


# ══════════════════════════════════════════════════════════════════════════
# 表 CRUD
# ══════════════════════════════════════════════════════════════════════════

def key_alias(key: str) -> list:
    """IT-349：表 key 的新旧写法互认 —— 新 `customer_table` / 老 `customer_table_path`。

    为什么需要：key 去掉 `_path` 后，**历史「加载方案」和「画布模板」里存的老 key**
    （它们是按当时的名字存下来的）会查不到表；用户从旧版本升级过来也会踩到。
    这里给出"同一个 key 的所有可能写法"，查表时依次试。
    """
    k = str(key or "").strip()
    if not k:
        return []
    return [k[:-5], k] if k.endswith("_path") else [k, k + "_path"]


def get_table(key: str, cfg: dict | None = None) -> dict | None:
    cfg = cfg or load_cfg()
    tables = cfg.get("tables", []) or []
    for cand in key_alias(key):                 # IT-349：新旧 key 互认
        for t in tables:
            if t["key"] == cand:
                return t
    return None


def upsert_table(table: dict, cfg: dict | None = None) -> dict:
    """新增或更新一张表（按 key 匹配）。返回更新后的整份配置。"""
    cfg = _normalize_cfg(cfg or load_cfg())
    key = str((table or {}).get("key") or "").strip()
    if not key:
        raise ValueError("表名（变量名）不能为空")
    tables = cfg["tables"]
    for i, t in enumerate(tables):
        if t["key"] == key:
            nt = _normalize_cfg({"tables": [table]})["tables"][0]
            # 前端「表单编辑」只管单输出的表（文件 / Sheet / 列映射），不带 outputs 字段。
            #   若原表是多输出（商机清单：储备→opportunity_cb、交付→opportunity_jf），
            #   直接替换会把这张表悄悄降级成单输出 —— 所以这里沿用原有的 outputs。
            if "outputs" not in (table or {}) and t.get("outputs"):
                nt["outputs"] = t["outputs"]
            tables[i] = nt
            return save_cfg(cfg)
    tables.append(_normalize_cfg({"tables": [table]})["tables"][0])
    return save_cfg(cfg)


def delete_table(key: str, cfg: dict | None = None, drop_cache: bool = True) -> dict:
    cfg = _normalize_cfg(cfg or load_cfg())
    _t = get_table(key, cfg)          # ⚠ 先取：下面会把这张表从 tables 里摘掉
    cfg["tables"] = [t for t in cfg["tables"] if t["key"] != key]
    save_cfg(cfg)
    if drop_cache:
        # IT-418：缓存现在是共用的「文件级缓存」，删表就把它源文件那份一并收走，
        #   免得留下一份谁都对不上的孤儿 pkl。
        try:
            _ps = resolve_files(_t["file"], base_path_of(cfg)) if (_t and _t.get("file")) else []
            for x in _ps:
                p = _file_cache_pkl(x)
                if p and p.exists():
                    p.unlink()
        except Exception:
            pass
        try:
            m = _load_manifest(cfg)
            m.pop(key, None)
            _save_manifest(m, cfg)
        except Exception:
            pass
    return cfg


# ══════════════════════════════════════════════════════════════════════════
# 文件解析：glob 展开
# ══════════════════════════════════════════════════════════════════════════

def is_glob(pattern: str) -> bool:
    return any(c in str(pattern or "") for c in "*?[")


def _monthly_of(hits):
    """把一批文件判成「月度快照集」→ [(年, 月, Path), ...]（按年月升序）；不是就返回 []。

    IT-340：判据刻意做得很窄 —— **每一个**文件名里都能找到「20XX年X月」才算月度快照集。
    只要有一个不符合，就说明这不是"按月切"的文件集，交回调用方按原来的「多文件合并」处理。
    """
    # 🔴 IT-345：原来这里要求 `len(hits) < 2 → 返回 []`（"至少两个月才算月度快照集"）。
    #   用户 2026-09-22 要求收入表**直接写某一期文件名**（配置里不再带 `*`）→ 只命中 1 个文件也要认，
    #   否则 `income_month()` 解析不出月份、工具库脚本拼不了列名（实测就是这么挂的）。
    #   对"多文件合并"的老用法没有影响：`_pick_latest_month()` 拿到单文件时仍是原样返回它。
    if not hits:
        return []
    out = []
    for h in hits:
        m = _MONTH_IN_NAME_RE.search(h.name)
        if not m:
            return []
        out.append((int(m.group(1)), int(m.group(2)), h))
    # 注意不能按文件名字典序：字典序里 "10月" 排在 "8月" 前面
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def monthly_files(file_pattern, base_path: str | None = None) -> list:
    """月度快照集的全部候选 → [(年, 月, Path), ...]（升序）；不是月度集 → []。

    「取哪个月」由调用方决定，因为**不同年份的口径不一样**：
    当期年取最新月，对比年要取与当期**同期同月**（同比），见 `config.income_month`。
    """
    base = _norm_base(base_path if base_path is not None else base_path_of())
    pat = str(file_pattern or "").strip().replace("\\", "/")
    if not pat:
        return []
    full = pat if os.path.isabs(pat) else (f"{base}/{pat}" if base else pat)
    raw = [Path(p) for p in sorted(_glob.glob(full)) if os.path.isfile(p)]
    if not raw:
        for ext in _SOURCE_EXTS:
            raw += [Path(p) for p in sorted(_glob.glob(full + ext)) if os.path.isfile(p)]
    return _monthly_of(raw)


def _pick_latest_month(hits):
    """月度快照集 → 只取最新那个月（IT-340）。

    为什么特判：glob 在本项目里本来是「**多文件合并**」的意思（一份表拆成多个文件时合并读）。
    但**按月快照**的文件集（`2026年3月…8月信收终表(BI口径)`）合并 12 个月在语义上是错的
    —— 收入表就该只读一期。判据见 `_monthly_of`（很窄，非月度命名一律走合并语义）。
    """
    mf = _monthly_of(hits)
    return [mf[-1][2]] if mf else hits


def _ok_src(p) -> bool:
    """这个文件能不能当源表读（IT-407 / 0g-③）。

    原来 **glob 分支不过滤类型**：`商机清单/AllParamsExport_*` 会把同目录的 `.pkl`（中间缓存）、
    `~$xxx.xlsx`（Excel 打开时产生的临时文件）一起匹配进来 —— 读的时候必炸或读到脏数据。
    非 glob 分支一直是按 `_SOURCE_EXTS` 探测的，两边不一致。
    """
    n = p.name
    if n.startswith("~$") or n.startswith("."):
        return False
    return p.suffix.lower() in _SOURCE_EXTS


def resolve_files(file_pattern: str, base_path: str | None = None,
                  merge: str | None = None) -> list[Path]:
    """把一个 file 写法解析成实际文件列表。

    · 绝对路径：原样用（也支持带后缀）
    · 相对路径：拼 global_base_path
    · 含 * ? [ → glob 展开（多文件合并的来源）
    · 不带后缀：探测 .xlsx/.xlsm/.xls/.csv（跟老读取层的习惯一致，省得用户纠结扩展名）

    🔴 IT-407（0g-②）`merge`：**显式开关**，别再靠"隐形规则"猜：
      · `"auto"`（默认，不写也一样）= 现状 —— 文件名里都带「20XX年X月」的判为月度快照集 → 只取最新月；
        其余一律「多文件合并」。
      · `"all"`   = 强制全拼（月度命名的 12 个月也一起拼，不做"取最新月"特判）
      · `"latest"` = 强制只取一份（月度命名取最新月；否则按文件名排序取最后一份）
    """
    pat = str(file_pattern or "").strip().replace("\\", "/")
    if not pat:
        return []
    base = _norm_base(base_path if base_path is not None else base_path_of())
    full = pat if os.path.isabs(pat) else (f"{base}/{pat}" if base else pat)
    _mg = str(merge or "auto").strip().lower()

    if is_glob(full):
        hits = [Path(p) for p in sorted(_glob.glob(full)) if os.path.isfile(p) and _ok_src(Path(p))]
        # glob 写法可能漏了后缀，例如 "sales/2024*" 想匹配 2024*.xlsx
        if not hits:
            for ext in _SOURCE_EXTS:
                hits += [Path(p) for p in sorted(_glob.glob(full + ext)) if os.path.isfile(p)]
        if _mg == "all":
            return hits
        if _mg == "latest":
            mf = _monthly_of(hits)
            return [mf[-1][2]] if mf else (hits[-1:] if hits else [])
        return _pick_latest_month(hits)

    p = Path(full)
    if p.suffix.lower() in _SOURCE_EXTS and p.exists():
        return [p]
    for ext in _SOURCE_EXTS:
        if Path(full + ext).exists():
            return [Path(full + ext)]
    if p.exists():
        return [p]
    # 🔴 IT-345：按配置找不到 → 同目录里按**文件名日期取最新那份**（用户：「如果数据没有了，就读最新日期的」）。
    #   路径统一到「本地数据文件」之后，文件名经常被手工改（260831日志全量 → 26年日志全量、
    #   8月客户表 → 9月客户表、中标数据-260830 → 中标数据-260906），配置不该跟着一个个改。
    #   规则见 config.pick_latest：同目录、同类名（去掉数字与年月日再比）、文件名日期优先、再看修改时间。
    try:
        import config as _cfg
        latest, _note = _cfg.pick_latest(full)
        if latest:
            return [Path(latest)]
    except Exception:
        pass
    return []


# ══════════════════════════════════════════════════════════════════════════
# 列映射
# ══════════════════════════════════════════════════════════════════════════

def normalize_columns(columns) -> list[tuple[str, str]] | None:
    """统一成 [(from_col, to_col), …]；None = 不筛列、不改名。

    支持三种写法（跟参考原型一致，也方便手写 JSON）：
      None / []                        → None（全列保留）
      ["日期", "客户"]                  → [("日期","日期"), ("客户","客户")]（只选列）
      [{"from":"日期","to":"日期2"}]     → 选列并改名
    """
    if not columns:
        return None
    out = []
    for item in columns:
        if isinstance(item, str):
            s = item.strip()
            if s:
                out.append((s, s))
        elif isinstance(item, dict):
            f = str(item.get("from") or item.get("name") or item.get("source") or "").strip()
            t = str(item.get("to") or item.get("rename") or f).strip()
            if f:
                out.append((f, t))
    return out or None


def normalize_rename(rename) -> dict | None:
    """列改名（IT-329）：{"源列名": "新列名"} 或 [{"from":…,"to":…}] → {源: 新}。

    ⚠ 和 columns（列映射）的区别很重要：**columns 一填就是"只保留这些列"**（筛列 + 可选改名），
      而 rename **只换名字、不动列**（其他列照原样保留）。
      用户 2026-09-20：「可以加一个修改列名的功能，这样读进来的时候就顺便把列名改了」。
    """
    if not rename:
        return None
    out = {}
    if isinstance(rename, dict):
        for k, v in rename.items():
            k = str(k).strip()
            v = str(v).strip() if v is not None else ""
            if k and v and k != v:
                out[k] = v
    elif isinstance(rename, (list, tuple)):
        for item in rename:
            if isinstance(item, dict):
                f = str(item.get("from") or "").strip()
                t = str(item.get("to") or "").strip()
                if f and t and f != t:
                    out[f] = t
    return out or None


def apply_rename(df: pd.DataFrame, rename_map) -> pd.DataFrame:
    """按改名表重命名列（只换名字，列数与顺序不变）。对不上的键自动忽略。"""
    if not rename_map:
        return df
    hit = {k: v for k, v in rename_map.items() if k in df.columns}
    if not hit:
        return df
    return df.rename(columns=hit)


def apply_columns(df: pd.DataFrame, columns_map) -> pd.DataFrame:
    """按列映射筛列 + 改名。**列不存在时保留该列位置但留空**（不静默丢列）。"""
    if not columns_map:
        return df
    have = {f for f, _ in columns_map if f in df.columns}
    if not have:
        # 一个都没匹配上：给一张只有目标列名的空表，让用户一眼看出"列名对不上"
        return pd.DataFrame(columns=[t for _, t in columns_map])
    keep = [f for f, _ in columns_map if f in df.columns]
    sub = df[keep].copy()
    sub.columns = [t for f, t in columns_map if f in df.columns]
    return sub


# ══════════════════════════════════════════════════════════════════════════
# 读取（列映射 + glob 合并 + 集中缓存）
# ══════════════════════════════════════════════════════════════════════════

def _legacy_cache_dir(cfg: dict | None = None) -> Path:
    """**老位置**（IT-419 之前）：`cache/datasrc/<配置名>/`。

    现在只被「整目录清缓存」用来扫尾（旧版本的登记簿 / 成品 pkl / 空壳目录）——
    新代码一行都不往这儿写了。保留它是因为从旧版本升上来的机器可能还留着这个目录。
    """
    cfg = cfg or load_cfg()
    profile = safe_name(cfg.get("profile_name") or "默认")
    return PROJECT_DIR / LEGACY_CACHE_ROOT / profile


def _cfg_sig(t: dict) -> str:
    """读取参数的指纹（Sheet / 跳过行 / 列映射 / 多输出）。IT-313。

    原来的缓存指纹只看源文件（路径 + mtime + size），于是**改了列映射或 Sheet 之后缓存照旧命中** ——
    用户会看到"我明明改了、读出来还是老样子"（实测踩到：配置 6 列，读出来 24 列）。
    把读取参数并进指纹，改配置即自动重读；老 manifest 没这个字段 → 自动视为失效重读一次。
    """
    import hashlib, json as _json
    payload = _json.dumps({
        "sheet": t.get("sheet", 0),
        "skiprows": t.get("skiprows"),
        "columns": normalize_columns(t.get("columns")),
        "rename": normalize_rename(t.get("rename")),      # IT-329：改列名也要触发重读
        "outputs": t.get("outputs"),
        "union": sorted(str(x) for x in (t.get("union") or [])),   # IT-346：改了拼接来源要重读
        "union_tag": str(t.get("union_tag") or "").strip(),        # IT-346：改了来源列名也要重读
        "merge": str(t.get("merge") or "auto").strip().lower(),    # IT-407：改了「多文件怎么处理」也要重读
    }, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def data_keys_of(key: str, cfg: dict | None = None) -> list[str]:
    """某个文件表（xxx_path）产出哪些「内存数据表名」（street_town 这种）。

    工作台读表后要按**数据表名**注册进会话内存 —— 因为下游的浏览 / 整合 / 可视化都是按
    数据表名找表的（工作台自己的 key 是文件级）。跟 table_status 的 data_keys 同一口径。
    """
    cfg = cfg or load_cfg()
    t = get_table(key, cfg)
    if not t:
        return []
    if t.get("outputs"):
        return [o.get("data_key") for o in t["outputs"] if o.get("data_key")]
    try:
        import config as C
        dks = list((getattr(C, "FILE_KEY_TO_DATA", {}) or {}).get(key) or [])
        if dks:
            return dks
    except Exception:
        pass
    # IT-359：没进 FILE_KEY_TO_DATA 的新表（用户在工作台自己登记的，如 core_business_info_zk）
    #   读取时就落在 key 本名下 —— 读表端一直是 `data_keys_of(key) or [key]`（app.py 读表接口）。
    #   这里补齐同一回退，否则「读成功了、数据页却因为 dks=[] 显示还没配好读取口径」，
    #   每加一张新表都得回来补映射（IT-358 的 zk/yg/其它企业三张就全踩了）。
    return [key]


# ══════════════════════════════════════════════════════════════════════════
# IT-418：与管线链共用「文件级缓存」—— 把原来的两份缓存并成一份
# ══════════════════════════════════════════════════════════════════════════
# 背景：本层原来自己存一份「成品缓存」(cache/datasrc/<配置名>/<key>.pkl)，
#   而管线链（loader → utils.read_or_convert）另存一份「文件级缓存」(cache/readcache)。
#   同一份源数据因此在磁盘上存了两遍，改源文件后两条链还各读一次 Excel。
# 现在改成：本层读源文件时**直接复用**文件级缓存，不再另存成品 pkl。
# 顺带（IT-419）：原来那份 manifest 登记簿也从 `cache/datasrc/<配置名>/` 搬到了
#   `configs/datasource.meta.json` —— `cache/` 下从此只剩 readcache/ 一个目录。
#   老路径 `_pkl_path()`（只用来定位旧成品）随之删掉：本层已经没有任何"按表名存的文件"了。

def _file_cache_pkl(source, cfg: dict | None = None):
    """某个源文件在「文件级缓存」(cache/readcache) 里的位置（只算路径，不判断存在）。

    公式与 utils.read_or_convert 共用一处（utils.source_cache_path）——两边一旦各算各的，
    就会各写一份、合并白做。算不出来返回 None。
    """
    try:
        import utils
        return Path(utils.source_cache_path(str(source)))
    except Exception:
        return None


def _cache_root(cfg: dict | None = None) -> Path:
    """文件级缓存（cache/readcache）的根目录 —— 清单里 `rel` 就是相对它的路径。"""
    try:
        import config as _cfg
        rel = str(getattr(_cfg, "CACHE_CENTRAL_DIR", "cache/readcache") or "cache/readcache")
    except Exception:
        rel = "cache/readcache"
    p = Path(rel)
    return p if p.is_absolute() else (PROJECT_DIR / p)


def _rel_cache_name(p, n_files: int = 1) -> str:
    """缓存文件 → 「相对 cache/readcache 的短名」，多文件时补一个 +N。"""
    try:
        rel = str(Path(p).relative_to(_cache_root()))
    except Exception:
        rel = Path(p).name
    return rel if n_files <= 1 else f"{rel}（+{n_files - 1}）"


def _shared_cache_ok(cfg: dict | None = None) -> dict:
    """{表 key: 能不能与管线链共用文件级缓存}（IT-418）。

    共用缓存的前提是**两边算出来的缓存键完全一样**。缓存键由 utils.read_or_convert 决定：
    键 = 源文件路径，**只有打开 add_sheet_suffix 才带 sheet 名**（全项目只有商机那一处打开）。
    所以同一份源文件被两张表按**不同 sheet** 读时，本层若照常共享，两张表会算出**同一个
    缓存文件**、互相覆盖 ⇒ 读串数据。本项目恰好有 3 组表在读同一个文件：

      五小+TOP20反馈清单  → five_small / grid_top20
      AllParamsExport_…   → opportunity_cb / opportunity_jf
      企业市场/其它企业    → central_municipal_soe / big_losing_bid_companies / key_soe_customers
    这些表一律不共享（退回直读源文件：慢一点、但绝不会读错），其余照常共享。

    `skiprows` 同理不在缓存键里 —— 配了跳行的表也不能共享，否则会与不跳行的读取串台。
    """
    cfg = cfg or load_cfg()
    sheets_of = {}                                  # 源文件 → 它被用到的 sheet 集合
    for t in (cfg.get("tables") or []):
        f = str(t.get("file") or "")
        if not f:
            continue
        sheet = t.get("sheet")
        sheets_of.setdefault(f, set()).add(str(0 if sheet in (None, "") else sheet))
    out = {}
    for t in (cfg.get("tables") or []):
        key = t.get("key")
        if not key:
            continue
        f = str(t.get("file") or "")
        out[key] = (len(sheets_of.get(f) or ()) <= 1) and not t.get("skiprows")
    return out


# ── 登记簿（IT-419）：configs/datasource.meta.json ──
#   一个东西一个文件：登记簿只归本层写、表配置只归 save_cfg 写，两边永远不打架。

def _manifest_path(cfg: dict | None = None) -> Path:
    """登记簿所在文件 —— 留个函数，让"登记簿在哪个文件"只有一个答案。"""
    return META_PATH


def _load_manifest(cfg: dict | None = None) -> dict:
    try:
        if META_PATH.exists():
            with open(META_PATH, encoding="utf-8") as fh:
                m = json.load(fh)
            return m if isinstance(m, dict) else {}
    except Exception:
        pass
    return {}


def _save_manifest(m: dict, cfg: dict | None = None) -> None:
    """原子写登记簿；空登记簿（整本清掉了）就**删文件**，不留一个 `{}` 空壳。"""
    try:
        if not m:
            if META_PATH.exists():
                META_PATH.unlink()
            return
        META_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = str(META_PATH) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(m, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, META_PATH)
    except Exception:
        pass


def files_hash(paths: list[Path]) -> str | None:
    """路径 + mtime + size 拼成的指纹：任何一个源文件被改/被换，指纹就变。

    为什么带上完整路径：换根目录后即使文件名一样，也该判定为「不是同一份数据」，
    自动重读而不是拿旧缓存糊弄。
    """
    parts = []
    for p in paths:
        try:
            st = p.stat()
        except Exception:
            return None
        parts.append(f"{p}|{st.st_mtime:.4f}|{st.st_size}")
    return "||".join(parts)


def _read_one(path: Path, sheet, skiprows=None, shared=True, force=False) -> pd.DataFrame:
    """读单个文件。Excel 走 utils.read_excel_smart（calamine 优先）；csv 走编码自动识别。

    IT-418：`shared=True` 时 Excel 改走 utils.read_or_convert —— 也就是**管线链那份
    文件级缓存**，两条链从此共用同一份原料，不再各存一份。参数（sheet / skiprows /
    add_sheet_suffix）必须与 loader 那边完全一致，否则缓存键对不上就白共享；调用方用
    `_shared_cache_ok()` 保证「同一文件被多张表按不同 sheet 读」的表不走这条路。
    """
    suffix = path.suffix.lower()
    if suffix == ".csv":
        # ═══ IT-348：原来这行是 `pipe._read_csv_auto(str(path))` —— **参数和返回值都错了**：
        #   `_read_csv_auto` 收的是**文件字节**（内部 io.BytesIO）、回的是**三元组 (df, 编码, 尝试记录)**。
        #   传字符串路径 → 立刻抛异常 → 被 except 吞掉 → 退回 `pd.read_csv(path)`（默认 utf-8）→
        #   **GBK 的 CSV 直接卡住**「'utf-8' codec can't decode byte 0xbc」。
        #   实测收入表目录里「10月是 GBK / 11月是 UTF-8」两种编码混放 —— 换个月份的文件就读不出来。
        #   ⚠ IT-418：CSV 刻意**不走**共享缓存 —— read_or_convert 对「同名前缀的 csv」是当
        #     数据源本身处理（有意不缓存），这里保持原有编码兜底逻辑，行为一字不变。
        try:
            import pipeline as pipe
            with open(path, "rb") as fh:
                df, _enc, _tried = pipe._read_csv_auto(fh.read())
            return df
        except Exception:
            # 兜底也别写死编码（WPS / Excel「另存为 CSV」默认就是 GBK）
            for _enc in ("utf-8-sig", "utf-8", "gbk", "gb18030", "latin-1"):
                try:
                    return pd.read_csv(path, encoding=_enc)
                except UnicodeDecodeError:
                    continue
            raise
    import utils
    if shared:
        # IT-418：走文件级缓存（与管线链共用同一份）。参数刻意与 loader 的调用对齐 ——
        #   不开 add_sheet_suffix（loader 也只对商机那一处开），键对不上就共享不到。
        try:
            return utils.read_or_convert(
                "", str(path),
                sheet_name=sheet if sheet not in (None, "") else 0,
                skiprows=int(skiprows) if skiprows else None,
                force=bool(force), _hint=False,
            )
        except Exception:
            pass          # 这条路出问题（缓存坏了 / 文件异常）→ 退回直读，绝不因此读不出表
    kw = {"sheet_name": sheet if sheet not in (None, "") else 0}
    if skiprows:
        kw["skiprows"] = int(skiprows)
    return utils.read_excel_smart(str(path), **kw)


def _stale_cache_read(t: dict, cfg: dict):
    """IT-421：源文件解析不到时，试按「共享缓存」兜底读。返回 (df, pkl路径, 缓存时间) 或 None。

    管线链（utils.read_or_convert）本来就会在源文件丢失时回退旧缓存；数据源页原来在
    resolve_files 返空时直接 raise —— 用户一删源文件整张表打不开。这里按**同一条公式**
    把缓存位置算出来（纯字符串计算，不需要源文件存在），pkl 在就读它，并让调用方标
    stale=True 提示前台「读的是缓存」。

    ⚠ 三个不兜（宁缺毋滥）：
      · 非共享缓存表（_shared_cache_ok 为假）：缓存里存的是选过 Sheet / 跳过行的中间态，
        直接拿来当真表数据会串味；
      · 通配写法（含 * ? [）：多文件合并的缓存键算不准，兜了可能张冠李戴；
      · 带 union 拼接的表：缓存只有本表原料，兜了会悄悄少拼几块。
    """
    key = t.get("key")
    if not key or not _shared_cache_ok(cfg).get(key, False):
        return None
    pat = str(t.get("file") or "").strip().replace("\\", "/")
    if not pat or any(ch in pat for ch in "*?["):
        return None
    if t.get("union"):
        return None
    # 后缀不重要 —— 缓存键本来就是「去后缀的路径」（_strip_source_ext），配置里写不写后缀都指同一份
    full = pat if os.path.isabs(pat) else (f"{base_path_of(cfg)}/{pat}" if base_path_of(cfg) else pat)
    pkl = _file_cache_pkl(full, cfg)
    if not pkl or not pkl.exists():
        return None
    try:
        # ⚠ 必须走 utils._read_pickle_cached —— 缓存是 pickle+gzip 落盘的，
        #   裸 pd.read_pickle 会报「invalid load key '\x1f'」（gzip 魔数）。
        import utils
        df = utils._read_pickle_cached(pkl)
        if df is None or len(df) == 0:
            return None
        try:
            at = datetime.fromtimestamp(pkl.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        except Exception:
            at = "未知时间"
        return df, pkl, at
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════════════
# 数据体检（IT-420）：扫每列取值的「前缀形态」，点名混杂档 —— 不改数据、不静默替换
# ══════════════════════════════════════════════════════════════════════════

def inspect_table(df: pd.DataFrame, max_cols: int = 60, sample_n: int = 5) -> dict:
    """逐列检查取值形态，找出「形态混杂」的列。只读不改，结果给人看。

    判据（用户 2026-09-30 拍板）：**有前缀的，前缀必须合法** —— 合法前缀＝该列实际
    出现过的非 null 字母前缀（如 CO: / KKCA:）；「null:」单独点名；完全无前缀的另列
    一档。刻意**不写死**「必须 CO:」—— 客户服务编号那列还有 4,271 条无前缀、7 条
    KKCA:，写死会一口气误报 4,368 条。
    空值（NaN）与纯空白都归「空白」档 —— 对用的人来说都是「这一格没内容」。
    """
    cols = [c for c in df.columns if df[c].dtype == object][:max_cols]
    out = []
    for c in cols:
        try:
            raw = df[c]
            isna = raw.isna()
            sv = raw[~isna].astype(str).str.strip()            # 非空值（参与前缀分析）
            blank_mask = isna | raw.astype(str).str.strip().eq("")   # 对齐 df.index
        except Exception:
            continue
        total = int(len(raw))
        if not total:
            continue
        blank_n = int(blank_mask.sum())
        has_colon = sv.str.contains(":", regex=False)
        if not bool(has_colon.any()):
            if blank_n:
                out.append({"col": str(c), "total": total, "prefixes": [],
                            "none_n": 0, "blank_n": blank_n, "null_n": 0,
                            "problems": [f"空白 {blank_n} 条"],
                            "samples": {"null": [], "none": [],
                                        "blank": _inspect_sample_blank(df, c, blank_mask, sample_n)}})
            continue
        pre = sv.str.extract(r"^([A-Za-z][A-Za-z0-9_]{0,19}):", expand=False)
        vc = pre.dropna().value_counts()
        prefixes = [[str(k), int(v)] for k, v in vc.items()]
        null_n = int(vc.get("null", 0))
        none_n = int(pre.isna().sum())                          # 非空且无前缀（sv 里已无空白）
        legit = [p for p, _n in prefixes if p != "null"]
        probs = []
        if null_n:
            probs.append(f"「null:」前缀 {null_n} 条 —— 疑似上游把空值拼成了文本")
        if legit and none_n:
            probs.append(f"无前缀 {none_n} 条 —— 与带前缀（{'、'.join(legit[:3])}…）的混在同一列")
        if blank_n:
            probs.append(f"空白 {blank_n} 条")
        if not probs:
            continue                       # 干净列不进报告，避免刷屏
        out.append({
            "col": str(c), "total": total, "prefixes": prefixes,
            "none_n": none_n, "blank_n": blank_n, "null_n": null_n,
            "problems": probs,
            "samples": {
                "null": _inspect_sample(df, sv, pre == "null", sample_n) if null_n else [],
                "none": _inspect_sample(df, sv, pre.isna(), sample_n) if none_n else [],
                "blank": _inspect_sample_blank(df, c, blank_mask, sample_n) if blank_n else [],
            },
        })
    return {"columns": out, "scanned": len(cols), "total_cols": int(df.shape[1]),
            "total_rows": int(len(df))}


def _inspect_sample(df: pd.DataFrame, sv: pd.Series, mask, n: int = 5) -> list:
    """命中行抽几条样例：[第几行(从 1 起), 值截断 40 字]，方便回表里找人。

    ⚠ mask 与 sv（非空子集）对齐，**不**与 df 整表对齐 —— 行号走 sv.index 取。
    """
    try:
        idx = sv.index[mask][:n]
        return [[int(df.index.get_loc(i)) + 1, str(sv.at[i])[:40]] for i in idx]
    except Exception:
        return []


def _inspect_sample_blank(df: pd.DataFrame, col, mask_full, n: int = 5) -> list:
    """空白档样例 —— mask 与**整表**对齐（空白含 NaN，不在 sv 里）。"""
    try:
        return [[int(df.index.get_loc(i)) + 1, "（空）"]
                for i in df.index[mask_full][:n]]
    except Exception:
        return []


def read_table(key: str, force: bool = False, limit_rows: int | None = None,
               cfg: dict | None = None) -> dict:
    """读一张表。返回 {df, from_cache, files, cached_at, …}。

    IT-418 起流程：解析文件 → 逐文件读（复用**文件级缓存** cache/readcache，与管线链共用
    同一份原料）→ 应用列映射/改名 → 多文件按序 concat / union → 登记 manifest 元信息。
    **不再另存成品 pkl** —— 缓存只剩 readcache 一份，改源文件后两条链也只重读一次 Excel。
    """
    cfg = cfg or load_cfg()
    t = get_table(key, cfg)
    if not t:
        raise FileNotFoundError(f"配置里没有这张表：{key}")
    if not t.get("file"):
        raise ValueError(f"表「{t.get('label') or key}」还没配文件路径")

    # IT-407（0g-②）：`merge` 显式开关传给 resolve_files（auto=现状 / all=全拼 / latest=只取最新一份）
    paths = resolve_files(t["file"], base_path_of(cfg), t.get("merge"))
    # ── IT-421：源文件全丢了 → 先试共享缓存兜底，别一上来就 raise ──
    if not paths:
        _fb = _stale_cache_read(t, cfg)
        if _fb is not None:
            df, _pkl, _at = _fb
            out = df.head(int(limit_rows)) if limit_rows else df
            return {"df": out, "from_cache": True, "stale": True,
                    "stale_reason": "source_missing", "files": [], "file_count": 0,
                    "cached_at": _at, "cache_path": str(_pkl),
                    "warn": f"源文件已找不到（{t['file']}），显示的是缓存数据（缓存于 {_at}）。找回源文件后重新读取即可恢复。"}
        raise FileNotFoundError(
            f"没找到文件：{t['file']}（根目录 {base_path_of(cfg) or '未设置'}），缓存里也没有可用的备份数据")

    # 🔴 IT-346：纵向拼接（用户 2026-09-22：「比如说选择了两张表，那最后可不可以实现对两张表
    #   进行拼接，如果选择一张表，那就是读这一张表的信息。如果选择了两张，就对它进行拼接」）
    #   配置：本表的 `union` 列出**其它表 key** → 读完本表再把它们按列并集摞上来。
    #   列规则（用户原话）：「如果有的表列多，按列多的表最后作为 columns，没有的填充空」。
    #   选 0/1 张 = 普通读表；≥2 张才真的拼。
    union_items = []                    # [(那张表的配置, 它的文件列表)]
    for _k2 in [str(x) for x in (t.get("union") or []) if x]:
        if _k2 == key:
            continue                    # 别把自己拼进来（配置手滑也兜住）
        _t2 = get_table(_k2, cfg)
        if not _t2 or not _t2.get("file"):
            continue
        _p2 = resolve_files(_t2["file"], base_path_of(cfg), _t2.get("merge"))
        if _p2:
            union_items.append((_t2, _p2))
    extra_paths = [p for _t2, _ps in union_items for p in _ps]

    manifest = _load_manifest(cfg)
    # ⚠ 指纹要把**被拼入的那些文件**也算上：它们更新了也该重读（不然拼出来的还是老数据）
    want = files_hash(paths + extra_paths)
    sig = _cfg_sig(t)

    # ═══ IT-418：这里原来有一段「成品缓存命中 → 直接读 pkl 返回」的短路逻辑。
    #   现在**不再另存成品缓存**了，原料由文件级缓存兜底，所以每次读表都是
    #   「读原料缓存（秒级）→ 加工（选列/改名/拼接）」。盘上少一份副本，
    #   而且源文件一改，两条链共用同一份原料 ⇒ 只重读一次 Excel（原来是各读一次）。
    shared_map = _shared_cache_ok(cfg)
    shared = bool(shared_map.get(key, False))

    frames = []
    srcs = []                                          # 每帧的来源显示名（IT-346：来源列用）
    cols_map = normalize_columns(t.get("columns"))
    ren_map = normalize_rename(t.get("rename"))       # IT-329：只改名、不筛列
    for p in paths:
        df1 = _read_one(p, t.get("sheet", 0), t.get("skiprows"), shared=shared, force=force)
        df1 = apply_columns(df1, cols_map)
        df1 = apply_rename(df1, ren_map)
        frames.append(df1)
        # IT-407（0g-④）：**通配命中多个文件时，来源值用文件名**（p.stem）——
        #   原来一律填本表中文名（`srcs.append(str(t.get("label") or key))`），而通配命中的
        #   多个文件本来就属于同一张表 ⇒ 每行来源值全一样，等于没有（用户：看不出哪行是哪年）。
        #   单文件读表仍显示表名（那才是它的来源）。union 拼进来的表也仍用它的中文名（见下）。
        srcs.append(p.stem if len(paths) > 1 else str(t.get("label") or key))
    # IT-346：被拼入的表各按**自己**的 Sheet / 列 / 改名读，再纵向摞上来
    for _t2, _ps2 in union_items:
        _cm2 = normalize_columns(_t2.get("columns"))
        _rm2 = normalize_rename(_t2.get("rename"))
        for _p2 in _ps2:
            _d2 = _read_one(_p2, _t2.get("sheet", 0), _t2.get("skiprows"),
                            shared=bool(shared_map.get(_t2.get("key"), False)), force=force)
            _d2 = apply_rename(apply_columns(_d2, _cm2), _rm2)
            frames.append(_d2)
            srcs.append(str(_t2.get("label") or _t2.get("key") or ""))
    if not frames:
        raise FileNotFoundError(f"所有匹配文件都读不出来：{[str(p) for p in paths]}")
    if len(frames) > 1:
        # 🔴 IT-346：来源列（用户 2026-09-22 认可的方案）——「针对于某些一样的数据进行拼接」时，
        #   拼完必须能看出**这一行原本是哪张表**，否则 25 年 / 26 年收入列名完全一样，拼完就分不出年份、
        #   同比无从下手。规则：只在**真的拼了**（≥2 份）时才加；单表读表一个字段都不加。
        #   · 列名 = 表配置的 `union_tag`（默认「来源」，可自定）
        #   · 值 = 各表的**中文显示名**（`商机清单·储备`），比 key 好读
        #   · 位置 = **第一列**（筛选 / 透视最顺手）
        #   · 撞名（被拼的表自己就有同名列）→ 自动让路成 `来源2`、`来源3`，绝不悄悄覆盖别人
        _tag = str(t.get("union_tag") or "").strip()
        _tagcol = ""
        if _tag:
            _tagcol, _used, _i = _tag, {str(c) for f in frames for c in f.columns}, 1
            while _tagcol in _used:
                _i += 1
                _tagcol = "{}{}".format(_tag, _i)
            for _f, _s in zip(frames, srcs):
                _f[_tagcol] = _s
        # 列取并集，**以列最多的那份为基准**排序，其余列跟在后面；没有的列自然填空（NaN）
        _widest = max(frames, key=lambda d: d.shape[1])
        _head = [str(c) for c in _widest.columns]
        _rest = [c for c in dict.fromkeys([str(c) for f in frames for c in f.columns]) if c not in _head]
        df = pd.concat(frames, ignore_index=True)
        _order = _head + _rest
        if _tagcol:
            _order = [_tagcol] + [c for c in _order if c != _tagcol]
        df = df[[c for c in _order if c in df.columns]]
    else:
        df = frames[0]

    # IT-418：只登记元信息（行/列/时间/指纹），**不再另存成品 pkl** ——
    #   数据本身已经在共用的文件级缓存里了（字段 `pkl_path` 指向它，只是给人看的）。
    #   清单 / 表概况要的 rows/cols/时间都从这份登记簿取，省掉"为了显示行数去真读 65 万行"。
    # IT-419：登记簿是 configs/datasource.meta.json（独立文件），下面这行只写它。
    _shared_files = [x for x in (_file_cache_pkl(p) for p in paths) if x]
    try:
        manifest[key] = {
            "label": t.get("label") or key,
            "file_pattern": t["file"],
            "resolved_files": [str(p) for p in paths],
            "files_hash": want,
            "cfg_sig": sig,
            "rows": int(len(df)), "cols": int(df.shape[1]),
            "shared": shared,
            "pkl_path": str(_shared_files[0]) if _shared_files else "",
            "loaded_at": _now(),
        }
        _save_manifest(manifest, cfg)
    except Exception:
        pass

    out = df.head(int(limit_rows)) if limit_rows else df
    return {"df": out, "from_cache": False, "files": [str(p) for p in paths],
            "cached_at": _now(), "cache_path": str(_shared_files[0]) if _shared_files else ""}


# ══════════════════════════════════════════════════════════════════════════
# 试读探测（配表时先验证，别等加载才发现文件/Sheet/列名写错）
# ══════════════════════════════════════════════════════════════════════════

def _preview_rows(df, n: int) -> list:
    """把前 n 行转成「给前端看」的字符串矩阵（空值留空字符串）。

    🔴 IT-452 顺带修：**pandas 3.0 的 `astype(str)` 不会把数值列的 NaN 变成字符串** ——
       实测 `pd.DataFrame({"a":[1.0,float("nan")]}).astype(str)` → `[['1.0', nan]]`（仍是 float nan）。
       于是 `json.dumps` 写出**裸 NaN 字面量**：`["1",NaN,"1.0"]` —— 那不是合法 JSON，
       浏览器 `JSON.parse` 抛「Unexpected token 'N'」，而前端 `api()` 的错误分支里
       `res.text()` 又因为 body 已被 `res.json()` 消费只能拿到空 ⇒ 界面显示
       **「试读失败：服务返回异常(200)：无内容」**（试读任何有空值的表都必现，且完全猜不到原因）。
       口径与 `/api/ds/read` 一致（那边早有这行清洗，probe 这条路漏了）。
    """
    d = df.head(n).astype(object)
    return d.where(d.notna(), "").astype(str).values.tolist()


def probe(file_pattern: str, sheet=None, skiprows=None, base_path: str | None = None,
          head_rows: int = 5) -> dict:
    """试读：返回匹配到的文件清单、Sheet 列表、前几行预览、列名。

    不做缓存、不落盘 —— 只是"让你看一眼对不对"。

    🔧 性能修复（2026-10-24，待办 C①）：原来用 read_excel_smart(sheet_name=None) 把
    **整本工作簿全部 Sheet 的全部行**读进内存（65 万行的表稳定 ~60 秒）；CSV 也整表读。
    试读的承诺是"只看一眼"，所以改成：
      · Sheet 名：pd.ExcelFile 只读工作簿目录（元数据，不解析数据区）；
      · 预览行：openpyxl read_only 流式取前 skiprows+head_rows+1 行就停；
      · CSV：pd.read_csv(nrows=…) 截断读取；总行数用二进制换行扫描估（毫秒级）。
    """
    paths = resolve_files(file_pattern, base_path)
    out = {"file_pattern": file_pattern, "files": [str(p) for p in paths],
           "file_count": len(paths), "sheets": [], "columns": [], "rows": [], "total_rows": None}
    if not paths:
        out["error"] = f"没匹配到文件（根目录 {base_path or base_path_of() or '未设置'}）"
        return out
    first = paths[0]
    suffix = first.suffix.lower()
    try:
        if suffix == ".csv":
            # IT-418：probe 的承诺是「不做缓存、不落盘」，所以这里**不走**共享缓存
            #   （那条路未命中时会写 pkl）—— 试读就该是一次干净的只看一眼。
            skip = int(skiprows or 0)
            import utils as _u
            enc = _u._sniff_encoding(str(first)) or "utf-8-sig"
            kw = {"nrows": skip + 1 + head_rows, "low_memory": False, "encoding": enc}
            if skip:
                kw["skiprows"] = skip
            df = None
            for cand in (enc, "utf-8-sig", "utf-8", "gbk", "gb18030"):
                try:
                    kw["encoding"] = cand
                    df = pd.read_csv(first, **kw)
                    break
                except UnicodeDecodeError:
                    continue
            if df is None:
                raise ValueError(f"无法识别编码: {first}")
            out["sheets"] = ["(csv)"]
            out["columns"] = [str(c) for c in df.columns]
            out["rows"] = _preview_rows(df, head_rows)
            out["total_rows"] = _count_lines_fast(first)
            return out

        # Excel：① 先试「只读共享缓存」——已正式读过/加载过的表直接秒出预览。
        #   （试读的承诺是"不写缓存、不落盘"，**读**现成缓存不违背；缓存坏了就地走慢路径。）
        import utils
        try:
            cache_p = utils.source_cache_path(str(first), sheet, False, fmt="pickle")
            if os.path.exists(cache_p) and utils._cache_is_fresh(cache_p, str(first), "auto"):
                cdf = utils._read_pickle_cached(cache_p)
                if isinstance(cdf, pd.DataFrame):
                    from openpyxl import load_workbook as _lwb  # Sheet 下拉还是要目录信息
                    _wb = _lwb(str(first), read_only=True)
                    try:
                        out["sheets"] = [str(s) for s in _wb.sheetnames]
                    finally:
                        _wb.close()
                    out["sheet_used"] = sheet if sheet in out["sheets"] else (out["sheets"][0] if out["sheets"] else None)
                    skip = int(skiprows or 0)
                    head = cdf.head(head_rows).copy()
                    out["columns"] = [str(c) for c in cdf.columns]
                    out["rows"] = _preview_rows(head, head_rows)
                    out["total_rows"] = int(len(cdf))
                    return out
        except Exception:
            pass                                   # 缓存路径任何问题都不拦主流程

        # ② 缓存没有 → 先走 XML 流式预览（任何大文件都应秒级；只解用到的共享串）
        try:
            pv = _preview_excel_xml(first, sheet, int(skiprows or 0), head_rows)
            out["sheets"] = [str(x) for x in pv["sheets"]]
            out["sheet_used"] = sheet if sheet in out["sheets"] else (out["sheets"][0] if out["sheets"] else None)
            cv = _cells_to_preview(pv["rows"], int(skiprows or 0), head_rows, pv["total"])
            out["columns"] = cv["columns"]
            out["rows"] = cv["rows"]
            out["total_rows"] = cv["total_rows"]
            if cv["rows"] or cv["columns"]:
                return out
        except Exception:
            pass                                   # XML 路径任何意外 → openpyxl 兜底

        # ③ 最终兜底：openpyxl read_only 只开**一次**簿：Sheet 名 + 流式取前几行。
        #    （此前用 pd.ExcelFile 拿 Sheet 名又 load_workbook 拿数据，等于开两次簿，
        #      大表各 ~16s；read_only 下 sheetnames / max_row / 前 6 行都不扫数据区。）
        from openpyxl import load_workbook
        wb = load_workbook(str(first), read_only=True, data_only=True)
        try:
            out["sheets"] = [str(s) for s in wb.sheetnames]
            target = sheet
            if target in (None, "") or target not in wb.sheetnames:
                target = wb.sheetnames[0] if wb.sheetnames else None
            out["sheet_used"] = target
            ws = wb[target] if target is not None else wb.active
            skip = int(skiprows or 0)
            want = skip + 1 + head_rows          # 跳过行 + 表头 + 预览行
            vals = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= want:
                    break
                vals.append(list(row))
            total = ws.max_row                   # read_only 下来自 dimension，不扫数据
        finally:
            wb.close()
        if vals:
            header = vals[skip] if len(vals) > skip else []
            data = vals[skip + 1:]
            width = max(len(r) for r in vals)
            header = list(header) + [None] * (width - len(header))
            cols = [f"Unnamed: {i}" if h is None or str(h).strip() == "" else str(h).strip()
                    for i, h in enumerate(header)]
            df = pd.DataFrame([r + [None] * (width - len(r)) for r in data], columns=cols)
            out["columns"] = [str(c) for c in df.columns]
            out["rows"] = _preview_rows(df, head_rows)
            out["total_rows"] = max(int(total) - skip - 1, 0) if total else None
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _count_lines_fast(path: Path) -> int:
    """二进制换行计数（估 CSV 总行数，毫秒级；引号内换行会略高估——预览级精度足够）。"""
    n = 0
    with open(path, "rb") as fh:
        for buf in iter(lambda: fh.read(1 << 20), b""):
            n += buf.count(b"\n")
    return max(n - 1, 0)          # 减表头；与正式读取的「数据行数」口径对齐


# ── 预览专用的轻量 XML 读法（大文件秒级）───────────────────────────────
def _xml_unescape(s: str) -> str:
    if "&" not in s:
        return s
    s = (s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
          .replace("&apos;", "'"))
    # 数字字符实体（WPS 导出常用 &#23458; 形式写中文；注意先于 &amp; 处理）
    def _ent(m):
        g = m.group(1)
        try:
            return chr(int(g[1:], 16) if g[0] in "xX" else int(g))
        except (ValueError, OverflowError):
            return m.group(0)
    s = _re_global.sub(r"&#([xX][0-9a-fA-F]+|\d+);", _ent, s)
    return s.replace("&amp;", "&")


def _date_style_indexes(zf) -> set:
    """styles.xml → 日期格式的样式号集合（内置 14-22/45-47 + 自定义含 ymdhs 的）。"""
    import re as _re2
    from xml.etree.ElementTree import fromstring as _xfrom2
    NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    try:
        root = _xfrom2(zf.read("xl/styles.xml"))
    except KeyError:
        return set()
    date_fmts = {14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47}
    for nf in root.iter(f"{NS}numFmt"):
        try:
            code = (nf.get("formatCode") or "").lower()
            if any(ch in code for ch in "ymdhs"):
                date_fmts.add(int(nf.get("numFmtId")))
        except (TypeError, ValueError):
            continue
    out = set()
    cx = next((el for el in root.iter(f"{NS}cellXfs")), None)   # 只认 cellXfs（单元格的 s= 索引）
    if cx is None:
        return out
    for i, xf in enumerate(cx.findall(f"{NS}xf")):
        try:
            if int(xf.get("numFmtId", 0)) in date_fmts:
                out.add(i)
        except ValueError:
            continue
    return out


def _excel_num_to_datetime(num: float):
    """Excel 序列数 → datetime（与 openpyxl 同口径；预览显示用）。

    值域护栏：序列数超出 1900-01-01 ~ 9999-12-31 的（如拿日期样式存的大数 ID），
    openpyxl 会抛异常——退回整数显示，别让 .0 后缀露出来。"""
    if not (60 <= num <= 2958465):
        return int(num) if float(num).is_integer() and abs(num) < 2 ** 53 else num
    try:
        from openpyxl.utils.datetime import from_excel
        return from_excel(num)
    except Exception:
        return int(num) if float(num).is_integer() and abs(num) < 2 ** 53 else num


def _preview_excel_xml(path: Path, target_sheet, skip: int, head_rows: int):
    """流式解析 xlsx：Sheet 名 + 前 N 行 + 总行数。不整表载入、只解用到的共享字符串。

    openpyxl 在 load_workbook 时就把整个 sharedStrings.xml 解析成表（百万字符串的
    大表要十几秒）；这里改为：zip 流式读 sheet XML 的前 N 个 <row>，收集用到的
    shared-string 下标，再流式扫 sharedStrings.xml **只取那几个下标**，扫到最大
    下标即停。任何意外由调用方兜底回 openpyxl 慢路径。
    """
    import zipfile
    import re as _re
    from xml.etree.ElementTree import fromstring as _xfrom

    NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    with zipfile.ZipFile(path) as zf:
        wb = _xfrom(zf.read("xl/workbook.xml"))
        rels = _xfrom(zf.read("xl/_rels/workbook.xml.rels"))
        rid2tgt = {r.get("Id"): r.get("Target") for r in rels}
        sheet_els = list(wb.iter(f"{NS}sheet"))
        sheets = [s.get("name") for s in sheet_els]
        tgt = target_sheet if target_sheet in sheets else (sheets[0] if sheets else None)
        if tgt is None:
            return {"sheets": sheets, "rows": [], "total": None}
        rid = next(s.get(f"{RNS}id") for s in sheet_els if s.get("name") == tgt)
        part = rid2tgt.get(rid, "")
        part = part if part.startswith("xl/") else "xl/" + part.lstrip("/")

        # ① 流式抓前 want+2 段 <row>（自闭合空行也收）；顺带拿 dimension 的总行数
        want = skip + 1 + head_rows
        segs, total = [], None
        dimension = None
        with zf.open(part) as fh:
            tail = b""
            while len(segs) < want + 2:
                chunk = fh.read(1 << 20)
                at_end = not chunk
                buf = tail + chunk if chunk else tail
                if not buf:
                    break
                if dimension is None:
                    dm = _re.search(rb'<dimension ref="[A-Z]+\d+:[A-Z]*(\d+)"', buf)
                    if dm:
                        dimension = int(dm.group(1))
                pos = 0
                while len(segs) < want + 2:
                    s0 = buf.find(b"<row", pos)
                    if s0 < 0:
                        # 没有更多行开头：这批里找 dimension（一般在 sheetData 前）
                        dm = _re.search(rb'<dimension ref="[A-Z]+\d+:([A-Z]+)?(\d+)"', buf)
                        if dm and dimension is None:
                            dimension = int(dm.group(2))
                        tail = b""
                        break
                    tag_end = buf.find(b">", s0)
                    if tag_end < 0:
                        break                       # 标签被截断，留给下一批
                    if buf[tag_end - 1] == 0x2F:    # 自闭合 <row .../>
                    # 落到统一处理
                        seg_txt = buf[s0:tag_end + 1].decode("utf-8", errors="replace")
                        segs.append(seg_txt)
                        pos = tag_end + 1
                        continue
                    e0 = buf.find(b"</row>", tag_end)
                    if e0 < 0:
                        break                       # 行体被截断
                    segs.append(buf[s0:e0 + 6].decode("utf-8", errors="replace"))
                    pos = e0 + 6
                tail = buf[pos:] if pos < len(buf) else b""
                if at_end:
                    if tail:
                        dm = _re.search(rb'<dimension ref="[A-Z]+\d+:([A-Z]+)?(\d+)"', tail)
                        if dm and dimension is None:
                            dimension = int(dm.group(2))
                    break
        if dimension is None:
            for sg in segs:
                m0 = _re.match(r'<row\b[^>]*r="(\d+)"', sg)
                if m0:
                    dimension = max(dimension or 0, int(m0.group(1)))
        total = dimension

        # ①b 样式表：哪个样式号是日期格式（预览用——数值单元格带日期样式时转成日期显示）
        date_styles = _date_style_indexes(zf)

        # ② 逐段抽单元格：值 / shared 下标（占位）/ inline / 布尔 / 数值
        rows_out, need = [], set()
        for sg in segs:
            cells = {}
            for cm in _re.finditer(r'<c\b([^>]*?)(?:/>|>(.*?)</c>)', sg, _re.S):
                attrs, inner = cm.group(1) or "", cm.group(2) or ""
                rm = _re.search(r'r="([A-Z]+)\d+"', attrs)
                if not rm:
                    continue
                col = 0
                for ch in rm.group(1):
                    col = col * 26 + (ord(ch) - 64)
                col -= 1
                am = _re.search(r't="([a-zA-Z]+)"', attrs)
                t = am.group(1) if am else "n"
                vm = _re.search(r"<v>([^<]*)</v>", inner)
                tm = _re.search(r"<t[^>]*>([^<]*)</t>", inner)
                if t == "inlineStr" and tm:
                    cells[col] = _xml_unescape(tm.group(1))
                elif vm is None:
                    cells[col] = None              # 有位置无值：占位，保持列宽与对齐
                elif t == "s":
                    iv = vm.group(1).strip()
                    if iv.lstrip("-").isdigit():
                        idx = int(iv)
                        need.add(idx)
                        cells[col] = ("__S", idx)
                elif t == "b":
                    cells[col] = (vm.group(1) == "1")
                elif t in ("str", "e"):
                    cells[col] = _xml_unescape(vm.group(1))
                else:
                    raw = vm.group(1).strip()
                    try:
                        num = float(raw)
                        sm = _re.search(r's="(\d+)"', attrs)
                        if sm and int(sm.group(1)) in date_styles:
                            cells[col] = _excel_num_to_datetime(num)   # 日期样式 → 日期显示
                        elif num.is_integer() and abs(num) < 2 ** 53:
                            cells[col] = int(num)                      # 整数值 → int（23100086019648.0 → 23100086019648）
                        else:
                            cells[col] = num
                    except ValueError:
                        cells[col] = None
            rows_out.append(cells)

        # ③ 只解需要的共享字符串（扫到最大下标即停）
        if need:
            top = max(need)
            got, idx = {}, 0
            try:
                with zf.open("xl/sharedStrings.xml") as fh:
                    tail2 = b""
                    stopped = False
                    while not stopped:
                        chunk = fh.read(1 << 20)
                        buf = tail2 + chunk if chunk else tail2
                        if not buf:
                            break
                        pos = 0
                        while True:
                            s0 = buf.find(b"<si>", pos)
                            if s0 < 0:
                                tail2 = buf[-8:] if len(buf) > 8 else buf
                                break
                            e0 = buf.find(b"</si>", s0)
                            if e0 < 0:
                                tail2 = buf[s0:]
                                break
                            if idx in need:
                                seg = buf[s0 + 4:e0].decode("utf-8", errors="replace")
                                got[idx] = _xml_unescape("".join(
                                    _re.findall(r"<t[^>]*>([^<]*)</t>", seg)))
                            idx += 1
                            pos = e0 + 5
                            if idx > top:
                                stopped = True
                                break
                        if not chunk:
                            break
            except KeyError:
                pass                            # 没有 sharedStrings 部分
            for cells in rows_out:
                for k, v in list(cells.items()):
                    if isinstance(v, tuple) and v and v[0] == "__S":
                        cells[k] = got.get(v[1])
        return {"sheets": sheets, "rows": rows_out, "total": total}


def _cells_to_preview(rows_out: list, skip: int, head_rows: int, total: int | None):
    """把 _preview_excel_xml 的行字典列表组装成 {columns, rows(字符串化), total_rows}。"""
    if not rows_out:
        return {"columns": [], "rows": [], "total_rows": None}
    width = max((max(r) + 1) for r in rows_out if r) if any(rows_out) else 0
    header_cells = rows_out[skip] if len(rows_out) > skip else {}
    header = [header_cells.get(i) for i in range(width)]
    cols = [f"Unnamed: {i}" if h is None or str(h).strip() == "" else str(h)
            for i, h in enumerate(header)]
    # 重名列加 .1/.2 后缀（对齐 pandas read_excel 的 mangle 行为，如两个「CO编号」→「CO编号.1」）
    seen = {}
    cols = [seen.update({c: seen.get(c, 0) + 1}) or (c if seen[c] == 1 else f"{c}.{seen[c] - 1}")
            for c in cols]
    data = [[rows_out[j].get(i) for i in range(width)]
            for j in range(skip + 1, min(len(rows_out), skip + 1 + head_rows))]
    # 尾部只含样式不含值的空列：pandas 的取列范围不含它们，预览也剪掉
    while cols and cols[-1].startswith("Unnamed:") and all(
            (row[width - 1] is None or str(row[width - 1]).strip() == "")
            for row in (data or [[None] * width])):
        cols.pop(); width -= 1
        for row in data:
            if len(row) > width:
                row.pop()
    df = pd.DataFrame(data, columns=cols, dtype=object)   # object：None 不把整数列提升成 float（否则 23100086019648 显示成 .0）
    return {"columns": [str(c) for c in df.columns],
            "rows": _preview_rows(df, head_rows),
            "total_rows": max(int(total) - skip - 1, 0) if total else None}


# ══════════════════════════════════════════════════════════════════════════
# 状态 / 缓存清单
# ══════════════════════════════════════════════════════════════════════════

# IT-349：键已去掉 _path（income_table_26），老写法 income_table_26_path 也认
_INCOME_KEY_RE = re.compile(r"^income_table_(\d{2})(?:_path)?$")


def _resolved_of(t, paths):
    """这张表**实际读的是哪一份文件**（给界面显示"来源文件"）。

    🔴 IT-345 修：收入表必须按 `config.income_file` 的口径（当期年取最新月、对比年取与当期
      **同期同月**），不能用 resolve_files 的 glob（那是"一律取最新月"）——
      否则 25 年会显示成 12 月、而 loader 实际读的是 8 月，**显示与实际不一致比不显示更误导人**。
    """
    m = _INCOME_KEY_RE.match(str((t or {}).get("key") or ""))
    # IT-407（0g-①）：原来只返回 paths[0] ⇒ 「来源文件」永远只显示第一个文件，
    #   而实际读的是 N 份（界面骗人，用户以为只拼了一份）。改成：多个文件时写明「共 N 个文件」并列出名字。
    if m:
        try:
            import config as _cfg
            f = _cfg.income_file(m.group(1))
            if f is not None:
                return str(f)
        except Exception:
            pass
    if not paths:
        return ""
    if len(paths) == 1:
        return str(paths[0])
    _names = [p.stem for p in paths]
    _show = "、".join(_names[:3]) + ("…" if len(_names) > 3 else "")
    return f"共 {len(paths)} 个文件：{_show}"


def _resolve_note_of(t):
    """IT-345：这份表配置走没走「配置的那份不在了 → 同目录按日期取最新」的回退？

    有回退就带一句说明给界面（"实际读的是哪一份"），避免"到底读的哪份文件"说不清。
    """
    try:
        import config as _cfg
        return _cfg.resolve_note((t or {}).get("file") or "")
    except Exception:
        return ""


def table_status(cfg: dict | None = None) -> list[dict]:
    """每张表的状态：文件在不在、缓存新不新、行列数。给左栏清单打点用。

    IT-418：缓存判据从「本层成品 pkl」换成「**文件级缓存**里属于它的那些 pkl」——
    两份缓存并成一份之后，这里当然要看共用那份还在不在、新不新。
    IT-419：行/列/时间/指纹来自登记簿（`configs/datasource.meta.json`）。
    登记簿在 = 上次读表时记下的行/列，**不许为了显示它去真读表**（大表一次 20 多秒）。
    """
    cfg = cfg or load_cfg()
    manifest = _load_manifest(cfg)
    out = []
    for t in cfg.get("tables", []):
        key = t["key"]
        paths = resolve_files(t["file"], base_path_of(cfg))
        rec = manifest.get(key) or {}
        want = files_hash(paths) if paths else None
        caches = [p for p in (_file_cache_pkl(x) for x in paths) if p]
        have = [p for p in caches if p.exists()]
        cache_size = 0
        for _p in have:
            try:
                cache_size += _p.stat().st_size
            except OSError:
                pass
        if not t.get("file"):
            state = "nofile"
        elif not paths:
            state = "missing"
        elif have and len(have) == len(paths) and want and rec.get("files_hash") == want:
            state = "cached"
        elif have:
            state = "stale"       # 有缓存但源文件变了（或只缓存了其中一部分）
        else:
            state = "new"         # 还没读过
        # IT-313：这个文件产出哪些「内存数据表」—— 前端「数据预览」要按数据表名去取数
        #   （datasrc 的 key 是文件级 xxx_path，而内存里的表叫 customer_table 这种数据表名）。
        #   一对多（商机清单）取 outputs 里各条；一对一取映射表里的别名列表（第一个是主名）。
        #   IT-359：统一走 data_keys_of —— 这里原来内联复制了一份（没outputs就查映射表），
        #   新登记的表映射里没有就返回 []，读成功了数据页却显示「还没配好读取口径」。
        dks = data_keys_of(key, cfg)
        out.append({
            **t,
            "data_keys": dks,
            "state": state,
            "files": [str(p) for p in paths],
            "file_count": len(paths),
            "resolved": _resolved_of(t, paths),
            # IT-345：这份配置有没有走「配置的那份不在了 → 同目录取最新」的回退？
            #   前端在「来源文件」那一行补一句说明，避免"读的到底是哪份"说不清。
            "resolve_note": ("" if paths else _resolve_note_of(t)),
            "rows": rec.get("rows"), "cols": rec.get("cols"),
            "cached_at": rec.get("cached_at") or rec.get("loaded_at"),
            "cache_size": cache_size,
        })
    return out


def cache_list(cfg: dict | None = None) -> dict:
    """清单里每张表的缓存 —— IT-418 起指的是**文件级缓存**里属于它那些源文件的 pkl。

    一条 = 一张表（多文件时大小求和）；`rel` 给的是相对 cache/readcache 的路径，
    看得到 `客户表/8月客户表.pkl` 这种「一眼知道对应哪张表」的名字。
    """
    cfg = cfg or load_cfg()
    try:
        m = _load_manifest(cfg)
    except Exception:
        m = {}
    items = []
    for t in cfg.get("tables", []):
        paths = resolve_files(t["file"], base_path_of(cfg)) if t.get("file") else []
        ps = []
        for _x in paths:
            _p = _file_cache_pkl(_x)
            if _p and _p.exists():
                ps.append(_p)
        if not ps:
            continue
        try:
            size = sum(p.stat().st_size for p in ps)
            newest = max(p.stat().st_mtime for p in ps)
        except OSError:
            continue
        rec = m.get(t["key"]) or {}
        items.append({"key": t["key"], "label": t.get("label") or t["key"],
                      "size": size,
                      "mtime": datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M:%S"),
                      "rel": _rel_cache_name(ps[0], len(ps)),
                      "pkl": str(ps[0]),
                      "files": rec.get("resolved_files") or [str(x) for x in paths],
                      "rows": rec.get("rows"), "cols": rec.get("cols"),
                      "loaded_at": rec.get("loaded_at") or ""})
    total = sum(i["size"] for i in items)
    return {"dir": str(_cache_root(cfg)), "items": items,
            "count": len(items), "total_size": total}


def cache_clear(key: str | None = None, cfg: dict | None = None) -> dict:
    """清单个表的缓存，或整个清空（key=None）。缓存删了重读即可，不影响源文件。

    IT-418：删的是**文件级缓存**（该表源文件在 cache/readcache 里那份）—— 删完下次读表
    会重新读源文件；同时把登记簿里这条记录摘掉。
    IT-419：登记簿是**独立一个文件**（configs/datasource.meta.json），所以"清记录"就是重写它，
    跟表配置互不影响（整本清空时连文件一起删掉）。
    """
    cfg = cfg or load_cfg()
    if key:
        t = get_table(key, cfg)
        targets = []
        if t and t.get("file"):
            for x in (resolve_files(t["file"], base_path_of(cfg)) or []):
                p = _file_cache_pkl(x)
                if p:
                    targets.append(p)
        try:
            for p in targets:
                if p.exists():
                    p.unlink()
            m = _load_manifest(cfg)
            m.pop(key, None)
            _save_manifest(m, cfg)
        except Exception as e:
            raise RuntimeError(f"清理缓存失败：{e}")
        return {"cleared": [key]}

    n = 0
    for t in (cfg.get("tables") or []):
        if not t.get("file"):
            continue
        for x in (resolve_files(t["file"], base_path_of(cfg)) or []):
            p = _file_cache_pkl(x)
            if p and p.exists():
                try:
                    p.unlink()
                    n += 1
                except Exception:
                    pass
    # 登记簿整本清空（IT-419：它是配置里的一个键，不再是单独一个文件）
    try:
        _save_manifest({}, cfg)
    except Exception:
        pass
    # 顺带扫掉**老位置**的残留（IT-419 前的登记簿目录 / IT-418 前的成品 pkl）——
    #   新代码已经不往那儿写了，这里只是把从旧版本升上来的机器收拾干净。
    d = _legacy_cache_dir(cfg)
    if d.exists():
        for f in d.glob("*.pkl"):
            try:
                f.unlink()
                n += 1
            except Exception:
                pass
        try:
            _lm = d / "manifest.json"        # 老登记簿（内容已搬进 configs/datasource.json）
            if _lm.is_file():
                _lm.unlink()
        except Exception:
            pass
        try:
            d.rmdir()                        # 空了就把壳也去掉（非空会抛错，忽略）
            (PROJECT_DIR / LEGACY_CACHE_ROOT).rmdir()
        except Exception:
            pass
    return {"cleared": n}


# ══════════════════════════════════════════════════════════════════════════
# 可携带：导出 / 导入 / 体检
# ══════════════════════════════════════════════════════════════════════════

def export_cfg(cfg: dict | None = None) -> dict:
    """导出配置（**只导出可携带的部分**，便于分享）。

    global_base_path 保留但不建议依赖：导入方确认一次自己的根目录即可。

    IT-419：本机那份登记簿（`configs/datasource.meta.json`，键名 `_read_meta`）**从一开始就
    不在配置里** —— 它单独一个文件，而且 `_normalize_cfg` 见到 `_read_meta` 就摘。导出的配置里
    绝不能有「这台机器上读过多少行」这种运行态：同事导进去会以为表已经加载好了（其实没有），
    而那些行/列数还是**别人那台机器的数据版本**。
    """
    cfg = _normalize_cfg(cfg or load_cfg())
    out = dict(cfg)
    out["exported_at"] = _now()
    return out


def check_files(cfg: dict | None = None, base_path: str | None = None) -> dict:
    """体检：逐表检查源文件在不在，返回缺失清单（导入配置后第一件事就用它）。"""
    cfg = cfg or load_cfg()
    base = (base_path if base_path is not None else base_path_of(cfg))
    ok, missing = [], []
    for t in cfg.get("tables", []):
        paths = resolve_files(t["file"], base)
        if paths:
            ok.append({"key": t["key"], "label": t.get("label") or t["key"], "files": len(paths)})
        else:
            missing.append({"key": t["key"], "label": t.get("label") or t["key"], "file": t.get("file")})
    return {"base_path": base, "ok": ok, "missing": missing,
            "ok_count": len(ok), "missing_count": len(missing)}


def import_cfg(data: dict, base_path: str | None = None) -> dict:
    """导入一份配置。base_path 非空则用它当根目录（导入方选自己的数据位置）。"""
    if not isinstance(data, dict) or "tables" not in data:
        raise ValueError("这不是一份有效的数据源配置（缺 tables）")
    cfg = _normalize_cfg(data)
    if base_path:
        cfg["global_base_path"] = _norm_base(base_path)
    save_cfg(cfg)
    return cfg
