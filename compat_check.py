# -*- coding: utf-8 -*-
"""compat_check.py —— Python 版本兼容自检（IT-339）。

为什么要有这个文件
------------------
项目对外承诺的是 **「Python 3.9 或更高」**（见 启动.bat / 启动.py / 体检.py / 使用说明书）。

但有一类写法**能在开发机的 3.10+ 上跑得好好的、一到 3.9 就炸**，而且 `python -m py_compile`
和 `node --check` 那种语法检查**查不出来**（语法合法，是**运行时求值**才出事）：

    def _usecols_of(columns) -> list[str] | None:      # ← 这行就是 v690 发出去的那个 bug

    在 3.9 上 import 这个模块直接抛：
        TypeError: unsupported operand type(s) for |: 'types.GenericAlias' and 'NoneType'

    → `import datasrc` 失败 → `/api/ds/config`、`/api/ds/base_path` 全 500
    → 用户看到的是「选目录报错」，实际是 Python 版本不合。

修法只有一行（在文件 docstring 之后、任何 import 之前）：
    from __future__ import annotations
这行让**注解变成字符串、永不求值** → Python 3.8+ 都能正常导入，`X | None` 写法一个字不用改。

这个模块干的事：用 AST 扫一遍，把这些「高版本专属」写法连**文件名 + 行号 + 需要哪个版本**
一起报出来。

两处调用（判定基准不同，别混）
----------------------------
- `release.py` 打包前守卫 → 基准 = **MIN_PY**（项目承诺的地板）。高过地板就中止打包，
  因为包要发给别人，别人的机器可能就是 3.9。
- `体检.py`「⑥ 主程序」 → 基准 = **本机正在跑的 Python**。只报「本机真跑不起来」的，
  免得在一台 3.10 机器上吓唬人。

只依赖标准库 —— 因为它要在「依赖还没装齐」「Python 版本偏低」的机器上也能跑，
所以本文件自己也不许用高版本语法（`ast.Match` / `ast.TryStar` / `ast.TypeAlias`
这几个节点类型统一用 getattr 兜住）。
"""

import ast
import io
import os
import sys

# 项目承诺的最低版本（改这里 = 抬高/降低门槛，两个调用方都跟着变）
MIN_PY = (3, 9)

# 这些目录不扫（构建产物 / 历史归档 / 缓存）
SKIP_DIR_NAMES = frozenset({
    "__pycache__", ".git", ".idea", ".vscode", ".venv", "venv", "env",
    "_debug", "_archive", "archive", "cache", "output", "backup", "logs",
    "node_modules", "文档归档",
})

# 这些目录里的命中算「提示」不算「错误」——用户自己写的脚本，系统不替他拦发布
SOFT_DIR_NAMES = frozenset({"user_scripts"})

# 各版本的分水岭（写到说明里，排查时一眼能对上）
NEED = {
    "pep604": (3, 10),      # `X | None` 注解
    "match": (3, 10),       # match / case
    "zip-strict": (3, 10),  # zip(strict=)
    "isinstance-union": (3, 10),   # isinstance(x, A | B)
    "dataclass-slots": (3, 10),    # @dataclass(slots=True)
    "bit-count": (3, 10),          # int.bit_count()
    "except*": (3, 11),            # try/except*
    "tomllib": (3, 11),            # import tomllib
    "datetime-UTC": (3, 11),       # datetime.UTC
    "typing-new": (3, 11),         # typing.Self / Never / TypeAliasType
    "file-digest": (3, 11),        # hashlib.file_digest
    "type-alias": (3, 12),         # type X = ...
    "syntax": (99, 0),             # 当前解释器解析不了 → 一定有问题
}


def _v(t):
    return ".".join(str(x) for x in t)


class Hit(object):
    """一条不合规。

    soft=True  → 只出现在 user_scripts/ 里（用户自己的脚本），不拦发布
    need       → 这条写法最低要哪个 Python 版本
    """

    __slots__ = ("rel", "lineno", "kind", "detail", "soft", "need")

    def __init__(self, rel, lineno, kind, detail, need=None, soft=False):
        self.rel = rel
        self.lineno = lineno
        self.kind = kind
        self.detail = detail
        self.soft = soft
        self.need = need or NEED.get(kind, (3, 10))

    def text(self):
        return "{}:{}  {}".format(self.rel, self.lineno, self.detail)

    def blocks(self, baseline):
        """相对 baseline（如项目地板 MIN_PY 或本机版本）算不算问题。"""
        return self.need > tuple(baseline)

    def __repr__(self):
        return "<Hit {}:{} {}>".format(self.rel, self.lineno, self.kind)


def _has_bitor(node):
    """注解里有没有 `A | B`（PEP 604）。"""
    for n in ast.walk(node):
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr):
            return True
    return False


def _ann_nodes(fn):
    """把一个函数定义里所有注解节点收集起来。"""
    out = []
    a = fn.args
    for arg in list(a.posonlyargs) + list(a.args) + list(a.kwonlyargs):
        if arg.annotation is not None:
            out.append(arg.annotation)
    if a.vararg is not None and a.vararg.annotation is not None:
        out.append(a.vararg.annotation)
    if a.kwarg is not None and a.kwarg.annotation is not None:
        out.append(a.kwarg.annotation)
    if fn.returns is not None:
        out.append(fn.returns)
    return out


def _name_of(node):
    """把调用/属性节点还原成点号名字，取不到就返回空串。"""
    try:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            base = _name_of(node.value)
            return (base + "." + node.attr) if base else node.attr
        if isinstance(node, ast.Call):
            return _name_of(node.func)
    except Exception:
        pass
    return ""


_FIX_604 = ("函数 `{}` 的注解用了 `X | None` 写法（要 Python 3.10+；"
            "本文件没有 `from __future__ import annotations`）")


def _scan_tree(tree, rel, lazy_annotations, soft, hits):
    # ⚠ 本文件自己要在 3.9 上也能跑：ast.Match / TryStar / TypeAlias 在低版本里不存在，
    #   一律 getattr 兜住，取不到就当这个版本没有这种语法节点。
    MatchNode = getattr(ast, "Match", None)
    TryStarNode = getattr(ast, "TryStar", None)
    TypeAliasNode = getattr(ast, "TypeAlias", None)

    for node in ast.walk(tree):
        # ── PEP 604：`X | None` 注解（3.10+）──────────────────────────
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not lazy_annotations:
                for ann in _ann_nodes(node):
                    if _has_bitor(ann):
                        hits.append(Hit(rel, node.lineno, "pep604",
                                        _FIX_604.format(node.name), soft=soft))
                        break
        elif isinstance(node, ast.AnnAssign):
            if (not lazy_annotations and node.annotation is not None
                    and _has_bitor(node.annotation)):
                hits.append(Hit(rel, node.lineno, "pep604",
                                "变量注解用了 `X | None` 写法（要 Python 3.10+）", soft=soft))

        # ── match 语句（3.10+）────────────────────────────────────────
        elif MatchNode is not None and isinstance(node, MatchNode):
            hits.append(Hit(rel, node.lineno, "match", "用了 `match` 语句（要 Python 3.10+）", soft=soft))

        # ── try / except*（3.11+）────────────────────────────────────
        elif TryStarNode is not None and isinstance(node, TryStarNode):
            hits.append(Hit(rel, node.lineno, "except*",
                            "用了 `except*` 异常组语法（要 Python 3.11+）", soft=soft))

        # ── `type X = ...` 类型别名语句（3.12+）───────────────────────
        elif TypeAliasNode is not None and isinstance(node, TypeAliasNode):
            hits.append(Hit(rel, node.lineno, "type-alias",
                            "用了 `type X = ...` 类型别名语句（要 Python 3.12+）", soft=soft))

        elif isinstance(node, ast.Call):
            fn = _name_of(node.func)
            kws = [k.arg for k in node.keywords]
            if fn == "zip" and "strict" in kws:
                hits.append(Hit(rel, node.lineno, "zip-strict", "`zip(strict=...)` 要 Python 3.10+", soft=soft))
            if fn in ("isinstance", "issubclass") and node.args and _has_bitor(node.args[-1]):
                hits.append(Hit(rel, node.lineno, "isinstance-union",
                                "`isinstance(x, A | B)` 要 Python 3.10+（改用元组 (A, B)）", soft=soft))
            if fn == "dataclass" and "slots" in kws:
                hits.append(Hit(rel, node.lineno, "dataclass-slots",
                                "`@dataclass(slots=True)` 要 Python 3.10+", soft=soft))
            if fn.endswith("file_digest"):
                hits.append(Hit(rel, node.lineno, "file-digest",
                                "`hashlib.file_digest` 要 Python 3.11+", soft=soft))

        elif isinstance(node, ast.Attribute):
            if node.attr == "bit_count":
                hits.append(Hit(rel, node.lineno, "bit-count", "`int.bit_count()` 要 Python 3.10+", soft=soft))
            if node.attr == "UTC" and _name_of(node.value).endswith("datetime"):
                hits.append(Hit(rel, node.lineno, "datetime-UTC",
                                "`datetime.UTC` 要 Python 3.11+（改用 timezone.utc）", soft=soft))

        elif isinstance(node, ast.Import):
            for al in node.names:
                if al.name.split(".")[0] == "tomllib":
                    hits.append(Hit(rel, node.lineno, "tomllib", "`tomllib` 要 Python 3.11+", soft=soft))

        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            if mod == "tomllib":
                hits.append(Hit(rel, node.lineno, "tomllib", "`tomllib` 要 Python 3.11+", soft=soft))
            if mod == "typing":
                for al in node.names:
                    if al.name in ("Self", "Never", "TypeAliasType"):
                        hits.append(Hit(rel, node.lineno, "typing-new",
                                        "`typing.{}` 要 Python 3.11+".format(al.name), soft=soft))


def scan(root, extra_skip=()):
    """扫 root 下所有 .py。

    返回 `(hits, n_scanned)`：
      hits      —— Hit 列表（`h.soft=True` 是用户脚本里的，仅供参考）
      n_scanned —— 实际解析成功的文件数
    """
    root = os.path.abspath(str(root))
    skip = set(SKIP_DIR_NAMES) | set(extra_skip)
    hits, n = [], 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        parts = os.path.relpath(dirpath, root).split(os.sep)
        soft = any(part in SOFT_DIR_NAMES for part in parts)
        for fn in sorted(filenames):
            if not fn.endswith(".py"):
                continue
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, root).replace(os.sep, "/")
            try:
                src = io.open(fp, encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            try:
                tree = ast.parse(src)
            except SyntaxError as e:
                # 多半就是「用了本解释器不认识的语法」——正是要抓的东西
                hits.append(Hit(rel, e.lineno or 0, "syntax",
                                "语法本解释器解析不了：{}（可能用了更高版本的语法）".format(e.msg),
                                soft=soft))
                continue
            except Exception:
                continue
            n += 1
            _scan_tree(tree, rel, "from __future__ import annotations" in src, soft, hits)
    hits.sort(key=lambda h: (h.soft, h.rel, h.lineno))
    return hits, n


def summarize(hits, baseline):
    """按 baseline（如 MIN_PY 或本机版本）把 hits 分成 (要拦的, 仅提示的)。"""
    blocking, notes = [], []
    for h in hits:
        if not h.blocks(baseline):
            continue
        (notes if h.soft else blocking).append(h)
    return blocking, notes


def main(argv=None):
    """命令行直跑：`python compat_check.py [项目目录]`。"""
    args = argv if argv is not None else sys.argv[1:]
    root = args[0] if args else os.path.dirname(os.path.abspath(__file__))
    hits, n = scan(root)
    blocking, notes = summarize(hits, MIN_PY)

    print("本机 Python {}.{}.{} | 扫了 {} 个能解析的 .py | 项目地板 {}+".format(
        sys.version_info[0], sys.version_info[1], sys.version_info[2], n, _v(MIN_PY)))

    if not blocking:
        print("  ✓ 没发现超过地板版本的写法 —— Python {}+ 都能正常 import。".format(_v(MIN_PY)))
    for h in blocking:
        print("  ✗ [{}] {}".format(_v(h.need), h.text()))
    if notes:
        print("  ! 在你的个人脚本里（不拦发布，自己留意）：")
        for h in notes:
            print("      [{}] {}".format(_v(h.need), h.text()))
    if blocking:
        print("\n  修法：在报出来的文件顶部（模块 docstring 之后、任何 import 之前）加一行")
        print("        from __future__ import annotations")
        print("  这行让注解变成字符串、永不求值 → Python 3.8+ 都能正常导入。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
