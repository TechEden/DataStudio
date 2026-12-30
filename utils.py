# -*- coding: utf-8 -*-
"""工具函数：排序、Excel→缓存读取、人员代号转换。

读取层三段式：
    源文件（.xlsx/.xls/.xlsm，少数表本身就是 .csv）
        → 统一用 read_excel_smart() 读（优先 calamine，缺包回退 openpyxl）
        → 落一份本地缓存（默认 pickle），下次直接读缓存，不再碰 Excel
    缓存格式见 config.CACHE_FORMAT，选 pickle / csv / both。
"""
import codecs
import gzip
import os
import pickle

import pandas as pd

# ── 读取层常量 ────────────────────────────────────────────────────────
# 源 Excel 允许的扩展名，按优先级探测；.xlsm 是企业常见的宏表，同样可读
_SOURCE_EXTS = (".xlsx", ".xls", ".xlsm")
# 缓存 CSV 的编码候选，按命中概率排序（本系统自己写出来的就是 utf-8-sig）
_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "gb18030")
# 判定缓存编码时只读文件头这么多字节，避免把整表读进内存
_SNIFF_BYTES = 64 * 1024

# ── 缓存格式 ──────────────────────────────────────────────────────────
# 这是本项目读取速度的最大开关，实测（Mac / 8 核 / SSD，真实业务表）：
#    格式             读 65 万行   读 31 万行   写 65 万行   类型保真
#    csv              2728 ms      4861 ms      2386 ms      否（日期列退化成字符串、NaT→nan）
#    pickle（不压缩）   482 ms       715 ms       951 ms      是（dtype 与值逐格一致）
#    pickle + gzip-1   可忽略开销    983 ms        ~1.6 s     是
# 即：pickle 回读比 CSV 快 5.7~7.7 倍，写盘也快 3~4 倍，且不丢类型。
# 再叠一层 gzip-1 后体积降到约 1/10（30 万行拜访日志 247MB → 27MB，比 CSV 的 212MB 小得多），
# 而回读仍比 CSV 快 5.3 倍 —— 所以默认 pickle + gzip。
#   pickle → 默认。最快、最保真、体积最小；缺点是二进制，不能用 Excel 打开看
#   csv    → 可直接用 Excel 打开检查，但慢、体积大、且会悄悄改数据类型（想回到旧行为用这个）
#   both   → 两个都写，读时优先 pickle；磁盘与写盘耗时都是双份，一般不必
CACHE_FORMAT_DEFAULT = "pickle"
# 各格式"读"时的候选顺序（pickle 兼容回退读老 .csv 缓存，升级后无需手工删旧缓存）
_CACHE_READ_ORDER = {
    "pickle": (".pkl", ".csv"),
    "csv":    (".csv",),
    "both":   (".pkl", ".csv"),
}
# 各格式"写"哪些文件
_CACHE_WRITE = {
    "pickle": (".pkl",),
    "csv":    (".csv",),
    "both":   (".pkl", ".csv"),
}

# pickle 缓存自描述头：自带写盘时的 pandas 版本，用于跨环境/跨版本判可用性
_PICKLE_TAG = "__wbdas_cache__"
_PICKLE_FMT = 2
_PANDAS_MAJOR = pd.__version__.split(".")[0]

# pickle 落盘时用 gzip 压一下（标准库，不新增依赖）。实测 30 万行拜访日志：
#     不压缩 247 MB，读 608 ms
#     gzip-1  27 MB，读 983 ms     ← 体积降到 11%，仍比 CSV 缓存（212 MB / 5211 ms）快 5.3 倍
# gzip-1 的压缩耗时约 650 ms，比多写 220 MB 磁盘还便宜，故用最低档。改成 0 即不压缩。
_GZIP_LEVEL = 1

# ── Excel 读取引擎探测 ────────────────────────────────────────────────
# python-calamine 读大表比 openpyxl 快数倍，但它不是 pandas 必备依赖。
# 这里统一探测一次，供 read_excel_smart() 决定用哪个引擎，避免 engine="calamine"
# 散落各处时，在未装该包的机器上直接抛 ImportError 导致整条读取链失败。
try:
    import python_calamine as _python_calamine  # noqa: F401
    HAS_CALAMINE = True
except ImportError:
    HAS_CALAMINE = False

_CALAMINE_HINTED = False


# ══════════════════════════ 一、路径解析 ══════════════════════════
def _join_path(base, rel):
    """拼接 base 与相对路径。"""
    base = str(base or "").replace("\\", "/")
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    if not base:
        return rel
    return base.rstrip("/") + "/" + rel


def _prefix_exists(stem):
    """前缀本身，或加上任一已知后缀后，是否真实存在。"""
    if os.path.exists(stem):
        return True
    return any(os.path.exists(stem + e) for e in _SOURCE_EXTS + (".csv", ".pkl"))


def _resolve_prefix(base_path, file_prefix):
    """把 file_prefix 归一成「完整路径前缀（不含扩展名）」。

    三种写法都要能读通：
    1. 常规相对写法   「本地数据文件/收入表/xxx」→ 拼 BASE_PATH；
    2. 绝对路径       「/Users/xxx/客户表」「D:/xxx/客户表」→ 原样使用。
       这是「数据源路径」里最自然的填写方式，而原实现是纯字符串相加
       （`f"{base_path}{prefix}"`），会拼成「BASE_PATH + /Users/xxx/…」这种四不像，
       等于这条路以前一次都读不通；
    3. 老写法「/测试数据/xx」（前导斜杠但其实想相对 BASE_PATH）→ 按相对处理。
       判定办法是「哪种解释能命中就用哪种，且相对优先」：这样老配置升级后行为不变，
       而粘贴完整路径（相对解释找不到）时自动走绝对路径。
       顺带也修掉了 base_path 末尾漏写斜杠就拼不出路径的问题。
    """
    p = str(file_prefix or "").replace("\\", "/")
    if len(p) > 1 and p[1] == ":":                 # Windows 盘符，必定是绝对路径
        return p.rstrip("/")
    if p.startswith("/"):
        joined = _join_path(base_path, p)
        return joined if _prefix_exists(joined) else p.rstrip("/")
    return _join_path(base_path, p)


def _remove_quietly(path):
    """删除文件，失败就算了（只读目录、被占用都不该影响主流程）。"""
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def _locate_source(stem):
    """定位源 Excel，返回 (完整路径, 扩展名)；找不到返回 (None, None)。入参 stem 已是完整前缀。

    先按 .xlsx / .xls / .xlsm 精确探测；全部失败后，再做一次「忽略大小写」的兜底扫描——
    Linux（统信 UOS）文件系统区分大小写，而 macOS 不区分：同一份 `收入表.XLSX`
    在你自己机器上一直正常，到了统信上就会直接报「找不到文件」。
    兜底只在精确探测失败后触发（正常路径零开销），且只接受文件名完全一致（仅大小写不同），
    不会把「收入表备份.xlsx」误认成「收入表.xlsx」。
    """
    stem = str(stem or "")
    for ext in _SOURCE_EXTS:
        if os.path.exists(stem + ext):
            return stem + ext, ext.lstrip(".")
    folder = os.path.dirname(stem)
    name = os.path.basename(stem).lower()
    if folder and name and os.path.isdir(folder):
        wanted = {name + e for e in _SOURCE_EXTS}
        try:
            for fn in os.listdir(folder):
                if fn.lower() in wanted:
                    return os.path.join(folder, fn), os.path.splitext(fn)[1].lstrip(".")
        except OSError:
            pass
    # 🔴 IT-356：精确探测 + 大小写兜底都失败后，再按「同目录 / 同类名 / 文件名日期取最新」兜一次。
    #   以前**只有新链** `datasrc.resolve_files` 有这一步，而老链（`loader.py` 里 18 个
    #   `_load_xxx` 全走 read_or_convert → 这里）没有 —— 于是同一份配置两条链行为不一致：
    #   改过名的文件（`260831日志全量` → `26年日志全量`）在数据源页 / 画布读得到，
    #   在「加载数据」里却报 FileNotFoundError（2026-09-23 实测：24 张里 2 张栽在这）。
    #   规则见 config.pick_latest（同目录、去掉数字与年月日再比、文件名日期优先、再看修改时间）。
    try:
        import config as _cfg
        latest, _note = _cfg.pick_latest(stem)
        if latest:
            # 🔴 只认 Excel！`.csv` 必须**留给调用方**去判断：
            #   read_or_convert 靠 `excel_path is None` 来认定「这个同名 csv 就是数据源本身」
            #   （source_is_csv）。兜底若把 .csv 当 Excel 返回，那道判断立刻失效 →
            #   csv 源会被当成 Excel 去读 → 抛异常被上层吞掉 → 掉进更差的老兜底。
            #   收入表就是 .csv 源，2026-09-23 实测正是栽在这（报出「本地数据文件/本地数据文件/…」双前缀）。
            _e = os.path.splitext(latest)[1].lower()
            if _e in _SOURCE_EXTS:
                return latest, _e.lstrip(".")
    except Exception:
        pass
    return None, None


# ══════════════════════════ 二、缓存读 ══════════════════════════
def _sniff_encoding(csv_path):
    """读文件头猜编码，猜不出返回 None。

    用增量解码器且不做收尾（final=False），这样文件头恰好切在多字节字符中间
    也不会误判成「编码不对」。
    """
    try:
        with open(csv_path, "rb") as fh:
            head = fh.read(_SNIFF_BYTES)
    except OSError:
        return None
    if not head:
        return None  # 空文件：交给下面的读取步骤报错，再由 read_or_convert 自愈
    for enc in _ENCODINGS:
        try:
            codecs.getincrementaldecoder(enc)().decode(head)
            return enc
        except (UnicodeDecodeError, LookupError):
            continue
    return None


def _read_csv_cached(csv_path, usecols=None, dtype=None, skiprows=None):
    """读取缓存 CSV：先探文件头判编码，再按该编码读一次盘。

    编码这条路上前后踩过两次：
    1. 最早是每种编码都重新打开一次文件——缓存被 Excel 另存成 GBK 时，
       大表要重复读盘 3~4 次才轮对编码。
    2. 之后改成把整个文件读进内存再试——只读一次盘了，但大表峰值内存翻倍。
    现在只读文件头 64KB 猜编码（也是只读一次盘，且不占额外内存）。
    万一猜错（文件头恰好都是合法 UTF-8、正文不是），仍退回逐编码尝试，不会读不到数据。
    skiprows：IT-227，第 1 行是合并标题时跳过（与 Excel 侧口径一致）。
    """
    enc = _sniff_encoding(csv_path)
    if enc:
        try:
            return pd.read_csv(csv_path, usecols=usecols, dtype=dtype, skiprows=skiprows,
                               encoding=enc, low_memory=False)
        except UnicodeDecodeError:
            pass
    last_err = None
    for encoding in _ENCODINGS:
        try:
            return pd.read_csv(csv_path, usecols=usecols, dtype=dtype, skiprows=skiprows,
                               encoding=encoding, low_memory=False)
        except UnicodeDecodeError as exc:
            last_err = exc
    raise ValueError(f"无法识别编码: {csv_path}") from last_err


def _read_pickle_cached(pkl_path):
    """读取 pickle 缓存，返回 DataFrame；任何不可用的情形都抛异常交给上层自愈。

    为什么要校验而不是直接 pickle.load：
    1. 文件里存的不是 DataFrame（用户手工放的文件、写了一半的残留）→ 直接用会读出
       一个莫名其妙的对象，然后在很远的地方报奇怪的错。这里当场拒绝。
    2. pickle 是"写的人怎么序列化、读的人就怎么反序列化"，跨 pandas 大版本
       （2.x ↔ 3.x）语义不保证。文件头自带写盘时的 pandas 版本，大版本不一致就判不可用，
       宁可退回读源文件（慢一次），也不冒读出错误数据的风险。
       只比大版本不比小版本：小版本之间（2.2 写的给 2.3 读）实测兼容，
       而缓存放在同步盘里两台机器共用（Mac 与统信），比小版本会让两边缓存互相作废、反复重读 Excel。
    3. gzip 压缩是流式的，不把整块字节读进内存；老版本写的**未压缩** pickle 仍读得通
       （压缩那段会抛 OSError，自动退回直接反序列化），所以升级不需要手工删缓存。
    """
    try:
        with gzip.open(pkl_path, "rb") as fh:
            obj = pickle.load(fh)
    except Exception:
        # 不是 gzip 流 → 老格式（未压缩）或文件损坏；前者能正常读出，后者交由外层自愈
        with open(pkl_path, "rb") as fh:
            obj = pickle.load(fh)
    if not isinstance(obj, dict) or obj.get(_PICKLE_TAG) is None:
        raise ValueError("文件不是本系统写的缓存")
    major = str(obj.get("pandas", "")).split(".")[0]
    if major != _PANDAS_MAJOR:
        raise ValueError(f"缓存由 pandas {obj.get('pandas')} 写入，当前是 {pd.__version__}")
    df = obj.get("df")
    if not isinstance(df, pd.DataFrame):
        raise ValueError("缓存内容不是 DataFrame")
    return df


def _take_cols(df, usecols):
    """按 usecols 从已读到的整表里取列；缺列直接抛错，让上层走「缓存不可用 → 重读源文件」。

    两条都要守：
    1. **列序必须是「表内顺序」，不能是 usecols 的书写顺序。**
       pandas 的 usecols 语义就是"只挑这些列、忽略书写顺序"（read_excel / read_csv 一致），
       所以 `usecols=["B","A"]` 得到的是 `[A, B]`。若这里写成 `df[["B","A"]]`，
       缓存命中与缓存未命中就会拿到**列序不同**的表——行列数都对、肉眼也看不出，
       但下游凡是用列位置取值（iloc / columns[0] / 导出排版）都会静默错位。
    2. 缺列必须报错。CSV 缓存缺列时 pandas 自己会抛；pickle 缓存拿到的是整张表，
       不校验就会**静默**返回旧列集合，比慢一点危险得多。
    """
    if usecols is None:
        return df
    if callable(usecols):
        return df[[c for c in df.columns if usecols(c)]]
    cols = [usecols] if isinstance(usecols, str) else list(usecols)
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise KeyError(f"缓存里没有这些列：{missing[:5]}{'...' if len(missing) > 5 else ''}")
    want = set(cols)
    return df[[c for c in df.columns if c in want]]


# ══════════════════════════ 三、缓存写 ══════════════════════════
def _write_csv_atomic(df, csv_path):
    """原子写 CSV 缓存：先写同目录临时文件，再整体替换目标文件。

    直接 to_csv 覆盖目标文件时，一旦进程中途被杀、或两个请求同时加载同一张表，
    会留下「只写了一半」的 CSV——下次读取直接报错，而且外表看不出问题。
    临时文件放在同一目录，保证 os.replace 是同文件系统内的原子改名，不会有中间态。
    返回 (是否成功, 异常对象)。
    """
    tmp_path = f"{csv_path}.tmp"
    try:
        df.to_csv(tmp_path, index=False, encoding="utf-8-sig")
        os.replace(tmp_path, csv_path)
        return True, None
    except Exception as exc:  # 磁盘满 / 只读 / 被占用，都不该连累本次已读到的数据
        _remove_quietly(tmp_path)
        return False, exc


def _write_pickle_atomic(df, pkl_path):
    """原子写 pickle 缓存（与 CSV 同款 .tmp + os.replace），写入版本自描述头并按 _GZIP_LEVEL 压缩。

    用 gzip.open + pickle.dump 的流式组合，不把整块序列化结果读进内存——
    30 万行的大表若先 dumps 再 compress，峰值会凭空多出几百 MB。
    """
    tmp_path = f"{pkl_path}.tmp"
    payload = {_PICKLE_TAG: _PICKLE_FMT, "pandas": pd.__version__,
               "rows": len(df), "cols": len(df.columns), "df": df}
    try:
        if _GZIP_LEVEL > 0:
            with gzip.open(tmp_path, "wb", compresslevel=_GZIP_LEVEL) as fh:
                pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        else:
            with open(tmp_path, "wb") as fh:
                pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_path, pkl_path)
        return True, None
    except Exception as exc:
        _remove_quietly(tmp_path)
        return False, exc


def _write_cache_atomic(df, path):
    """按扩展名分派原子写。返回 (是否成功, 异常对象)。"""
    if str(path).lower().endswith(".pkl"):
        return _write_pickle_atomic(df, path)
    return _write_csv_atomic(df, path)


def _write_preferred(df, cache_prefix, fmt, protect):
    """按当前格式写缓存，返回成功写入的路径列表。

    写缓存只是提速手段：数据目录只读 / 磁盘受限时不应连累本次已读到的数据，
    所以失败只打印、不抛出。protect 里的路径（数据源本身就是 csv 的表）永不写入。
    """
    # IT-313 修复：集中缓存模式把缓存写到 cache/readcache/ 并**镜像源文件的目录结构**，
    #   那些中间目录第一次并不存在。旧代码没建目录 → 每次都打
    #   「缓存写入失败，不影响本次读取结果」，读得对但缓存从来没落下来（等于集中缓存没生效）。
    #   放在这里而不是调用点，是因为所有缓存写入都汇总到这一个出口。
    try:
        _d = os.path.dirname(str(cache_prefix))
        if _d and not os.path.isdir(_d):
            os.makedirs(_d, exist_ok=True)
    except Exception:
        pass
    written = []
    for ext in _CACHE_WRITE[fmt]:
        target = cache_prefix + ext
        if target in protect:
            continue
        ok, err = _write_cache_atomic(df, target)
        if ok:
            written.append(target)
        else:
            print(f"⚠️ 缓存写入失败，不影响本次读取结果：{err}")
    return written


def _cache_is_fresh(cache_path, source_path, policy):
    """按需判断现有缓存是否能直接用。
    policy: 'auto'(默认,源文件比缓存新就作废重读) / 'always'(总是用缓存) / 'refresh'(每次作废) / 'never'(从不考虑缓存)
    """
    if policy == "refresh":
        return False
    if policy == "always":
        return True
    if policy == "never":
        return False
    # auto：若源文件比缓存新（本地原地编辑、文件名没变），缓存过期，需重读
    if source_path and source_path != cache_path and os.path.exists(source_path):
        try:
            if os.path.getmtime(source_path) > os.path.getmtime(cache_path):
                return False
        except OSError:
            pass
    return True


def _cleanup_stale_cache(cache_prefix, keep, protect, fmt):
    """清掉同一张表「当前格式之外」的旧缓存文件（默认关闭，见 config.CACHE_CLEAN_OLD）。

    换格式后老缓存会一直躺在同步盘里：几个大表的 csv 合计约 1GB，既占盘、又会被云盘反复上传。
    之所以默认不开：同步盘 sublime_py/ 下的老 Jupyter 脚本用的是同一套 .csv 缓存命名，
    程序无法区分某个 .csv 是自己写的还是那些脚本写的——不替别人删文件。
    开启后只在**首选格式的缓存已确认可用**（刚读到、或刚成功落盘）时才动手，
    此时另一个格式的文件必然是可再生的冗余件；只动 cache_prefix 同名的 .csv / .pkl；
    protect 里的路径（数据源本身就是 csv 的表）与 "both"（就是要留两份）绝不碰。
    """
    if fmt == "both":
        return
    for ext in (".pkl", ".csv"):
        p = cache_prefix + ext
        if p in keep or p in protect or not os.path.exists(p):
            continue
        try:
            mb = os.path.getsize(p) / 1048576
        except OSError:
            mb = 0
        if _remove_quietly(p):
            print(f"🧹 已清理同表旧格式缓存：{os.path.basename(p)}（释放 {mb:.0f} MB）")


# ══════════════════════════ 四、读写入口 ══════════════════════════
def read_excel_smart(path, **kwargs):
    """统一 Excel 读取入口：优先 calamine，缺包或读取失败自动回退 openpyxl。

    · 装了 python-calamine → 走 calamine（读大表快数倍，实测 3.6 倍）；
      万一遇上 calamine 读不了的畸形表，自动回退 openpyxl 重试，
      不让单表异常打断整条加载链（缓存写失败同理，见 read_or_convert）。
    · 没装 → 直接 openpyxl，首次打印一次提速提示（不重复刷屏）；
      老版 .xls 交回 pandas 默认引擎（openpyxl 不支持 .xls）。

    注：pandas 的 read_excel 没有暴露 calamine 的多线程参数（实测传 n_threads 会报
    unexpected keyword argument），所以这条路已经是当前能拿到的最快单表读法。
    """
    global _CALAMINE_HINTED
    if HAS_CALAMINE:
        try:
            return pd.read_excel(path, engine="calamine", **kwargs)
        except FileNotFoundError:
            raise
        except Exception as exc:
            print(f"⚠️ calamine 读取失败（{type(exc).__name__}: {exc}），"
                  f"改用 openpyxl 重试：{os.path.basename(str(path))}")
    elif not _CALAMINE_HINTED:
        print("⚠️ 未安装 python-calamine，已自动回退 openpyxl 引擎"
              "（读大表会慢一些，建议 pip install python-calamine 提速）")
        _CALAMINE_HINTED = True
    if str(path).lower().endswith(".xls"):
        return pd.read_excel(path, **kwargs)
    return pd.read_excel(path, engine="openpyxl", **kwargs)


def _cache_format(cfg):
    """取生效的缓存格式（配置中心可改，非法值回退默认）。"""
    fmt = str(getattr(cfg, "CACHE_FORMAT", CACHE_FORMAT_DEFAULT) or "").strip().lower()
    return fmt if fmt in _CACHE_READ_ORDER else CACHE_FORMAT_DEFAULT


def sort_by_dept(df, dept_list, label="总计"):
    """按给定顺序列表排序某列（总计行放最后）。"""
    idx = [i for i in df.index if i != label]
    ordered = sorted(idx, key=lambda x: dept_list.index(x) if x in dept_list else 9999)
    return df.reindex(ordered + [label])


def select_columns(df, wanted, aliases=None):
    """按 wanted 取列（保持表内列序），并把「别名列」归一化成标准列名。

    解决的是「数据方改列名」这件事：源表把「139工程四级类型」改叫「139工程类型」时，
    只要在 aliases 里登记一条，下游拿到的仍是标准列名 —— 下游的业务口径一行都不用改。
    取列顺序与 pandas read_excel(usecols=...) 保持一致（按表内列序、不是书写顺序），
    保证「命中缓存」与「未命中缓存」两条路径拿到的列序相同，不会静默错位。

    :param wanted:  期望的标准列名列表
    :param aliases: {标准列名: [该列在源表里出现过的其它叫法, ...]}
    :return: 只含 wanted 那一组列的 DataFrame，别名列已改回标准名
    :raises KeyError: 有列既不在表里、也没命中任何别名（报错会列出实际表头，便于当场改名）
    """
    aliases = aliases or {}
    have = list(df.columns)
    have_set = set(have)
    take, rename, missing = [], {}, []
    for std in wanted:
        if std in have_set:
            take.append(std)
            continue
        alt = next((a for a in aliases.get(std, []) if a in have_set), None)
        if alt is None:
            missing.append(std)
        else:
            take.append(alt)
            rename[alt] = std
    if missing:
        raise KeyError(f"表里找不到这些列：{missing}；实际表头（{len(have)} 列）：{have}")
    out = df[[c for c in have if c in set(take)]]
    return out.rename(columns=rename) if rename else out


def _central_cache_prefix(stem: str) -> str:
    """把「源文件前缀」映射到集中缓存目录下的路径（IT-310）。

    集中模式（config.CACHE_DIR_MODE == "central"）下，缓存不再写在源文件旁边，
    而是统一落到 <项目>/cache/readcache/ 下，并**镜像源文件的相对目录结构**：

        同步盘_2/本地数据文件/客户表/8月客户表.xlsx
        → cache/readcache/本地数据文件/客户表/8月客户表.pkl

    镜像结构而不是拍平成 hash，是为了排查时能一眼看出「这个缓存对应哪张表」。
    不在 BASE_PATH 下的绝对路径（别的盘、临时目录、用户自定义源）用
    「文件名 + 路径 sha1 前 12 位」兜底，避免不同目录的同名文件互相覆盖。
    """
    import hashlib
    try:
        import config as _cfg
        base = str(getattr(_cfg, "BASE_PATH", "") or "").rstrip("/")
        rel_root = str(getattr(_cfg, "CACHE_CENTRAL_DIR", "cache/readcache") or "cache/readcache")
        proj = str(getattr(_cfg, "PROJECT_DIR", "") or "")
    except Exception:
        base, rel_root, proj = "", "cache/readcache", ""
    root = rel_root if os.path.isabs(rel_root) else os.path.join(proj or os.getcwd(), rel_root)

    s = str(stem or "").replace("\\", "/")
    rel = None
    if base and s.startswith(base + "/"):
        rel = s[len(base) + 1:]
    elif not os.path.isabs(s):
        rel = s
    if rel:
        parts = [x for x in rel.strip("/").split("/") if x not in ("", ".", "..")]
        return os.path.join(root, *parts) if parts else os.path.join(root, "_root")
    h = hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]
    return os.path.join(root, "_abs", f"{os.path.basename(s)}_{h}")


def _strip_source_ext(p):
    """去掉源文件后缀，得到「路径前缀」。"""
    for _ext in (".xlsx", ".xlsm", ".xls", ".csv", ".pkl"):
        if p.lower().endswith(_ext):
            return p[: -len(_ext)]
    return p


def _cache_key_of(stem, sheet_name, add_sheet_suffix):
    """缓存的逻辑键（还没映射到磁盘目录的那个名字）。

    与 _cache_prefix_of 一起抽出来，是为了让「读缓存」(read_or_convert) 和
    「算缓存位置」(source_cache_path) 永远用**同一条公式** —— IT-418 数据源工作台要跟
    管线链共用同一份缓存，两边公式一旦漂了，就会各写一份、白合并。
    """
    if add_sheet_suffix and isinstance(sheet_name, str):
        return f"{stem}_{sheet_name}"
    return stem


def _cache_prefix_of(cache_key):
    """逻辑键 → 磁盘上的缓存前缀（central 时改写进集中目录，alongside 时挨着源文件）。"""
    import config as _cfg
    _mode = str(getattr(_cfg, "CACHE_DIR_MODE", "central") or "central").lower()
    return _central_cache_prefix(cache_key) if _mode == "central" else cache_key


def source_cache_path(source, sheet_name=None, add_sheet_suffix=False, fmt=None):
    """源文件 → 它在集中缓存里的路径（**只算路径**，不读不写、不判断存在）。

    IT-418：给「数据源工作台」用。工作台要知道某张表的源文件「是否已经有缓存」，
    就得按读缓存时同一条公式把位置算出来。参数必须与 read_or_convert 的调用方
    （loader / datasrc）保持一致，否则算出来的位置对不上、判断就会失真。
    """
    import config as _cfg
    stem = _strip_source_ext(_resolve_prefix("", str(source or "")))
    prefix = _cache_prefix_of(_cache_key_of(stem, sheet_name, add_sheet_suffix))
    return prefix + _CACHE_WRITE[fmt or _cache_format(_cfg)][0]


def read_or_convert(base_path, file_prefix, sheet_name=0, usecols=None, dtype=None,
                    add_sheet_suffix=False, _hint=True, force=False, policy=None, skiprows=None):
    """
    读取表格：源文件 → 统一读 → 落缓存；下次直接读缓存，不再碰源文件。

    源文件支持 .xlsx / .xlsm / .xls，也允许直接传带后缀的路径；
    少数表本身就是一个 .csv（如「26年7月网格集团客户」只有 csv、没有 Excel），
    此时 csv 是数据源而不是缓存，程序会自动识别并保护它。

    缓存默认是 pickle（回读比 CSV 快 5~9 倍，且 dtype 与值逐格保真），
    由 config.CACHE_FORMAT 切换 pickle / csv / both；老 .csv 缓存仍能被读到，无需手工清理。

    路径：file_prefix 既可以是相对 BASE_PATH 的写法，也可以是完整绝对路径
    （配置中心「数据源路径」里直接粘贴完整路径同样可用）。

    缓存新鲜度：默认 auto——若源文件在本地被原地编辑（文件名没变但内容更新），
    其修改时间比缓存新时自动作废缓存、重新读源文件，避免用了旧数据。
    缓存本身只是提速手段：缓存坏了（空文件/写了一半/列对不上/pandas 大版本不同）
    会自动丢弃重读源文件，绝不因为一个坏缓存让整条加载链失败。
    :param add_sheet_suffix: True 时缓存文件名追加 sheet 名，多 sheet 防串数据
    :param force: True = 无视缓存新鲜度，强制重读源文件并刷新缓存
    :param policy: 'auto'/'always'/'refresh'/'never'，force=True 等价于 'refresh'
    :param _hint: 是否打印「命中缓存」提示（默认开启）
    :param skiprows: 跳过前 N 行（IT-227，合并标题行的表用；IT-270 修复：v610 只给底层
        _read_csv_cached 加了该参数，本入口签名漏加 → CSV 源裸引用 NameError、
        loader 传参 TypeError，两处都只在「真实读源」时触发，平时被缓存掩盖）
    """
    import config as cfg

    # 归一成完整前缀（相对 → 拼 BASE_PATH；绝对 → 原样），并容忍用户带上文件后缀
    stem = _strip_source_ext(_resolve_prefix(base_path, file_prefix))
    cache_key = _cache_key_of(stem, sheet_name, add_sheet_suffix)
    # IT-310：缓存落地位置由 config.CACHE_DIR_MODE 决定 —— central 时改写到集中目录，
    #   alongside 时维持老行为（缓存挨着源文件）。**只换路径，其余读取/新鲜度/清理逻辑不变**，
    #   所以 loader 里 18 个 _load_xxx 一行都不用改。顺带一个好处：集中模式下
    #   _cleanup_stale_cache 的作用域也只在集中目录里，绝不会误删同步盘里别人（Jupyter）的缓存。
    # ⚠ IT-418：这一段（_strip_source_ext / _cache_key_of / _cache_prefix_of）已抽成函数，
    #   因为数据源工作台要靠 source_cache_path() 把同一条公式再算一遍以共用同一份缓存。
    cache_prefix = _cache_prefix_of(cache_key)

    # 缓存文件名用于打印，只显示文件名（stem 现在是完整路径，打全太长）
    cache_label = os.path.basename(cache_key)

    # 定位源文件（供新鲜度判定；不存在时也给出清晰报错）
    excel_path, _ext = _locate_source(stem)
    source_csv = stem + ".csv"
    # 无 Excel 但同名前缀的 csv 存在 → 这个 csv 就是数据源本身，不是缓存。
    # 绝不能覆盖它（等于把源数据重写一遍）、也绝不能当旧缓存清掉。
    source_is_csv = excel_path is None and os.path.exists(source_csv)

    fmt = _cache_format(cfg)
    if force:
        policy = policy or "refresh"
    elif policy is None:
        # AUTO_REFRESH_CACHE=True → auto（源文件改动即重读、命中缓存秒开）
        #                    False→ always（存在缓存就永远用，无视你做不做修改）
        policy = "auto" if getattr(cfg, "AUTO_REFRESH_CACHE", True) else "always"
    protect = {source_csv} if source_is_csv else set()
    clean_old = getattr(cfg, "CACHE_CLEAN_OLD", True)
    preferred_ext = _CACHE_WRITE[fmt][0]

    # 1. 命中且新鲜的缓存，直接读
    hit_path = None
    for ext in _CACHE_READ_ORDER[fmt]:
        cand = cache_prefix + ext
        if source_is_csv and cand == source_csv:
            continue                      # 数据源本身不算缓存，走下面的读源分支
        if os.path.exists(cand) and _cache_is_fresh(cand, excel_path, policy):
            hit_path = cand
            break
    if hit_path:
        try:
            if hit_path.lower().endswith(".pkl"):
                df_hit = _take_cols(_read_pickle_cached(hit_path), usecols)
                if dtype is not None:
                    df_hit = df_hit.astype(dtype)
                kind = "pickle 秒读"
            else:
                df_hit = _read_csv_cached(hit_path, usecols=usecols, dtype=dtype)
                kind = "CSV"
            if _hint:
                print(f"💾 命中缓存：{os.path.basename(hit_path)}"
                      f"（共 {len(df_hit)} 行 · {kind}）→ 未重新读源文件")
            # 命中的是「非首选格式」的老缓存（升级到 pickle 后头一次撞上老 .csv）：
            # 顺手按新格式再存一份，并把老的那份清掉。否则每次读都要付 CSV 的慢速代价，
            # 那约 1GB 的旧 csv 也会一直躺在同步盘里被云盘反复上传。只做这一次。
            if os.path.splitext(hit_path)[1] != preferred_ext:
                written = _write_preferred(df_hit, cache_prefix, fmt, protect)
                if written:
                    print(f"🔄 缓存格式升级：{os.path.basename(hit_path)} → "
                          f"{os.path.basename(written[0])}（下次起按 {fmt} 秒读）")
                    if clean_old:
                        _cleanup_stale_cache(cache_prefix, keep=set(written),
                                             protect=protect, fmt=fmt)
            elif clean_old:
                # 命中的就是首选格式 → 同表的另一种格式纯属冗余件，顺手清掉
                _cleanup_stale_cache(cache_prefix, keep={hit_path}, protect=protect, fmt=fmt)
            return df_hit
        except Exception as exc:
            # 缓存不可用 → 丢掉它、继续往下读源文件（自愈）。常见触发：
            # ① 上次中断留下半截文件；② 改了 usecols 而旧缓存里没有新要的列；
            # ③ 缓存是别的 pandas 大版本写的。
            print(f"⚠️ 缓存不可用（{type(exc).__name__}: {exc}），"
                  f"已丢弃并重新读源文件：{os.path.basename(hit_path)}")
            _remove_quietly(hit_path)

    # 2. 无缓存 / 缓存过期 / 缓存已损坏 → 读数据源
    #    IT-270：读源失败（文件损坏/被占用）时回退旧缓存，而不是让整条加载链失败——
    #    与「绝不因坏缓存失败」对称：有旧数据兜底时，坏源文件也不该把系统打挂。
    _src_err = None
    df = None
    try:
        if source_is_csv:
            print(f"⏳ 正在读取 CSV 数据源: {os.path.basename(source_csv)} ...")
            df = _read_csv_cached(source_csv, usecols=usecols, dtype=dtype, skiprows=skiprows or None)
        elif excel_path is None:
            exts = " / ".join(_SOURCE_EXTS)
            raise FileNotFoundError(
                f"找不到数据文件：{stem}{exts}（同名前缀的缓存也不可用）"
            )
        else:
            print(f"{'🔄' if hit_path else '⏳'} 正在读取 Excel: "
                  f"{os.path.basename(excel_path)} 工作表:{sheet_name} ...")
            df = read_excel_smart(excel_path, sheet_name=sheet_name, usecols=usecols, dtype=dtype,
                                  skiprows=(skiprows or None))
    except Exception as _e:
        _src_err = _e
        df = None
    if df is None:
        fallback = None
        for ext in _CACHE_READ_ORDER[fmt]:
            cand = cache_prefix + ext
            if source_is_csv and cand == source_csv:
                continue
            if not os.path.exists(cand):
                continue
            try:
                fallback = _read_pickle_cached(cand) if ext == ".pkl" else _read_csv_cached(cand)
                fb_name = os.path.basename(cand)
                break
            except Exception:
                continue
        if fallback is None:
            raise _src_err
        print(f"⚠️ 源文件读取失败（{type(_src_err).__name__}: {str(_src_err)[:60]}），"
              f"已回退旧缓存 {fb_name}——数据可能不是最新，建议修复/重新同步源文件后 force 重读")
        df = fallback

    # 3. 写缓存，下次直接秒读（原子写，不留半截文件）
    written = _write_preferred(df, cache_prefix, fmt, protect)
    if written:
        print(f"💾 已更新缓存：{os.path.basename(written[0])}"
              f"（共 {len(df)} 行 · {fmt}）")
        if clean_old:
            _cleanup_stale_cache(cache_prefix, keep=set(written), protect=protect, fmt=fmt)
    return df


def get_type_fast(code, manager_dict):
    """客户经理人员转换：从 C全工号 中提取 4A 账号。"""
    if not code or code == "nan":
        return None
    code = str(code).strip().upper()
    for long_code, p_type in manager_dict.items():
        clean_key = str(long_code).replace("【", "").replace("】", "")
        parts = clean_key.split("-")
        if len(parts) >= 2:
            key_code = parts[-1].strip().upper()
            if code == key_code:
                return p_type
    return None
