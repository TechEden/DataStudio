# -*- coding: utf-8 -*-
"""把现有 config.py 里的业务口径导出成「口径包」JSON（IT-269）。

用法：
    python 导出口径包.py

产物：configs/profiles/我的口径.json
（IT-426：原来叫「北京移动政企口径」—— 那是单位专属叫法，跟着 packet 走会连单位名一起泄出去；
  改成中性名。**已导出过的旧文件不受影响**，只是以后导出的叫这个名字。）
口径包只描述「表位 / 业务常量 / 派生开关」四件事，不含任何机器路径
（路径是每台机器各填各的，留在 config.py / 配置中心里）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config as C  # noqa: E402

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "configs", "profiles")
os.makedirs(OUT_DIR, exist_ok=True)
OUT = os.path.join(OUT_DIR, "我的口径.json")


# 表位 → 常见文件名关键词（中文）。真实文件名多是中文，光靠英文标识匹配不上，
# 这里按业务常识预置；不够用可直接改 configs/profiles/*.json 里的 keys。
SLOT_KEYWORDS = {
    "income": ["信收", "收入", "income"],
    "visit_log_2026": ["拜访", "visit"],
    "visit_log_2025": ["拜访", "visit"],
    "high_level_visit": ["高层", "高层拜访", "high"],
    "high_level_visit_2026": ["高层", "高层拜访", "high"],
    "customer_table": ["客户", "customer"],
    "account_manager": ["客户经理", "经理"],
    "business_manager": ["商务经理", "楼宇经理", "经理"],
    "classify_title": ["职务", "字典", "分级"],
    "classify_title_dict": ["职务", "字典", "分级"],
    "opportunity": ["商机", "opportunity"],
    "opportunity_cb": ["商机"],
    "opportunity_jf": ["商机"],
    "public_tender_25": ["招投标", "招标", "tender"],
    "public_tender_26": ["招投标", "招标", "tender"],
    "core_business_info": ["核心业务", "集客", "清单"],
    "cust_info": ["客户", "customer"],
}


def build_slots():
    """表位清单：key（系统用）→ 中文名 + 文件名关键词（用于扫描后自动对号入座）。"""
    fk = getattr(C, "FILE_KEY_TO_DATA", {}) or {}
    names = getattr(C, "FILE_TABLE_NAMES", {}) or {}
    slots = []
    for key, tables in fk.items():
        if not key.endswith("_path"):
            continue
        base = key[:-5]
        t0 = (tables or [base])[0]
        cn_name = names.get(t0, t0)
        kws = list(SLOT_KEYWORDS.get(base, []))
        for extra in [cn_name, t0] + [t for t in (tables or []) if t != t0]:
            if extra and extra not in kws:
                kws.append(extra)
        slots.append({
            "key": base,
            "name": cn_name,
            "keys": kws,
            "required": False,
        })
    # 收入表不走 FILE_KEY_TO_DATA（它是按「年月」拼路径的），单独补一个表位
    if not any(sl["key"] == "income" for sl in slots):
        slots.insert(0, {"key": "income", "name": "收入表",
                         "keys": ["信收", "收入", "income", "income_table"],
                         "required": False})
    return slots


def main():
    profile = {
        "id": "my_caliber",
        "name": "我的口径",
        "desc": "从 config.py 自动导出：表位 / 业务常量。派生分析默认关闭（改由工具脚本生成）。",
        "version": "2026-09-14",
        "slots": build_slots(),
        "constants": {
            "SALES_DEPT": list(getattr(C, "SALES_DEPT", []) or []),
            "DEPT_MAPPING_TARGETS": getattr(C, "DEPT_MAPPING_TARGETS", {}) or {},
            "SORT_LISTS": getattr(C, "SORT_LISTS", {}) or {},
        },
        "derived_enabled": bool(getattr(C, "DERIVED_ENABLED", False)),
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(profile, f, ensure_ascii=False, indent=2)
    print("已导出 →", OUT)
    print("  表位:", len(profile["slots"]), "个 | 部门:", len(profile["constants"]["SALES_DEPT"]), "个")


if __name__ == "__main__":
    main()
