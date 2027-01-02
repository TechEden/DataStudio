#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
体检.py —— 装新机器 / 打不开页面时，先跑这一条命令。

    python 体检.py

做五件事（全是只读检查，不改任何文件）：
  ① Python 版本够不够
  ② 依赖包齐不齐（pandas / flask / openpyxl / numpy）
  ③ 5002 端口有没有被别的程序占着
  ④ 数据根目录能不能读到（数据从哪来）
  ⑤ 缓存目录能不能写（读取加速用的 cache/）

每项给「结论 + 怎么修」。全绿会直接告诉你：可以启动。
"""
import os
import socket
import sys
import importlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OK, BAD, WARN = "✓", "✗", "!"

problems = []          # (标题, 修法)


def line(mark, title, detail=""):
    print(f"  {mark}  {title}" + (f" —— {detail}" if detail else ""))


def check_python():
    v = sys.version_info
    if v >= (3, 9):
        line(OK, f"Python 版本 {v.major}.{v.minor}.{v.micro}", "满足要求（需要 3.9 以上）")
        return
    line(BAD, f"Python 版本 {v.major}.{v.minor}.{v.micro}", "太旧了，需要 3.9 及以上")
    problems.append(("Python 版本太低",
                     "装一个 3.9+ 的 Python（推荐 3.11），再用它跑：python 体检.py"))


def check_deps():
    need = {
        "pandas": "数据处理核心（必装）",
        "flask": "网页服务框架（必装）",
        "openpyxl": "读 .xlsx 用（必装）",
        "python_calamine": "读 Excel 的加速引擎（正式依赖，缺包回退 openpyxl 但大表明显变慢）",
        "numpy": "pandas 的依赖（一般随 pandas 自动装）",
    }
    missing = []
    for mod, why in need.items():
        try:
            m = importlib.import_module(mod)
            ver = getattr(m, "__version__", "?")
            line(OK, f"{mod} {ver}", why)
        except Exception as e:
            line(BAD, f"缺 {mod}", why)
            missing.append(mod)
    if missing:
        problems.append(("缺少依赖包：" + "、".join(missing),
                         "在本目录执行：pip install -r requirements.txt"
                         "（或者 pip install " + " ".join(missing) + "）"))


def check_port(port=5002):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    try:
        s.connect(("127.0.0.1", port))
        # 连得上 = 已经有东西在这个端口上
        line(WARN, f"端口 {port} 已被占用", "如果正是本系统在跑，那就没问题；否则要换端口")
        print("     （换端口：WB_PORT=5003 python app.py；启动脚本会自动避让）")
    except Exception:
        line(OK, f"端口 {port} 空闲", "可以启动")
    finally:
        s.close()


def read_base_path():
    """数据根目录：优先取数据源工作台的配置，回退 config.py 的内置设置。"""
    try:
        import json
        cfg = ROOT / "configs" / "datasource.json"
        if cfg.is_file():
            d = json.loads(cfg.read_text(encoding="utf-8"))
            p = (d.get("global_base_path") or "").strip()
            if p:
                return p, "configs/datasource.json"
    except Exception:
        pass
    try:
        sys.path.insert(0, str(ROOT))
        import config
        for name in ("BASE_PATH", "DATA_ROOT", "BASE_DIR"):
            p = getattr(config, name, None)
            if p:
                return str(p), f"config.py 的 {name}"
    except Exception:
        pass
    return "", ""


def check_data_root():
    p, src = read_base_path()
    if not p:
        line(WARN, "没有配置数据根目录", "「1 数据源」页里可以设置；不设也能用（只能靠上传/示例数据）")
        return
    path = Path(os.path.expanduser(p))
    if not path.exists():
        line(BAD, f"数据根目录不存在", f"{p}（来自 {src}）")
        problems.append(("数据根目录不存在",
                         "确认路径拼写；或在「1 数据源」页重新设置数据根目录"))
        return
    # 实际试着列一下目录（只读）
    try:
        names = os.listdir(path)[:5]
        line(OK, f"数据根目录可读", f"{p}（来源 {src}）")
        if names:
            print("     里面能看到：" + "、".join(names[:3]) + ("…" if len(names) > 3 else ""))
    except Exception as e:
        line(BAD, "数据根目录打不开", f"{p} —— {e}")
        problems.append(("数据根目录打不开", "检查这个目录的访问权限（尤其是从别人电脑拷来的路径）"))


def check_cache_dir():
    cache = ROOT / "cache" / "readcache"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        probe = cache / ".体检写入测试"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        line(OK, "缓存目录可写", str(cache.relative_to(ROOT)))
    except Exception as e:
        line(BAD, "缓存目录写不进去", f"{cache} —— {e}")
        problems.append(("缓存目录不可写", "给 cache/ 目录写权限；或整个项目拷到有权限的位置再跑"))


def check_import_app():
    """能 import app 说明代码本身没坏（语法/依赖层面）。"""
    try:
        sys.path.insert(0, str(ROOT))
        import app as _app  # noqa: F401
        line(OK, "主程序可加载", "app.py 导入成功")
    except Exception as e:
        line(BAD, "主程序加载失败", str(e)[:160])
        problems.append(("主程序加载失败", "把上面这条报错发给维护的人；常见原因是依赖没装全"))


def check_code_compat():
    """IT-339：代码里的写法，本机这个 Python 到底跑不跑得起来。

    为什么单列一项：像 `def f(x) -> list[str] | None` 这种注解，**语法是合法的**，
    `python -m py_compile` 查不出来 —— 但 Python 3.9 在 import 的那一刻会抛
        TypeError: unsupported operand type(s) for |: 'types.GenericAlias' and 'NoneType'
    表现为「主程序加载失败」或者「某个接口 500」，报错信息完全看不出是版本问题。
    这里把它翻译成人话。

    基准 = **本机正在跑的 Python**（不是项目地板）：本机能跑就不吓唬人。
    """
    try:
        sys.path.insert(0, str(ROOT))
        import compat_check
    except Exception as e:
        line(WARN, "代码兼容自检跳过了", "没找到 compat_check.py（%s）" % e)
        return
    try:
        hits, n = compat_check.scan(ROOT)
    except Exception as e:
        line(WARN, "代码兼容自检跳过了", str(e)[:120])
        return

    ver = "%d.%d.%d" % sys.version_info[:3]
    blocking, notes = compat_check.summarize(hits, sys.version_info[:2])

    if not blocking:
        line(OK, "代码写法与本机 Python 兼容", "Python %s · 扫了 %d 个 .py" % (ver, n))
        for h in notes[:3]:
            line(WARN, "（个人脚本）%s" % h.rel,
                 "第 %d 行用了高版本语法，自己留意" % h.lineno)
        return

    line(BAD, "有 %d 处写法本机 Python 跑不起来" % len(blocking),
         "本机 %s，这些写法要 %s+" % (ver, ".".join(str(x) for x in blocking[0].need)))
    for h in blocking[:6]:
        print("        %s" % h.text())
    if len(blocking) > 6:
        print("        … 另有 %d 处" % (len(blocking) - 6))
    problems.append((
        "有 %d 处代码写法要 Python %s+，本机是 %s（这才是「接口 500 / 选目录报错」的真因）" % (
            len(blocking), ".".join(str(x) for x in blocking[0].need), ver),
        "两条路任选：\n"
        "        ① 换用 Python 3.10 或更高版本来跑这个程序（推荐，最省事）；\n"
        "        ② 或让维护的人在报出来的文件顶部（docstring 之后）加一行 "
        "`from __future__ import annotations`"))


def read_output_base():
    """输出目录：在 configs/config.json 的 OUTPUT_BASE（导出 / 拆分的结果落到哪）。"""
    try:
        import json
        cfg = ROOT / "configs" / "config.json"
        if cfg.is_file():
            d = json.loads(cfg.read_text(encoding="utf-8"))
            return (d.get("OUTPUT_BASE") or "").strip()
    except Exception:
        pass
    return ""


def check_output_base():
    p = read_output_base()
    if not p:
        line(WARN, "没有设置输出目录", "导出 / 拆分结果会落到默认位置；要改去「数据源 → 全局设置」")
        return
    path = Path(os.path.expanduser(p))
    if path.exists():
        line(OK, "输出目录存在", p)
        return
    line(BAD, "输出目录不存在", f"{p} —— 导出 / 拆分写不进去")
    problems.append(("输出目录不存在（常见于「从别的电脑拷过来」）",
                     "去「1 数据源 → 主配置 → 全局设置」把「输出目录」改成这台机器上的路径，保存即可"))


def check_portable():
    """换机器专项（IT-327）：配置里还留着别的机器的绝对路径吗？"""
    import json
    import re
    cur = ""
    try:
        cfg = ROOT / "configs" / "datasource.json"
        if cfg.is_file():
            cur = (json.loads(cfg.read_text(encoding="utf-8")).get("global_base_path") or "").strip()
    except Exception:
        pass
    strays = []
    for rel in ("configs/config.json", "configs/datasource.json"):
        fp = ROOT / rel
        if not fp.is_file():
            continue
        try:
            txt = fp.read_text(encoding="utf-8")
        except Exception:
            continue
        for m in re.findall(r'"(?:[A-Za-z]:[\\/]|/)[^"]{3,}"', txt):
            v = m.strip('"')
            if v.startswith(("http", "cache/", "configs/", "input/", "output")):
                continue
            if cur and v.startswith(cur):
                continue          # 就是当前根目录，正常
            ev = os.path.expanduser(v)
            if os.path.isabs(ev) and not os.path.exists(ev):
                strays.append((rel, v))
    if not strays:
        line(OK, "配置里的路径都在本机", "没发现指向别的机器的绝对路径")
        return
    for rel, v in strays[:4]:
        line(BAD, "这条路径在本机不存在", f"{v}　（写在 {rel} 里）")
    problems.append((f"配置里有 {len(strays)} 条指向别处 / 别的机器的绝对路径",
                     "去「1 数据源 → 主配置 → 全局设置」改「数据根目录 / 输出目录」，保存即可"))


def check_cache_stale():
    """缓存是不是别的机器留下的（拷机器后很常见）。

    IT-419：登记簿从 `cache/datasrc/默认/manifest.json` 搬到了
    `configs/datasource.meta.json`（`cache/` 下只剩 readcache/）。
    这里仍用「**原样读盘**」而**不走 datasrc** —— 体检要在配置坏掉时也能给结论，
    不能反过来依赖被检对象。
    """
    mani = ROOT / "configs" / "datasource.meta.json"
    if not mani.is_file():
        return
    try:
        import json
        d = json.loads(mani.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(d, dict) or not d:
        return
    bad = 0
    for _k, rec in d.items():
        files = (rec.get("resolved_files") or []) if isinstance(rec, dict) else []
        if any(not os.path.exists(f) for f in files):
            bad += 1
    if bad:
        line(WARN, f"缓存里有 {bad} 张表的源文件路径已失效", "多半是换机器 / 挪目录留下的旧缓存")
        print("     （不影响使用：读表时会自动重新找文件；想干净可在数据源页点「清空缓存」）")
    else:
        line(OK, "缓存路径有效", "缓存的源文件都还在原位")


def check_platform_paths():
    """跨平台（IT-328）：系统信息 + Windows 盘符 + 数据根所在盘是否存在。

    Windows 上最典型的"到不了别的盘"就是：数据在 D 盘，而配置里写的根目录指向 C 盘或别的机器。
    这里直接把盘符列出来、并核对配置里那个盘在不在。
    """
    import platform
    line(OK, "运行环境", "%s %s · Python %s" % (platform.system(), platform.release(), platform.python_version()))
    if os.name != "nt":
        return
    import string
    drives = [c + ":\\" for c in string.ascii_uppercase if os.path.exists(c + ":\\")]
    if drives:
        line(OK, "这台机器上的盘符", "  ".join(drives))
    else:
        line(WARN, "没探测到可用盘符", "（很少见，可能磁盘未挂载）")
    p, _src = read_base_path()
    if not p:
        return
    drive = os.path.splitdrive(os.path.expanduser(p))[0]
    if drive and not os.path.exists(drive + "\\"):
        line(BAD, "数据根目录所在的盘不存在", "%s → 盘 %s 不在本机" % (p, drive))
        problems.append(("数据根在 %s 盘，但这台机器没有这个盘" % drive,
                         "去「1 数据源 → 主配置 → 全局设置」把「数据根目录」改成本机路径"
                         "（弹出的目录浏览器里可直接点盘符切到其他盘，也可直接粘贴路径）"))


def check_data_files():
    """数据文件完整性（IT-357）：xlsx 是 zip 包，跨机拷贝中断会截断 —— 文件在、大小看着正常，
    但读的时候才报 BadZipFile（2026-09-24 实际踩过：25年日志全量.xlsx 拷丢了结尾 4KB）。
    这里只验证 zip 目录能打开（很快，不读内容），坏的直接点名。"""
    p, _src = read_base_path()
    if not p:
        return
    root = Path(os.path.expanduser(p))
    if not root.is_dir():
        return
    files = sorted(set(root.rglob("*.xlsx")) | set(root.rglob("*.XLSX")))
    if not files:
        return
    bad = []
    for f in files:
        try:
            with open(f, "rb") as fh:
                if fh.read(2) != b"PK":      # 旧版 .xls 不是 zip，跳过
                    continue
            import zipfile
            zipfile.ZipFile(f).namelist()    # 只开目录，不读内容 —— 大文件也很快
        except Exception as e:
            bad.append((f, "%s: %s" % (type(e).__name__, str(e)[:50])))
    if not bad:
        line(OK, "数据文件完整性", "%d 个 xlsx 全部完好" % len(files))
        return
    line(BAD, "有 %d 个 xlsx 文件损坏（拷贝中断 / 传输出错）" % len(bad),
         "；".join("%s（%.0f MB）" % (f.name, f.stat().st_size / 1048576) for f, _ in bad[:5]))
    for f, e in bad:
        print("        · %s ← %s" % (f.relative_to(root), e))
    problems.append(("数据文件有损坏的（加载到它才会报错，现在就能查出来）",
                     "从原机器重新拷贝上面点名的文件；拷完再跑一次 `python 体检.py` 确认"))


def check_write_perm():
    """安装目录可写 —— 缓存 / 备份 / 保存配置都写在这里。"""
    probe = ROOT / ".wb_write_probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        line(OK, "安装目录可写", str(ROOT))
    except Exception as e:
        line(BAD, "安装目录不可写", "%s —— 缓存 / 备份 / 保存配置都会失败" % str(e)[:60])
        problems.append(("安装目录不可写（在系统保护目录 / 只读盘 / 需要管理员权限的位置）",
                         "把整个「可视化分析系统」文件夹移到「文档 / 桌面 / D 盘」这类可写位置，再重新启动"))


def main():
    print("═" * 62)
    print("  数据整合分析系统 · 环境体检")
    print("  （只读检查，不会改任何东西；项目目录：%s）" % ROOT)
    print("═" * 62)
    print("\n① Python")
    check_python()
    print("\n② 依赖包")
    check_deps()
    print("\n③ 端口")
    check_port()
    print("\n④ 数据根目录")
    check_data_root()
    print("\n⑤ 缓存目录")
    check_cache_dir()
    print("\n⑥ 主程序")
    check_import_app()
    check_code_compat()          # IT-339：注解里的高版本语法（py_compile 查不出来那类）
    print("\n⑦ 输出目录")
    check_output_base()
    print("\n⑧ 换机器检查")
    check_portable()
    check_cache_stale()
    check_data_files()           # IT-357：xlsx 拷贝截断（zip 目录打不开的坏文件）
    print("\n⑨ 跨平台与写权限")
    check_platform_paths()
    check_write_perm()

    print("\n" + "═" * 62)
    if not problems:
        print("  ✓ 全部通过 —— 可以启动：python app.py（或双击「启动.command」）")
        print("    启动后浏览器打开：http://127.0.0.1:5002")
    else:
        print(f"  发现 {len(problems)} 处要处理：")
        for i, (t, how) in enumerate(problems, 1):
            print(f"   {i}. {t}")
            print(f"      → {how}")
        print("\n  处理完再跑一次 `python 体检.py`，全绿了再启动。")
    print("═" * 62)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
