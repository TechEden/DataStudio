# -*- coding: utf-8 -*-
import os, warnings
import pandas as pd
warnings.filterwarnings("ignore", category=pd.errors.DtypeWarning)
from config import *
from config import resolved_path, get_user_sources
from utils import (sort_by_dept, read_or_convert, get_type_fast, read_excel_smart, select_columns)


# ── 要客清单（2026 版）读取的列 ──────────────────────────────────────────────
# 数据方 2026-09-09 起把「139工程四级类型」改名为「139工程类型」（20260813 版还是旧名）。
# 这里登记一条别名：两个版本的文件都能读，且下游拿到的始终是标准列名「139工程四级类型」，
# 下游的业务口径一行都不用改。
# ⚠ 以后再遇到改列名，只需要往 _MAJOR_CUSTOMER_ALIASES 里加一条，不用动任何业务代码。
_MAJOR_CUSTOMER_COLS = [
    "P码", "企业名称", "统一社会信用代码", "政企客户类型", "一级标签", "二级标签",
    "集团客户直属类别", "139工程四级类型", "立户CO", "责任部门",
]
_MAJOR_CUSTOMER_ALIASES = {
    "139工程四级类型": ["139工程类型", "139五级分类"],
}

# ── 要客层级「取值」的写法兼容 ───────────────────────────────────────────────
# 同一个数据方 2026-09-09 起把取值写法也调了个顺序：
#   1390总部直管 → 总部直管1390 ；1390总部协同 → 总部协同1390 ；139集团级 → 集团级139
# 两版都归一到 DEPT_ORDER 认的标准值（1390级 / 139集团级），否则「要客层级」排序与分层报表会错位。
# ⚠ 以后再遇到取值改名，只往这张表加一条即可。
_LEVEL_VALUE_ALIASES = {
    "1390总部直管": "1390级",
    "1390总部协同": "1390级",
    "总部直管1390": "1390级",
    "总部协同1390": "1390级",
    "集团级139": "139集团级",
}


def _tr(key):
    """读某表的「Sheet / 跳行 / 列」配置（配置中心「数据从哪来 → 列/Sheet」可改，IT-224）。
    TABLE_READ 本身已含默认值（config.TABLE_READ_DEFAULT），未配置的表返回 {} 走原默认。"""
    return (globals().get("TABLE_READ") or {}).get(key) or {}


def _apply_rename_cfg(key, df):
    """IT-329：按「数据源工作台 → 列改名」把列名换掉（**只改名、不筛列**）。

    用户 2026-09-20：「加一个修改列名的功能，这样读进来的时候就顺便把列名改了」。
    口径在 `TABLE_READ[key]["rename"]` = {源列名: 新列名}；**没配的表原样返回**，
    所以对既有流程零影响（这也是它敢放在统一出口上的原因）。
    与 `columns`（列映射）的区别：columns 一填就"只保留列出的列"，rename 不动列集。
    """
    if not isinstance(df, pd.DataFrame):
        return df
    try:
        m = _tr(key).get("rename") or {}
    except Exception:
        return df
    if not m:
        return df
    hit = {k: v for k, v in m.items() if k in df.columns}
    return df.rename(columns=hit) if hit else df


# %% ==========================================================================
# 单元格 4：数据读取类（一次性加载所有数据）
# ==========================================================================
class DataLoader:
    """
    统一数据读取类
    用法：
        loader = DataLoader(BASE_PATH)
        data = loader.load_all()        # 只读原始数据
        pipeline.derive_all(data)       # 生成派生数据（收入聚合/拜访清洗/人员字典）
        # data['customer_table']  # 访问客户表
        # 增量刷新：改完配置后 refresh('income_table_26')
    """

    def __init__(self, base_path, force=False):
        self.base = base_path
        self.force = force
        self.data = {}
        self.failed = {}      # {data_key: 失败原因}，load_all 里读不到的表记在这里，不中断整条链


    # --- 具体加载方法 ---
    # --- 加载核心产品分类表（包含产品名称和三大主业大类的对应关系） ---
    def _load_core_business_info(self):
        return read_excel_smart(
            resolved_path(FILE_CONFIG["core_business_info"]),
            sheet_name=_tr("core_business_info").get("sheet", 0),
        )

    # --- 加载收入表（根据月份动态加载） ---
    def _load_income_table(self, year):
        """读收入明细（IT-340）。

        year：`"26"` / `"25"` / `"2026"` 都收。

        优先走「数据源工作台登记的那张表」`income_table_{yy}_path`（可以写通配，自动取最新月份）；
        表没登记、或登记的通配解析不到文件 → **退回老逻辑**：用「收入月份」拼出文件名。
        也就是说这一改对「收入表还没登记」的机器**行为完全不变**。
        """
        yy = str(year).strip()[-2:]
        try:
            # ⚠ 用 config.income_file()，它和 config.income_month() 是**同一套挑选规则**
            #   （当期年取最新月、对比年取与当期同期同月）；若这里图省事自己 resolve_files，
            #   就会出现「读的是 12 月、列名写 08 月」的口径错位。
            f = income_file(yy)
            if f is not None:
                return read_or_convert(
                    base_path=self.base, file_prefix=str(f),
                    sheet_name=_tr("income_table_{}".format(yy)).get("sheet", 0),
                    force=self.force,
                )
        except Exception:
            pass                                  # 解析失败不能挡住老路径
        month = (DATE_CONFIG or {}).get("income_table_{}".format(yy)) \
            or ("2608" if yy == "26" else "2508")
        return read_or_convert(
            base_path=self.base,
            file_prefix=f"本地数据文件/收入表/20{month[:2]}年{int(month[-2:])}月信收终表(BI口径)",
            sheet_name=_tr(f"income_table_{yy}").get("sheet", 0), force=self.force,
        )

    # --- 加载拜访日志（2025年） ---
    def _load_visit_log_2025(self):
        return read_or_convert(
            self.base, FILE_CONFIG["visit_log_2025"],
            sheet_name=_tr("visit_log_2025").get("sheet", "25全年清单"), force=self.force
        )

    # -- 加载拜访日志（2026年） ---
    def _load_visit_log_2026(self):
        return read_or_convert(
            self.base, FILE_CONFIG["visit_log_2026"],
            sheet_name=_tr("visit_log_2026").get("sheet", "客户日志明细导出"), force=self.force
        )

    # --- 根据拜访对象看拜访层级的字典表
    def _load_classify_title(self):
        return read_or_convert(
            self.base, FILE_CONFIG["classify_title"],
            sheet_name=_tr("classify_title_dict").get("sheet", 0), force=self.force
        )

    # --- 加载高质量拜访计划表（包含领导参与的拜访信息） ---
    def _load_high_level_visit(self):
        high_level_visit = read_or_convert(
            self.base, FILE_CONFIG["high_level_visit"],
            sheet_name=_tr("high_level_visit_2026").get("sheet", 0), force=self.force,
            skiprows=_tr("high_level_visit_2026").get("skiprows", 0),
        )
        # high_level_visit = (
        #     high_level_visit
        #     .query('(异常标记 == "正常数据") & (状态 == "已完成") & (接触方式.isin(["出访","来访"]))')
        #     .drop_duplicates(subset=["拜访计划ID","客户CO编码"], keep="last", ignore_index=True)
        # )
        return high_level_visit

    # --- 加载客户经理信息表构造C全工号然后进行匹配（包含员工工号、4A账号、姓名、部门等信息） ---
    def _load_account_manager(self):
        df = read_excel_smart(
            resolved_path(FILE_CONFIG["account_manager"]),
            sheet_name=_tr("account_manager").get("sheet", 0),
        )
        print(f"原客户经理信息表行数: {len(df)}")
        return df.assign(
            **{"4A": lambda x: x["4A"].fillna(x["员工工号"])},
            C工号=lambda x: (
                x["2月及以后报表信收报表名称"].str.extract(r"\(([^)]+)\)").fillna("")
            ),
            C全工号=lambda x: (
                x["员工工号"].fillna("").astype(str)
                + "-"
                + x["4A"].fillna("").astype(str)
                + "-"
                + x["C工号"].fillna("").astype(str)
            ),
        )

    # --- 加载楼宇经理信息表构造C全工号然后进行匹配（包含员工MIS编码、4A账号、姓名、手机号、部门等信息） ---
    def _load_business_manager(self):
        cols = _tr("business_manager").get("usecols") or [
            "员工MIS编码（11位）","员工MIS编码（8位）","4A","姓名","手机号","二级部门",
            "三级部门","经营网格","经分网格","人员类型","人员岗位","C工号",
        ]
        df = read_excel_smart(
            resolved_path(FILE_CONFIG["business_manager"]),
            sheet_name=_tr("business_manager").get("sheet", "商客经理清单"),
            skiprows=_tr("business_manager").get("skiprows", 0),
        )[cols]
        print(f"原楼宇经理信息表行数: {len(df)}")
        return (
            df.loc[lambda x: ~x["员工MIS编码（11位）"].isin(self.data["account_manager"]["员工工号"])]
            .loc[lambda x: ~x["C工号"].isin(self.data["account_manager"]["C工号"])]
            .assign(
                C全工号=lambda x: (
                    x["员工MIS编码（11位）"].fillna("").astype(str)
                    + "-"
                    + x["员工MIS编码（8位）"].fillna("").astype(str)
                    + "-"
                    + x["4A"].fillna("").astype(str)
                    + "-"
                    + x["C工号"].fillna("").astype(str)
                )
            )
        )

    # --- 加载客户表（包含客户编号、客户服务编号、重要程度、客户经理等信息） ---
    def _load_customer_table(self):
        df = read_or_convert(
            self.base, FILE_CONFIG["customer_table"],
            sheet_name=_tr("customer_table").get("sheet", 0), force=self.force
        )
        df = df.assign(
            立户CO = lambda x: x["客户服务编号"],
            # 企业名称 = lambda x: x["集团名称"],
            # 责任部门 = lambda x: x["二级单位"],
        )
        sel = list(_tr("customer_table").get("usecols") or [
            "二级单位","集团名称","客户编号","客户服务编号","重要程度","客户经理名称","P_CODE"])
        if "立户CO" not in sel:
            sel.append("立户CO")   # 派生列，下游口径依赖，始终保留
        return df[sel]

    # --- 加载2025年战客清单（备用，包含P码等信息，但格式较乱） ---
    def _load_major_customer_2025(self):
        return read_excel_smart(
            resolved_path(FILE_CONFIG["major_customer_2025"]),
            sheet_name=_tr("major_customer_2025").get("sheet", "战客清单-更新"),
            skiprows=_tr("major_customer_2025").get("skiprows", 0),
        )

    # --- 加载2026年要客全量清单（包含P码、139工程四级类型、责任部门等信息） ---
    def _load_major_customer(self):
        # 表窄（21~22 列），改为「全读 → 按列名取」：数据方再改列名也不会让 usecols 直接 KeyError，
        # 只要往 _MAJOR_CUSTOMER_ALIASES 登记一条别名即可（见文件头注释）。
        # IT-226：读取列可配（配置中心勾选），但「139工程四级类型/集团客户直属类别」是要客层级
        # 派生的口径依赖（要客层级 = 前者 fillna 后者），用户勾掉也会自动追加，保证下游口径不炸。
        df = read_or_convert(
            base_path=self.base,
            file_prefix=FILE_CONFIG["major_customer_2026"],
            sheet_name=_tr("major_customer_all").get("sheet", 0),
            force=self.force,
        )
        mc_cols = list(_tr("major_customer_all").get("usecols") or _MAJOR_CUSTOMER_COLS)
        for _dep in ("139工程四级类型", "集团客户直属类别"):
            if _dep not in mc_cols:
                mc_cols.append(_dep)
        df = select_columns(df, mc_cols, _MAJOR_CUSTOMER_ALIASES)
        df['要客层级'] = df['139工程四级类型'].fillna(df['集团客户直属类别'])
        df = df.assign(
            要客层级 = lambda x: x["要客层级"].str.strip().replace(_LEVEL_VALUE_ALIASES)
            )
        return df

    # --- 加载139四类清单（自己整理的台账，包含客户编码等信息） ---
    def _load_major_customer_139(self):
        _t = _tr("major_customer_139")
        return (
            read_excel_smart(
                resolved_path(FILE_CONFIG["major_customer_139"]),
                sheet_name=_t.get("sheet", "台账完整度"),
                skiprows=_t.get("skiprows", 1),
                usecols=_t.get("usecols") or ["CUST_ID","P码","企业名称","集团客户直属类别","责任部门","客户编码","信息化预算金额（万元）","缺少六口中的具体明细"],
            )
            .rename(columns={"客户编码": "立户CO"})
            .assign(
                CUST_ID=lambda df: (
                    df["CUST_ID"].astype("str").apply(lambda x: x.split(".")[0])
                ),

            )
        )

    # --- 加载网格客户表（包含客户编号、客户服务编号、重要程度、客户经理等信息） ---
    def _load_customer_grid(self):
        df = read_or_convert(
            self.base, FILE_CONFIG["customer_grid"],
            sheet_name=_tr("customer_grid").get("sheet", "Sheet1"), force=self.force
        )
        return df[_tr("customer_grid").get("usecols") or [
            "CO编码","分公司名称","经营网格id","经营网格名称","经分网格id","经分网格名称","客户经理id",
            "客户经理名称","4a账号","11位工号","姓名","职位","立户时间","角色名称","三级部门",
        ]]

    # --- 加载街乡工作表（包含街乡名称、看管人员等信息） ---
    def _load_street_town(self):
        return read_excel_smart(
            resolved_path(FILE_CONFIG["street_town"]),
            sheet_name=_tr("street_town").get("sheet", "街乡新"),
            skiprows=_tr("street_town").get("skiprows", 0),
        )[_tr("street_town").get("usecols") or [
            "所属部门","CO编号","客户名称","139工程四级清单客户直属类别","看管人员姓名","是否客户经理看管",
        ]]

    # --- 加载五小客户表（包含是否立户、五小备注等信息） ---
    def _load_five_small(self):
        return read_excel_smart(
            resolved_path(FILE_CONFIG["five_small"]),
            sheet_name=_tr("five_small").get("sheet", "各分公司上报-五小"),
        )[_tr("five_small").get("usecols") or [
            "是否立户","所属部门","所属网格-上报","网格经理","客户名称","立户CO","五小备注",
        ]]

    # --- 加载网格TOP20客户表（包含网格经理自己筛选的重点客户信息） ---
    def _load_grid_top20(self):
        return read_excel_smart(
            resolved_path(FILE_CONFIG["grid_top20"]),
            sheet_name=_tr("grid_top20").get("sheet", "各分公司上报-TOP20"),
        )[_tr("grid_top20").get("usecols") or [
            "所属部门","客户名称","立户CO","所属街乡","网格经理","所属网格",
        ]]

    # --- 加载商机清单（分储备和交付2个sheet） ---
    def _load_opportunity(self, sheet_name):
        tk = "opportunity_cb" if sheet_name == "储备" else "opportunity_jf"
        _t = _tr(tk)
        sheet = _t.get("sheet", sheet_name)
        if sheet == "储备":
            usecols = _t.get("usecols") or ["所属单位","客户名称", "CO编号", "所属行业", "预估计合同年收入(万元)", "创建时间"]
        elif sheet == "交付":
            usecols = _t.get("usecols") or ["所属单位","客户名称", "CO编号", "所属行业", "预估计合同年收入(万元)", "交付完成时间"]
        else:
            raise ValueError("sheet_name仅支持 储备 / 交付")

        # IT-346：两个 sheet 现在是**两条独立配置**（各自有自己的文件 / 列 / Sheet），
        #   不再是一条配置里叠 outputs —— 用户 2026-09-22：「每个 shet 单独做一次配置呗…
        #   相当于是一张表一个配置，就不要写这种叠加的内容了」。
        fkey = "opportunity_cb" if sheet == "储备" else "opportunity_jf"
        return read_or_convert(
            base_path=self.base,
            file_prefix=FILE_CONFIG.get(fkey) or FILE_CONFIG.get("opportunity"),
            sheet_name=sheet,
            usecols=usecols,
            add_sheet_suffix=True,  # 仅此处打开后缀区分，隔离两张sheet缓存
            force=self.force,
        )

    # --- 加载公开市场中标数据（25年） ---
    def _load_public_tender_25(self):
        _t = _tr("public_tender_25")
        return read_or_convert(
            base_path=self.base,
            file_prefix=FILE_CONFIG["public_tender_25"],
            sheet_name=_t.get("sheet", 0),
            usecols=_t.get("usecols") or [
                "CO编号","负责部门","发布时间","招标商","中标商",
                "中标金额（万元）","中国电信（万元）","中国移动（万元）","中国联通（万元）","中国广电（万元）","非运营商（万元）",
            ],
            force=self.force,
        )

    # --- 加载公开市场中标数据（26年）---
    def _load_public_tender_26(self):
        _t = _tr("public_tender_26")
        return read_or_convert(
            base_path=self.base,
            file_prefix=FILE_CONFIG["public_tender_26"],
            sheet_name=_t.get("sheet", 0),
            usecols=_t.get("usecols") or [
                "CO编号","负责部门","发布时间","招标商","中标商",
                "中标金额（万元）","中国电信（万元）","中国移动（万元）","中国联通（万元）","中国广电（万元）","非运营商（万元）",
            ],
            force=self.force,
            skiprows=_t.get("skiprows", 0),
        )

    # --- data_key -> 无参 loader（闭包已绑定当前配置） ---
    def _loader_map(self):
        """所有要加载的表 + 对应的加载方法。
        新增表只需在这里加一行，load_all 和 reload 都会自动支持。
        """
        m = {
            # ── 1. 收入相关 ──
            "core_business_info":   self._load_core_business_info,     # 产品分类映射表（产品名→三大主业大类）
            # IT-340：收入表按「年份」取，路径由数据源工作台的 income_table_{yy}_path 决定
            #   （写通配则自动取最新月份）；没登记时 _load_income_table 内部退回老的「按月份拼文件名」。
            "income_table_26":      lambda: self._load_income_table("26"),  # 当年最新一期收入明细
            "income_table_25":      lambda: self._load_income_table("25"),  # 去年最新一期收入明细

            # ── 2. 拜访日志 ──
            "visit_log_2025":       self._load_visit_log_2025,         # 2025年拜访日志（原始）
            "visit_log_2026":       self._load_visit_log_2026,         # 2026年拜访日志（原始）
            "high_level_visit_2026":self._load_high_level_visit,       # 高质量拜访计划表（领导参与）
            "classify_title_dict":  self._load_classify_title,         # 拜访对象→拜访层级 字典表

            # ── 3. 人员信息 ──
            "account_manager":      self._load_account_manager,        # 客户经理信息表（政企条线）
            "business_manager":     self._load_business_manager,       # 楼宇经理信息表（网格条线）

            # ── 4. 客户表 ──
            "customer_table":       self._load_customer_table,         # 客户基本信息表
            "major_customer_all":   self._load_major_customer,         # 2026年要客全量清单
            "major_customer_139":   self._load_major_customer_139,     # 139四类台账清单
            "customer_grid":        self._load_customer_grid,          # 网格客户表（商客同步）

            # ── 5. 街乡/五小/TOP20 ──
            "street_town":          self._load_street_town,            # 街乡工作表
            "five_small":           self._load_five_small,             # 五小客户表
            "grid_top20":           self._load_grid_top20,             # 网格TOP20客户表

            # ── 6. 商机/公开市场 ──
            "public_tender_25":     self._load_public_tender_25,       # 2025年公开市场中标数据
            "public_tender_26":     self._load_public_tender_26,       # 2026年公开市场中标数据
            "opportunity_cb":       lambda: self._load_opportunity("储备"),  # 商机清单-储备sheet
            "opportunity_jf":       lambda: self._load_opportunity("交付"),  # 商机清单-交付sheet
        }
        # ── 7. 自定义原始表：配置中心「数据源路径 → 新增表」动态注册，原样读取 ──
        for src in get_user_sources():
            if src["data_key"] and src["data_key"] not in m:
                _p = src["path"]
                _sh = (src.get("sheet") or "").strip() or 0
                m[src["data_key"]] = lambda p=_p, sh=_sh: self._load_user_source(p, sh)
        return m

    def _load_user_source(self, path, sheet=0):
        """配置中心新增的自定义原始表：read_or_convert 按配置的 Sheet 读取（留空=第一个 sheet）。
        IT-229：同一文件可加多条、各选不同 Sheet、各起变量名（data_key），互不干扰。"""
        return read_or_convert(self.base, path, sheet_name=(sheet or 0), force=self.force)

    def reload(self, *data_keys, progress=None):
        """按需增量重读：只重新加载指定的 data_key，不再全量 load_all。
        用法：改了 income_table_26 的日期后
            loader.reload("income_table_26")
        依赖：business_manager 依赖 account_manager（过滤），已自动处理顺序。
        """
        m = self._loader_map()
        for i, k in enumerate(data_keys, 1):
            if progress:
                progress.update(phase="reload", current=k, index=i, total=len(data_keys))
            if k not in m:
                raise KeyError(f"未知的 data_key: {k}，可选: {list(m)}")
            # business_manager 依赖 account_manager：确保 account_manager 已存在
            if k == "business_manager" and (
                "account_manager" not in self.data or self.data["account_manager"] is None
            ):
                print("🔗 business_manager 依赖 account_manager，先加载 account_manager")
                self.data["account_manager"] = _apply_rename_cfg("account_manager", self._load_account_manager())
            # 重新加载这一个表，覆盖原数据（IT-329：同样过一遍「列改名」，否则改完名字重读还是旧名）
            self.data[k] = _apply_rename_cfg(k, m[k]())
            df = self.data[k]
            # 打印这表加载后的形状，方便确认尺寸
            shape = f"{len(df)}行x{len(df.columns)}列" if isinstance(df, pd.DataFrame) else "非DataFrame"
            print(f"  reload {k:25s} → {shape}")
        # 若重载了 account_manager，其过滤逻辑影响 business_manager，联动重载
        if "account_manager" in data_keys and "business_manager" not in data_keys:
            print("🔗 account_manager 变更，联动 reload business_manager")
            self.data["business_manager"] = _apply_rename_cfg("business_manager", self._load_business_manager())
        # 收尾提示：只负责重读原始表，派生表的刷新在 refresh 里完成
        print(f"✅ reload 完成：{data_keys}—— 原始表已重读，派生表请交给 refresh")
        return self.data

    # --- 一次性读取所有数据到内存，只需运行一次 ---
    def load_all(self, force=None, progress=None):
        """一次性读取所有数据到内存，只需运行一次。force=True 时强制重读 Excel。
        progress：可选 dict，读取每张表前写入 {current, index, total} 供前端轮询。

        容错：单张表读不到（路径配错 / 文件暂时不在 / 表头改名）只跳过并记进
        self.failed，不再中断整条加载链 —— 否则一个源配错，整个页面就打不开。
        """
        if force is not None:
            self.force = force
        m = self._loader_map()
        total = len(m)
        self.failed = {}
        print("=" * 50)
        print(f"开始加载 {total} 张表...")

        for i, (key, load_fn) in enumerate(m.items(), 1):
            if progress:
                progress.update(phase="load", current=key, index=i, total=total)
            try:
                df = load_fn()
            except Exception as exc:
                # 读不到就跳过：记下原因继续读下一张，最后一并告警（不影响其他表）
                self.failed[key] = f"{type(exc).__name__}: {exc}"
                print(f"  [{i}/{total}] {key:25s} → ⚠️ 跳过（{type(exc).__name__}: {exc}）")
                continue
            self.data[key] = _apply_rename_cfg(key, df)      # IT-329：统一应用「列改名」（没配的表原样）
            # 显示加载进度：序号/总数 + 表名 + 行数
            shape = f"{len(df)}行x{len(df.columns)}列" if isinstance(df, pd.DataFrame) else "非DataFrame"
            print(f"  [{i}/{total}] {key:25s} → {shape}")

        print("=" * 50)
        print(f"加载完成：成功 {total - len(self.failed)}/{total} 张表")
        if self.failed:
            print(f"⚠️ 以下 {len(self.failed)} 张表读取失败（已跳过，其余不受影响）：")
            for k, why in self.failed.items():
                print(f"    · {k}：{why}")
            print("    → 到「配置中心 → 数据源路径」核对这几张表的路径与文件名")
        return self.data

    # --- 数据摘要打印（调试时用） ---
    def print_summary(self):
        """打印每张表的行数、列数、内存占用
        用法：loader.print_summary()
        """
        total_mem = 0
        for name, df in self.data.items():
            if isinstance(df, pd.DataFrame):
                mem = df.memory_usage(deep=True).sum() / 1024**2
                total_mem += mem
                print(f"  {name:25s}: {len(df):>6,} 行 x {len(df.columns):>2} 列 | {mem:>7.1f} MB")
        print(f"  {'总计':25s}: {total_mem:>7.1f} MB")