# -*- coding: utf-8 -*-
import os, re, sys, gc, warnings
from datetime import datetime
import numpy as np
import pandas as pd
warnings.filterwarnings("ignore", category=pd.errors.DtypeWarning)
from config import *
from utils import (sort_by_dept, read_or_convert, get_type_fast)


def _cal_key(key, fn=None):
    """IT-456（v750）：报表口径也**按口径键**取实现 —— 与 `pipeline._cal_key` 同一套规则，
    「键 → 脚本」只住 `scripts/lib/_registry.json`，本模块里不再出现任何脚本文件名。

    改前这里是「按脚本文件名取实现」的写法：脚本一改名，报表就会算不出来。
    """
    import pipeline as _pipe
    return _pipe._cal_key(key, fn)


# ==============================================================
# [7] 报表类 Reporter —— 组装宽表 + 出部门/维度报表（可参数化）
# ==============================================================
class Reporter:
    """负责 139四类清单 的数据组装与部门/维度报表输出。
    用法：
        reporter = Reporter(data, analyzer)
        t, report = reporter.build_dept_report(key="责任部门", dept_list=sales_dept)
    换维度 key="要客层级" / 换口径 th_income=500000, th_visit=5 / 换时间分两段 min_day_visit=(4个日期)
    """

    def __init__(self, data, analyzer=None):
        self.data = data            # DataLoader 加载好的所有原始表
        self.analyzer = analyzer    # 【IT-406 起已不用】保留形参只为兼容老调用；口径一律直调脚本层
        # 默认主表：改这里的值，build_dept_report() 什么都不传也会用它走 build_result
        self.main_table = data.get("major_customer_139")

    # ---------- 工具：把传进来的日期切成"每段 (起,止)" ----------
    @staticmethod
    def _parse_visit_ranges(min_day_visit):
        """兼容 2 或 4 个日期的高质量拜访时间段。
        传 2 个: (s1, e1)            -> 只统计 1 段
        传 4 个: (s1, e1, s2, e2)    -> 统计 2 段，各占一列
        返回: [(start, end), ...]
        """
        n = len(min_day_visit)
        if n == 2:
            return [tuple(min_day_visit)]
        if n == 4:
            return [(min_day_visit[0], min_day_visit[1]),
                    (min_day_visit[2], min_day_visit[3])]
        raise ValueError(f"min_day_visit 需传 2 或 4 个日期，当前传了 {n} 个")

    # ---------- 工具：把高质量拜访按 1~N 个时间段依次左连接 ----------
    def _merge_effective_visits(self, r, min_day_visit):
        """有几段日期就连几次高质量拜访；每次各占一列（列名带时间前缀不冲突）。"""
        d = self.data
        for s, e in self._parse_visit_ranges(min_day_visit):
            vi = _cal_key("get_effective_visit")(
                effective_visit=d["high_level_visit_2026"],
                min_day=s, max_day=e)[0]
            print(f"     · 高质量拜访 {s} ~ {e}：合并 {len(vi)} 行")
            r = r.merge(vi, how="left")
        return r

    # ---------- 工具：按"维度列定义表(DEPT_ORDER)"自动决定排序顺序 ----------
    @staticmethod
    def _resolve_dept_list(df, key):
        """没传 dept_list 时，查 DEPT_ORDER 表决定排序顺序。
        查得到 → 用对应的顺序列表；
        查不到 → 打印提示，并退回数据出现的顺序（不做错排）。"""
        # 清掉"总计"行后取该列去重值，用来兜底
        vals = [str(v).replace("\u3000", "").strip()
                for v in df[key].dropna().unique() if v != "总计"]

        order = DEPT_ORDER.get(key)        # 维度列在不在映射表里
        if order is None:
            print(f"   · 未注册维度 '{key}' 的排序，按数据出现顺序排序（可在 DEPT_ORDER 加一行）")
            return vals

        # order 是列表 → 直接用；是字符串 → 取模块里同名的全局列表
        if isinstance(order, list):
            print(f"   · 维度 '{key}' 按 DEPT_ORDER 中列表顺序排序")
            return order
        dept_lst = globals().get(order)
        if dept_lst is None:
            print(f"   · 全局列表 '{order}' 不存在，按数据出现顺序排序")
            return vals
        print(f"   · 维度 '{key}' 自动套用 '{order}' 顺序")
        return dept_lst

    # ---------- 构造结果表（宽表） ----------
    def build_result(self, major_customer=None, cols=None,
                     min_day_visit=("2026-01-01", "2026-07-31"),
                     min_day_opp=("2025-01-01", "2026-07-31"),
                     min_day_public25=("2025-01-01", "2025-12-31"),
                     min_day_public26=("2026-01-01", "2026-07-31")):
        """多表关联组装成一张宽表（每客户一行）。主表/保留列/各时间段日期都可换。"""
        d = self.data
        if major_customer is None:                 # 未指定主表 → 用实例里的默认主表
            major_customer = self.main_table
        if cols is None:                           # 默认保留列
            cols = ["责任部门", "企业名称", "立户CO"]

        print("▶ 组装宽表：主表 {} 行，保留列 {}".format(len(major_customer), cols))
        result = (
            major_customer[cols]
            # ① 补要客层级
            .merge(d["major_customer_all"][["P码", "要客层级"]], how="left")
            # ② 高质量拜访（传 2 个日期连一次，传 4 个日期连两次）
            .pipe(lambda r: self._merge_effective_visits(r, min_day_visit))
            # ③ 商机
            .merge(_cal_key("get_opportunity_table")(
                       df_cb=d["opportunity_cb"], df_jf=d["opportunity_jf"],
                       min_day=min_day_opp[0], max_day=min_day_opp[1])
                   .rename(columns={"CO编号": "立户CO"}), how="left")
            # ④ 收入 25 / 26（键统一成「去CO」，去掉 CO: 前缀）
            .assign(去CO=lambda x: x["立户CO"].astype(str).str.replace(r"^CO:", "", regex=True))
            .merge(d["income_table_25_group"].rename(columns={"集团编号": "去CO"}), how="left")
            .merge(d["income_table_26_group"].rename(columns={"集团编号": "去CO"}), how="left")
            # ⑤ 公开市场中标 25 / 26
            .merge(_cal_key("get_public_tender_table")(
                       public_tender_table=d["public_tender_25"],
                       min_day=min_day_public25[0], max_day=min_day_public25[1])
                   .rename(columns={"CO编号": "立户CO"}), how="left")
            .merge(_cal_key("get_public_tender_table")(
                       public_tender_table=d["public_tender_26"],
                       min_day=min_day_public26[0], max_day=min_day_public26[1])
                   .rename(columns={"CO编号": "去CO"}), how="left")
            # ⑥ 客户经理信息（客户服务编号 对齐 立户CO）
            .merge(d["customer_table"], how="left")
            .assign(数据生成时间=datetime.now().strftime("%Y%m%d"))
        )
        print("✅ 宽表完成：{} 行 × {} 列".format(result.shape[0], result.shape[1]))
        return result

    # ---------- 构造分析表（按 责任部门 / 要客层级 / 客户经理 出报表） ----------
    def build_dept_report(self, df=None, key="责任部门", dept_list=None,
                          income_col=None, visit_col=None,
                          name_col="客户经理名称", level_col="要客层级",
                          cust_col="企业名称",
                          th_income=100000, th_visit=10,
                          bins=(0, 6, 10, 50, np.inf),
                          bucket_labels=("1-6次人数", "7-10次人数", "10-50次人数", "50次以上人数"),
                          major_customer=None, cols=None,
                          min_day_visit=("2026-01-01", "2026-07-31"),
                          min_day_opp=("2025-01-01", "2026-07-31"),
                          min_day_public25=("2025-01-01", "2025-12-31"),
                          min_day_public26=("2026-01-01", "2026-07-31")):
        """按维度 key 出一张报表：先组宽表(可选) → 打标记 → 分别透视 → 拼接 → 派生 → 排序。

        df            已组好的宽表；不传则用下方 major_customer / 日期参数现组
        key           透视维度列（责任部门 / 要客层级 / 客户经理名称 …）
        dept_list     排序顺序（缺省按数据里出现的顺序）
        th_income / th_visit   判定"收入大于10万 / 普拜大于10次"的阈值
        bins, bucket_labels    客户总拜访次数的分档区间与标签
        返回:
          t      : 打标后的明细表（每客户一行，含所有辅助列），想再深挖用它
          report : 透视拼接排序后的最终报表（按 key 分行）
        """
        # ① 宽表来源：给了 df 直接用，否则现组
        if df is None:
            df = self.build_result(
                major_customer=major_customer, cols=cols,
                min_day_visit=min_day_visit, min_day_opp=min_day_opp,
                min_day_public25=min_day_public25, min_day_public26=min_day_public26,
            )
        print("▶ 打标记：按 key='{}' 加辅助列…".format(key))

        # 排序顺序：没传 dept_list → 自动按表里的部门值选用 全称(SALES_DEPT)/简称(sales_dept) 列表
        if dept_list is None:
            dept_list = self._resolve_dept_list(df, key)
        if income_col is None:                                                 # 收入合计列：取最后一个"收入_合计（元）"
            income_col = df.columns[df.columns.str.endswith("收入_合计（元）")].tolist()[-1]
        if visit_col is None:                                                  # 总拜访列：取最后一个"_new_客户经理出访次数"
            visit_col = df.columns[df.columns.str.endswith("_new_客户经理出访次数")].tolist()[-1]

        # ══ ① 打标记・加辅助列：先数值列，再基础 0/1 标志，再组合标志 ══
        t = (
            df.assign(
                高拜总次=lambda x: x[x.filter(regex=r"_new_(高拜来访次数|最高[一二三]级次数)$").columns]
                                   .apply(pd.to_numeric, errors="coerce").fillna(0)
                                   .sum(axis=1).astype("Int64"),
                客户经理出访次数=lambda x: pd.to_numeric(x[visit_col], errors="coerce").fillna(0),
                收入_合计=lambda x: pd.to_numeric(x[income_col], errors="coerce").fillna(0),
            )
            .assign(
                客户经理拜访档次=lambda x: pd.cut(x["客户经理出访次数"], bins=bins,
                                              labels=list(bucket_labels), right=False),
                普拜大于10次=lambda x: (x["客户经理出访次数"] >= th_visit).astype(int),
                收入大于10万=lambda x: (x["收入_合计"] >= th_income).astype(int),
                收入破零=lambda x: (x["收入_合计"] > 0).astype(int),
            )
            .assign(
                拜访超10次好客情=lambda x: ((x["普拜大于10次"] == 1) & (x["收入大于10万"] == 1)).astype(int),
                拜访不足10次好客情=lambda x: ((x["普拜大于10次"] == 0) & (x["收入大于10万"] == 1)).astype(int),
            )
        )
        print("   ✅ 标记完成：{} 行".format(len(t)))

        # ══ ② 分别透视 ══
        print("   ▶ 分别透视：客户家数 / 经理分桶 / 档次分档 / 收入 / 单列家数…")
        # ① 客户家数：key × 要客层级（同列时退化为单维计数）
        if key == level_col:
            p_client = (
                t.pivot_table(index=key, values=cust_col,
                              aggfunc="count", margins=True, margins_name="总计")
                 .fillna(0).astype("Int64").add_prefix("客户家数_")
            )
        else:
            p_client = (
                t.pivot_table(index=key, columns=level_col, values=cust_col,
                              aggfunc="count", margins=True, margins_name="总计")
                 .pipe(lambda p: p.droplevel(0, axis=1) if p.columns.nlevels > 1 else p)
                 .fillna(0).astype("Int64").add_prefix("客户家数_")
            )
        # ② 客户经理频次分桶：key × 客户经理名称
        p_bucket = (
            t.pivot_table(index=key, columns=name_col, values="客户经理出访次数",
                          aggfunc="sum", fill_value=0, margins=True, margins_name="总计")
            .pipe(lambda p: pd.concat([
                p.drop(columns="总计")
                 .apply(lambda row: row.value_counts(bins=bins, sort=False), axis=1)
                 .set_axis(list(bucket_labels), axis=1).astype("Int64"),
                p[["总计"]].rename(columns={"总计": "部门总频次"}),
                p.drop(columns="总计").ne(0).sum(axis=1).rename("客户经理数").to_frame().astype("Int64"),
            ], axis=1))
            .assign(人均频次=lambda x: (x["部门总频次"] / x["客户经理数"]).round(2))
            .add_prefix("客户经理拜访频次_")
        )
        # ③ 客户按拜访档次分档 → 各档客户家数
        p_total = (
            t.pivot_table(index=key, columns="客户经理拜访档次", values=cust_col,
                          aggfunc="count", fill_value=0, observed=False,
                          margins=True, margins_name="总计")
             .fillna(0).astype("Int64").add_prefix("客户普通总拜访_")
        )
        # ④ 收入
        p_income = (
            t.pivot_table(index=key, values=income_col, aggfunc="sum",
                          margins=True, margins_name="总计")
             .fillna(0).round(0).astype("Int64").add_prefix("收入_")
        )
        # ⑤ 其余单列 sum 家数：循环生成（想加指标只改 (列, 前缀) 配置表）
        p_list = [
            t.pivot_table(index=key, values=col, aggfunc="sum",
                          margins=True, margins_name="总计")
             .fillna(0).astype("Int64").add_prefix(prefix)
            for col, prefix in [
                ("客户经理出访次数",    "拜访_"),
                ("高拜总次",           "高拜_"),
                ("普拜大于10次",       "超10次_"),
                ("收入破零",           "有销_"),
                ("收入大于10万",       "超10万_"),
                ("拜访超10次好客情",   "好客情_超10_"),
                ("拜访不足10次好客情", "好客情_不足10_"),
            ]
        ]

        # ══ ③ 拼接所有透视结果 ══
        wide = pd.concat([p_client, p_bucket, p_total, p_income] + p_list, axis=1)
        print("   ✅ 拼接完成：{} 行 × {} 列".format(wide.shape[0], wide.shape[1]))

        # 取"客户家数总计"列（兼容 十字_总计 / 单维 cust_col 结尾两种命名）
        _cust_tot = [c for c in wide.columns
                     if str(c).startswith("客户家数_") and str(c).endswith(("总计", cust_col))]
        if not _cust_tot:
            raise ValueError("找不到客户家数总计列，实际列名: " + str(list(wide.columns)))
        cust_total = _cust_tot[0]

        # ══ ④ 派生指标（cust_total 是列名，取值必须写 x[cust_total]）══
        print("   ▶ 计算派生指标（分母总计列={}）…".format(cust_total))
        wide = (
            wide.assign(
                客户经理_户均拜访_次数=lambda x: (x["拜访_客户经理出访次数"] / x[cust_total]).round(2),
                高层拜访_户均拜访_次数=lambda x: (x["高拜_高拜总次"] / x[cust_total]).round(2),
                有销_收入破零家数=lambda x: x["有销_收入破零"].astype("Int64"),
                有销_客户占比=lambda x: (x["有销_收入破零家数"] / x[cust_total]).round(4),
                好客情_收入大于10万家数=lambda x: x["超10万_收入大于10万"].astype("Int64"),
                好客情_渗透率=lambda x: (x["好客情_收入大于10万家数"] / x[cust_total]).round(4),
                拜访_超10次_家数=lambda x: x["超10次_普拜大于10次"].astype("Int64"),
                拜访_超10次_家数占比=lambda x: (x["拜访_超10次_家数"] / x[cust_total]).round(4),
                拜访超10次_好客情家数=lambda x: x["好客情_超10_拜访超10次好客情"].astype("Int64"),
                拜访超10次_好客情家数_占比=lambda x: (x["拜访超10次_好客情家数"] / x["拜访_超10次_家数"]).round(4),
                拜访不足10次_好客情家数=lambda x: x["好客情_不足10_拜访不足10次好客情"].astype("Int64"),
                拜访不足10次_好客情家数_占比=lambda x: (
                    x["拜访不足10次_好客情家数"] / (x[cust_total] - x["拜访_超10次_家数"])).round(4),
            )
        )

        # ══ ⑤ 排序（总计行放最后）══
        print("   ▶ 按部门顺序排序…")
        report = sort_by_dept(wide, dept_list)
        print("✅ 报表完成：{} 行 × {} 列".format(report.shape[0], report.shape[1]))
        return t, report