# -*- coding: utf-8 -*-
"""
exprlib.py —— KNIME 风格表达式引擎（Rule Engine / String Manipulation / Multi Column / Column Expressions 共用）

设计要点
- **不用 eval**：自己写词法 + 递归下降解析，只支持白名单运算符与函数 → 不存在代码注入。
- **向量化**：列引用解析成 pandas Series，函数对 Series 与标量都可用（任一参数是 Series 就返回 Series）。
- **对齐 KNIME 语义**（对齐点见《KNIME四节点复刻清单.md》）：
  * 列引用 `$列名$`；多列的 `$$CURRENTCOLUMN$$`
  * 字符串字面量 `"..."`（`\\` 转义）与 `/.../`（KNIME 用于"内容含双引号"的写法）
  * 逻辑 AND/OR/XOR/NOT（大小写敏感），比较优先于逻辑
  * LIKE（`*`/`?` 通配）、MATCHES（**整串**正则）、IN (...)、TRUE/FALSE
  * 缺失值：普通比较遇缺失为 False；`=,=` 为"两边都缺失也算相等"
  * 三目 `cond ? a : b`
- 官方示例全部作为断言用例，见 scripts/exprlib_test.py
"""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime
from urllib.parse import quote as _url_quote, unquote as _url_unquote

import numpy as np
import pandas as pd

# ────────────────────────── 缺失值工具 ──────────────────────────

_NA = pd.NA


def is_missing_scalar(v):
    if v is None:
        return True
    if isinstance(v, float) and math.isnan(v):
        return True
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _is_series(x):
    return isinstance(x, pd.Series)


def _is_collection(x):
    """集合（多值）：Python list/tuple 或 Series 里装的是 list。"""
    if isinstance(x, (list, tuple)):
        return True
    if _is_series(x):
        return True
    return False


def _len_of(x):
    if _is_series(x):
        return x.map(lambda v: len(v) if isinstance(v, (list, tuple, str)) else 1)
    return len(x) if isinstance(x, (list, tuple, str)) else 1


def _truthy(x):
    """把布尔序列/标量统一成 bool（缺失 → False，对齐 KNIME：缺失参与的判断为假）。"""
    if _is_series(x):
        return x.fillna(False).astype(bool)
    return False if is_missing_scalar(x) else bool(x)


# ────────────────────────── 词法 ──────────────────────────

TOKEN_RE = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<comment>//[^\n]*)
    | (?P<curcol>\$\$CURRENTCOLUMN\$\$)
    | (?P<colref>\$[^$\n]*\$)
    | (?P<str>"(?:\\.|[^"\\])*")
    | (?P<slashstr>/(?:\\.|[^/\\])*/)
    | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\.\d+)
    | (?P<op>=,=|=>|==|!=|<=|>=|\*\*|&&|\|\||[-+*/%<>=!?:,()\[\]])
    | (?P<ident>[A-Za-z_\u4e00-\u9fa5][A-Za-z0-9_\u4e00-\u9fa5.]*)
    """,
    re.VERBOSE,
)

KEYWORDS = {"AND", "OR", "XOR", "NOT", "IN", "LIKE", "MATCHES", "TRUE", "FALSE", "NULL", "MISSING"}


class ExprError(ValueError):
    """表达式错误（带人话说明，前端直接展示）。"""


def tokenize(text):
    """把表达式切成 token 列表 [(kind, value, pos)]。"""
    toks, i, n = [], 0, len(text)
    while i < n:
        m = TOKEN_RE.match(text, i)
        if not m:
            raise ExprError(f"第 {text.count(chr(10), 0, i) + 1} 行有无法识别的字符：{text[i:i + 12]!r}")
        i = m.end()
        kind = m.lastgroup
        if kind in ("ws", "comment"):
            continue
        toks.append((kind, m.group(), m.start()))
    toks.append(("eof", "", n))
    return toks


# ────────────────────────── 语法树 ──────────────────────────

class Node:
    __slots__ = ()


class Lit(Node):
    __slots__ = ("v",)

    def __init__(self, v):
        self.v = v


class ColRef(Node):
    """$列名$ / $$CURRENTCOLUMN$$ / ROWID / ROWINDEX / ROWCOUNT"""

    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name


class Call(Node):
    __slots__ = ("fn", "args")

    def __init__(self, fn, args):
        self.fn = fn
        self.args = args


class Bin(Node):
    __slots__ = ("op", "l", "r")

    def __init__(self, op, l, r):
        self.op = op
        self.l = l
        self.r = r


class Un(Node):
    __slots__ = ("op", "x")

    def __init__(self, op, x):
        self.op = op
        self.x = x


class Ternary(Node):
    __slots__ = ("c", "a", "b")

    def __init__(self, c, a, b):
        self.c, self.a, self.b = c, a, b


CMP_OPS = {"=", "==", "!=", "=,=", "<", "<=", ">", ">=", "LIKE", "MATCHES", "IN"}
ADD_OPS = {"+", "-"}
MUL_OPS = {"*", "/", "%"}


class Parser:
    def __init__(self, toks, where=""):
        self.t = toks
        self.i = 0
        self.where = where

    # —— 基础 ——
    def peek(self):
        return self.t[self.i]

    def next(self):
        k, v, p = self.t[self.i]
        self.i += 1
        return k, v, p

    def accept_op(self, *ops):
        k, v, _ = self.peek()
        if k == "op" and v in ops:
            self.i += 1
            return v
        return None

    def accept_kw(self, *kws):
        k, v, _ = self.peek()
        if k == "ident" and v in kws:
            self.i += 1
            return v
        return None

    def expect_op(self, op):
        v = self.accept_op(op)
        if v is None:
            k, got, _ = self.peek()
            where = f"（{self.where}）" if self.where else ""
            raise ExprError(f"{where}这里需要 {op!r}，实际是 {got!r}")
        return v

    def expect_kw(self, kw):
        v = self.accept_kw(kw)
        if v is None:
            k, got, _ = self.peek()
            where = f"（{self.where}）" if self.where else ""
            raise ExprError(f"{where}这里需要 {kw}，实际是 {got!r}")
        return v

    # —— 表达式（优先级从低到高）——
    def parse(self):
        e = self.ternary()
        k, v, _ = self.peek()
        if k != "eof":
            where = f"（{self.where}）" if self.where else ""
            raise ExprError(f"{where}表达式末尾有多余内容：{v!r}")
        return e

    def ternary(self):
        c = self.orx()
        if self.accept_op("?"):
            a = self.ternary()
            self.expect_op(":")
            b = self.ternary()
            return Ternary(c, a, b)
        return c

    def orx(self):
        l = self.xorx()
        while True:
            if self.accept_kw("OR"):
                l = Bin("OR", l, self.xorx())
            else:
                return l

    def xorx(self):
        l = self.andx()
        while True:
            if self.accept_kw("XOR"):
                l = Bin("XOR", l, self.andx())
            else:
                return l

    def andx(self):
        l = self.notx()
        while True:
            if self.accept_kw("AND"):
                l = Bin("AND", l, self.notx())
            elif self.accept_op("&&"):
                l = Bin("AND", l, self.notx())
            else:
                return l

    def notx(self):
        if self.accept_kw("NOT"):
            return Un("NOT", self.notx())
        if self.accept_op("!"):
            return Un("NOT", self.notx())
        return self.cmp()

    def cmp(self):
        l = self.addx()
        while True:
            k, v, _ = self.peek()
            op = None
            if k == "op" and v in ("=", "==", "!=", "=,=", "<", "<=", ">", ">="):
                op = v
                self.i += 1
            elif k == "ident" and v in ("LIKE", "MATCHES"):
                op = v
                self.i += 1
            elif k == "ident" and v == "IN":
                self.i += 1
                r = self._inlist()
                l = Bin("IN", l, r)
                continue
            if op is None:
                return l
            r = self.addx()
            l = Bin(op, l, r)

    def _inlist(self):
        self.expect_op("(")
        items = []
        if not self.accept_op(")"):
            while True:
                items.append(self.ternary())
                if self.accept_op(","):
                    continue
                self.expect_op(")")
                break
        return items

    def addx(self):
        l = self.mulx()
        while True:
            k, v, _ = self.peek()
            if k == "op" and v in ADD_OPS:
                self.i += 1
                l = Bin(v, l, self.mulx())
            else:
                return l

    def mulx(self):
        l = self.unary()
        while True:
            k, v, _ = self.peek()
            if k == "op" and v in MUL_OPS:
                self.i += 1
                l = Bin(v, l, self.unary())
            else:
                return l

    def unary(self):
        if self.accept_op("-"):
            return Un("-", self.unary())
        if self.accept_op("+"):
            return self.unary()
        return self.powx()

    def powx(self):
        l = self.atom()
        if self.accept_op("**"):
            return Bin("**", l, self.unary())   # 右结合
        return l

    def atom(self):
        k, v, pos = self.next()
        if k == "num":
            return Lit(float(v) if ("." in v or "e" in v.lower()) else int(v))
        if k == "str":
            return Lit(_unquote_java(v[1:-1]))
        if k == "slashstr":
            return Lit(_unquote_java(v[1:-1]))
        if k == "colref":
            return ColRef(v[1:-1])
        if k == "curcol":
            return ColRef("$$CURRENTCOLUMN$$")
        if k == "ident":
            up = v.upper()
            if up == "TRUE":
                return Lit(True)
            if up == "FALSE":
                return Lit(False)
            if up in ("NULL", "MISSING"):
                return Lit(_NA)
            # 函数调用
            if self.accept_op("("):
                args = []
                if not self.accept_op(")"):
                    while True:
                        args.append(self.ternary())
                        if self.accept_op(","):
                            continue
                        self.expect_op(")")
                        break
                return Call(v, args)
            # 裸列名（兼容 column expressions 里 $x$ 之外直接写列名的情况）
            return ColRef(v)
        if k == "op" and v == "(":
            e = self.ternary()
            self.expect_op(")")
            return e
        where = f"（{self.where}）" if self.where else ""
        if k == "eof":
            raise ExprError(f"{where}表达式没写完——多半是括号或引号没闭合")
        raise ExprError(f"{where}无法解析的内容：{v!r}")


def _unquote_java(s):
    """处理 Java/KNIME 字符串转义：\\" \\\\ \\n \\t 等。"""
    out, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nx = s[i + 1]
            out.append({"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "/": "/", "'": "'"}.get(nx, nx))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


_parse_cache: dict = {}


def parse_expr(text, where=""):
    key = (text, where)
    if key in _parse_cache:
        return _parse_cache[key]
    node = Parser(tokenize(str(text)), where).parse()
    if len(_parse_cache) < 4000:
        _parse_cache[key] = node
    return node


# ────────────────────────── 函数库 ──────────────────────────

def _apply1(a, f):
    """一元：Series → map；标量 → 直接调。缺失值原样透传（KNIME 大多数 manipulator 对 null 返回 null）。"""
    if _is_series(a):
        return a.map(lambda v: _NA if is_missing_scalar(v) else f(v))
    return _NA if is_missing_scalar(a) else f(a)


def _apply2(a, b, f):
    if _is_series(a) and _is_series(b):
        return pd.Series([_NA if (is_missing_scalar(x) or is_missing_scalar(y)) else f(x, y)
                          for x, y in zip(a, b)], index=a.index)
    if _is_series(a):
        return a.map(lambda x: _NA if is_missing_scalar(x) or is_missing_scalar(b) else f(x, b))
    if _is_series(b):
        return b.map(lambda y: _NA if is_missing_scalar(a) or is_missing_scalar(y) else f(a, y))
    if is_missing_scalar(a) or is_missing_scalar(b):
        return _NA
    return f(a, b)


def _rowwise(f):
    """把「标量实现」自动升级成可接受 Series 参数的版本。

    KNIME 支持用列值来控制字符串函数的数值参数，例如
        substr($$CURRENTCOLUMN$$, $Start Position$)
    这类表达式里参数是整列而不是常量，必须逐行取不同的参数求值。
    """
    def wrapper(*args, **kw):
        sers = [a for a in args if _is_series(a)]
        if not sers:
            return f(*args, **kw)
        idx = sers[0].index
        out = []
        for k in range(len(idx)):
            vals = [a.iloc[k] if _is_series(a) else a for a in args]
            try:
                out.append(f(*vals, **kw))
            except E:                      # noqa: F821  (向下兼容：单行失败不炸整列)
                raise
        return pd.Series(out, index=idx)
    wrapper.__name__ = getattr(f, "__name__", "wrapped")
    return wrapper


def _s(v):
    """转成用于字符串处理的 Python str（缺失 → ''）。"""
    if is_missing_scalar(v):
        return ""
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def _ci(s):
    return str(s).upper()


# —— 各函数实现（都接受 Series 或标量）——

def _f_length(a):
    return _apply1(a, lambda v: len(_s(v)))


def _f_upper(a):
    return _apply1(a, lambda v: _s(v).upper())


def _f_lower(a):
    return _apply1(a, lambda v: _s(v).lower())


def _cap_word(w, seps):
    for i, ch in enumerate(w):
        if ch not in seps:
            return w[:i] + w[i].upper() + w[i + 1:].lower()
    return w


def _capitalize(v, chars_present, chars=None):
    """对齐 KNIME：按「分隔符字符集」切词，每个词首字母大写、其余小写。
    默认分隔符为空白；给出 chars 时按 chars 里每个字符切分（分隔符本身保留原样）。"""
    s = _s(v)
    if not s:
        return s
    seps = set(chars) if (chars_present and not is_missing_scalar(chars)) else set(" \t\r\n")
    if not seps:
        # 官方示例 capitalize("processed by KNIME","") = "Processed By Knime"
        # chars 为空串 → 分隔符不算任何字符 → 整串当一个"词"？但官方结果按空白切了词，
        # 说明空字符集时退化为默认空白分隔。
        seps = set(" \t\r\n")
    out, cur = [], []
    for ch in s:
        if ch in seps:
            if cur:
                out.append(_cap_word("".join(cur), seps))
                cur = []
            out.append(ch)
        else:
            cur.append(ch)
    if cur:
        out.append(_cap_word("".join(cur), seps))
    return "".join(out)


def _f_capitalize(a, *rest):
    """capitalize(str[, chars])——给了 chars 就按这些字符当分隔符。"""
    has2 = bool(rest)
    chars = rest[0] if rest else None
    if _is_series(a):
        return a.map(lambda v: _NA if is_missing_scalar(v) else _capitalize(v, has2, chars))
    return _NA if is_missing_scalar(a) else _capitalize(a, has2, chars)


def _f_compare(a, b):
    return _apply2(a, b, lambda x, y: (x > y) - (x < y) if isinstance(x, str) or isinstance(y, str)
                   else (float(x) > float(y)) - (float(x) < float(y)))


def _count_np(hay, needle, ci=False):
    if not needle:
        return 0
    h = _ci(hay) if ci else hay
    nd = _ci(needle) if ci else needle
    cnt, i = 0, 0
    while True:
        j = h.find(nd, i)
        if j < 0:
            return cnt
        cnt += 1
        i = j + len(nd)          # 不重叠计数
    return cnt


def _f_count(a, needle, *rest):
    ci = _mods_ci(rest[0] if rest else None)
    return _apply2(a, needle, lambda x, y: _count_np(_s(x), _s(y), ci))


def _f_countchars(a, chars, *rest):
    ci = _mods_ci(rest[0] if rest else None)
    def one(x, y):
        hs = _ci(_s(x)) if ci else _s(x)
        cs = _ci(_s(y)) if ci else _s(y)
        return sum(1 for ch in hs if ch in set(cs))
    return _apply2(a, chars, one)


def _mods_ci(mods):
    if mods is None or is_missing_scalar(mods):
        return False
    return "case_insensitive" in str(mods).lower()


def _f_indexof(a, needle, *rest):
    start, ci = 0, False
    for r in rest:
        if isinstance(r, (int, float)) and not is_missing_scalar(r):
            start = int(r)
        else:
            ci = ci or _mods_ci(r)
    def one(x, y):
        h, nd = _s(x), _s(y)
        if ci:
            h, nd = _ci(h), _ci(nd)
        if start < 0:
            return -1
        return h.find(nd, start)
    return _apply2(a, needle, one)


def _f_lastindexof(a, needle, *rest):
    start, ci = None, False
    for r in rest:
        if isinstance(r, (int, float)) and not is_missing_scalar(r):
            start = int(r)
        else:
            ci = ci or _mods_ci(r)
    def one(x, y):
        h, nd = _s(x), _s(y)
        if ci:
            h, nd = _ci(h), _ci(nd)
        return h.rfind(nd) if start is None else h.rfind(nd, 0, start + 1)
    return _apply2(a, needle, one)


def _substr_scalar(v, st, en=None, has_end=False):
    if is_missing_scalar(v):
        return _NA
    s = _s(v)
    st = int(st) if not is_missing_scalar(st) else 0
    if st < 0:
        st = max(0, len(s) + st)
    if has_end and en is not None and not is_missing_scalar(en):
        en = int(en)
        if en < 0:
            en = max(0, len(s) + en)
        return s[st:en]
    return s[st:]


def _f_substr(a, start, *rest):
    """substr(str, start[, end])——按实际传入的参数个数决定是否截到 end。"""
    return _rowwise(_substr_scalar)(a, start, (rest[0] if rest else None), bool(rest))


_f_replace = _rowwise(lambda x, y, z: _NA if is_missing_scalar(x) else
                       _s(x).replace(_s(y), "" if is_missing_scalar(z) else _s(z)))


_RX_CACHE = {}


def _regex_replace_scalar(x, p, r):
    if is_missing_scalar(x):
        return _NA
    key = str(p)
    rx = _RX_CACHE.get(key)
    if rx is None:
        try:
            rx = re.compile(key)
        except re.error as e:
            raise ExprError(f"正则写错了：{key!r} —— {e}")
        _RX_CACHE[key] = rx
    return rx.sub("" if is_missing_scalar(r) else _s(r), _s(x))


_f_regex_replace = _rowwise(_regex_replace_scalar)


def _f_regex_matcher(a, pat):
    cache = {}
    def one(x, p):
        key = str(p)
        rx = cache.get(key)
        if rx is None:
            rx = re.compile(key)
            cache[key] = rx
        return bool(rx.search(_s(x)))
    return _apply2(a, pat, one)


def _replacechars_scalar(x, c, rep=""):
    """replaceChars(str, chars[, replacement])：把 chars 里的每个字符替换为 replacement。"""
    if is_missing_scalar(x):
        return _NA
    out = _s(x)
    for ch in _s(c):
        out = out.replace(ch, _s(rep))
    return out


_f_replacechars = _rowwise(_replacechars_scalar)


_f_removechars = _rowwise(lambda x, c: _NA if is_missing_scalar(x)
                          else "".join(ch for ch in _s(x) if ch not in set(_s(c))))


def _f_strip(a, *rest):
    has2 = bool(rest)
    chars = rest[0] if rest else None

    def one(v, c):
        s = _s(v)
        if has2 and not is_missing_scalar(c):
            return s.strip(_s(c))
        return s.strip()
    if _is_series(a):
        return pd.Series([_NA if is_missing_scalar(v) else one(v, chars) for v in a], index=a.index)
    return _NA if is_missing_scalar(a) else one(a, chars)


def _f_reverse(a):
    return _apply1(a, lambda v: _s(v)[::-1])


def _pad_scalar(v, l, c, left=True):
    if is_missing_scalar(v):
        return _NA
    s = _s(v)
    n = int(l) if not is_missing_scalar(l) else len(s)
    c = _s(c) or " "
    if len(s) >= n:
        return s
    fill = (c * (n + 1))[: n - len(s)]
    return fill + s if left else s + fill


def _abbrev_scalar(v, w):
    if is_missing_scalar(v):
        return _NA
    s = _s(v)
    w = int(w) if not is_missing_scalar(w) else len(s)
    if w < 4 or len(s) <= w:
        return s
    return s[: w - 1] + "…"


def _f_join(*args):
    sers = [i for i, a in enumerate(args) if _is_series(a)]
    if not sers:
        return "".join(_s(a) for a in args)
    idx = args[sers[0]].index
    out = []
    for k in range(len(idx)):
        out.append("".join(_s(a.iloc[k]) if _is_series(a) else _s(a) for a in args))
    return pd.Series(out, index=idx)


def _f_split(a, sep):
    return _apply2(a, sep, lambda x, y: _s(x).split(_s(y)) if _s(y) else list(_s(x)))


def _f_size(a):
    if _is_series(a):
        return a.map(lambda v: len(v) if isinstance(v, (list, tuple, str)) else (0 if is_missing_scalar(v) else 1))
    if isinstance(a, (list, tuple, str)):
        return len(a)
    return 0 if is_missing_scalar(a) else 1


def _num(v):
    if is_missing_scalar(v):
        return _NA
    try:
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else float(str(v).strip())
    except (TypeError, ValueError):
        return _NA


def _f_to_int(a):
    def one(v):
        n = _num(v)
        return _NA if is_missing_scalar(n) else int(n)
    return _apply1(a, one)


def _f_to_double(a):
    return _apply1(a, lambda v: _num(v))


def _f_to_bool(a):
    def one(v):
        s = _s(v).strip().lower()
        if s in ("true", "1", "yes", "y", "是"):
            return True
        if s in ("false", "0", "no", "n", "否", ""):
            return False
        return _NA
    return _apply1(a, one)


def _f_to_null(a):
    def one(v):
        return _NA if _s(v) == "" else v
    if _is_series(a):
        return a.map(one)
    return one(a)


def _f_to_string(a):
    return _apply1(a, lambda v: _s(v))


def _f_md5(a):
    return _apply1(a, lambda v: hashlib.md5(_s(v).encode("utf-8")).hexdigest())


def _f_url_encode(a):
    return _apply1(a, lambda v: _url_quote(_s(v), safe=""))


def _f_url_decode(a):
    return _apply1(a, lambda v: _url_unquote(_s(v)))


def _f_xml_encode(a):
    return _apply1(a, lambda v: (_s(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                                 .replace('"', "&quot;").replace("'", "&apos;")))


def _f_hex_encode(a):
    return _apply1(a, lambda v: _s(v).encode("utf-8").hex())


def _f_hex_decode(a):
    def one(v):
        try:
            return bytes.fromhex(_s(v)).decode("utf-8", "replace")
        except ValueError:
            return _NA
    return _apply1(a, one)


def _f_is_missing(a):
    if _is_series(a):
        return a.map(is_missing_scalar)
    return is_missing_scalar(a)


def _f_is_nan(a):
    def one(v):
        return isinstance(v, float) and math.isnan(v)
    if _is_series(a):
        return a.map(one)
    return one(a)


def _f_and(*args):
    out = _truthy(args[0])
    for a in args[1:]:
        out = out & _truthy(a) if _is_series(out) or _is_series(a) else (out and _truthy(a))
    return out


def _f_or(*args):
    out = _truthy(args[0])
    for a in args[1:]:
        out = out | _truthy(a) if _is_series(out) or _is_series(a) else (out or _truthy(a))
    return out


def _f_not(a):
    if _is_series(a):
        return ~_truthy(a)
    return not _truthy(a)


def _f_xor(*args):
    out = _truthy(args[0])
    for a in args[1:]:
        t = _truthy(a)
        out = out ^ t if _is_series(out) or _is_series(t) else (out != t)
    return out


def _f_if(c, a, b):
    if _is_series(c):
        cc = _truthy(c)
        if _is_series(a) and _is_series(b):
            return a.where(cc, b)
        if _is_series(a):
            return a.where(cc, b)
        if _is_series(b):
            return b.where(~cc, a)
        return pd.Series([a if t else b for t in cc], index=c.index)
    return a if _truthy(c) else b


def _f_between(x, lo, hi):
    ge = Bin(">=", Lit(None), Lit(None))  # 占位，真正比较走下面
    if _is_series(x):
        return (x >= lo) & (x <= hi)
    return (x >= lo) and (x <= hi)


def _f_round(x, dec=0):
    if _is_series(x):
        return x.round(int(dec) if not is_missing_scalar(dec) else 0)
    return round(x, int(dec) if not is_missing_scalar(dec) else 0)


def _f_abs(x):
    return abs(x) if not _is_series(x) else x.abs()


FUNCS = {
    # 大小写
    "capitalize": _f_capitalize, "uppercase": _f_upper, "lowercase": _f_lower,
    "touppercase": _f_upper, "tolowercase": _f_lower,
    # 替换 / 删除
    "replace": _f_replace, "regexreplace": _f_regex_replace, "regexmatcher": _f_regex_matcher,
    "replacechars": _f_replacechars, "removechars": _f_removechars, "strip": _f_strip,
    # 查找 / 统计
    "indexof": _f_indexof, "lastindexof": _f_lastindexof, "count": _f_count, "countchars": _f_countchars,
    "compare": _f_compare, "length": _f_length, "matches": _f_regex_matcher,
    # 截取 / 变换
    "substr": _f_substr, "substring": _f_substr, "reverse": _f_reverse,
    "padleft": lambda a, l, c=" ": _rowwise(lambda x, y, z: _pad_scalar(x, y, z, True))(a, l, c),
    "padright": lambda a, l, c=" ": _rowwise(lambda x, y, z: _pad_scalar(x, y, z, False))(a, l, c),
    "abbreviate": _rowwise(_abbrev_scalar),
    # 拼接 / 切分
    "join": _f_join, "concat": _f_join, "split": _f_split, "size": _f_size,
    # 类型转换
    "toint": _f_to_int, "tolong": _f_to_int, "todouble": _f_to_double, "toboolean": _f_to_bool,
    "tonull": _f_to_null, "tostring": _f_to_string, "string": _f_to_string, "number": _f_to_double,
    # 编码
    "md5": _f_md5, "urlencode": _f_url_encode, "urldecode": _f_url_decode,
    "xmlencode": _f_xml_encode, "hexencode": _f_hex_encode, "hexdecode": _f_hex_decode,
    # 缺失
    "ismissing": _f_is_missing, "notmissing": lambda a: ~_f_is_missing(a) if _is_series(a) else (not _f_is_missing(a)),
    "isnan": _f_is_nan,
    # 逻辑
    "and": _f_and, "or": _f_or, "not": _f_not, "xor": _f_xor,
    "if": _f_if, "ifelse": _f_if, "between": _f_between,
    # 数学
    "round": _f_round, "abs": _f_abs,
    "ceil": lambda a: np.ceil(a), "floor": lambda a: np.floor(a),
    "sqrt": lambda a: np.sqrt(a), "exp": lambda a: np.exp(a), "ln": lambda a: np.log(a),
    "log": lambda a: np.log(a), "log10": lambda a: np.log10(a),
    "min": lambda *a: pd.concat(a, axis=1).min(axis=1) if any(_is_series(x) for x in a) else min(a),
    "max": lambda *a: pd.concat(a, axis=1).max(axis=1) if any(_is_series(x) for x in a) else max(a),
    "pow": lambda a, b: (a ** b),
}

# 函数说明（前端面板展示，对齐 KNIME「选中函数看说明」）
FUNC_DOC = {
    "capitalize": "capitalize(str[, chars])：按分隔符（默认空白，或 chars 里的字符）切词后每个词首字母大写、其余小写",
    "upperCase": "upperCase(str)：全部转大写",
    "lowerCase": "lowerCase(str)：全部转小写",
    "compare": "compare(str1, str2)：字典序比较，返回 <0 / 0 / >0",
    "count": "count(str, toCount[, modifiers])：子串出现次数（不重叠）；modifiers 可用 CASE_INSENSITIVE",
    "countChars": "countChars(str, chars[, modifiers])：给定字符集合里各字符出现的总次数",
    "indexOf": "indexOf(str, toSearch[, start][, modifiers])：首次出现位置（0 起，找不到 -1）",
    "lastIndexOf": "lastIndexOf(str, toSearch[, start][, modifiers])：末次出现位置",
    "length": "length(str)：字符数",
    "substr": "substr(str, start[, end])：按下标截取（0 起，支持负数从末尾算）",
    "strip": "strip(str[, chars])：去首尾空白，或去首尾指定字符集",
    "replace": "replace(str, old, new)：把 old 全部替换为 new",
    "regexReplace": "regexReplace(str, 正则, 替换)：按正则替换（可一次替换多个模式，用 | 连接）",
    "regexMatcher": "regexMatcher(str, 正则)：正则是否命中（返回 true/false）",
    "replaceChars": "replaceChars(str, chars[, replacement])：把 chars 里每个字符替换为 replacement",
    "removeChars": "removeChars(str, chars)：删掉 chars 里的所有字符",
    "reverse": "reverse(str)：反转字符串",
    "padLeft": "padLeft(str, len[, char])：左侧补足到指定长度",
    "padRight": "padRight(str, len[, char])：右侧补足到指定长度",
    "abbreviate": "abbreviate(str, width)：超长截断并加省略号",
    "split": "split(str, sep)：按分隔符切分成集合（配合 join/size 使用）",
    "join": "join(a, b, ...)：把多个字符串拼起来",
    "size": "size(集合)：元素个数",
    "toInt": "toInt(str)：转整数（转不了给缺失值）",
    "toDouble": "toDouble(str)：转小数",
    "toBoolean": "toBoolean(str)：转布尔（true/1/yes…）",
    "toString": "toString(v)：转字符串",
    "toNull": "toNull(str)：空串转成缺失值（Multi Column 示例常用）",
    "md5": "md5(str)：MD5 摘要（hex）",
    "urlEncode": "urlEncode(str)：URL 百分号编码",
    "urlDecode": "urlDecode(str)：URL 解码",
    "xmlEncode": "xmlEncode(str)：XML 特殊字符转义",
    "isMissing": "isMissing(v)：是否缺失",
    "notMissing": "notMissing(v)：是否非缺失",
    "isNaN": "isNaN(v)：是否为 NaN",
    "and": "and(条件1, 条件2, …)：全部为真（也可直接写 AND）",
    "or": "or(条件1, 条件2, …)：任一为真（也可直接写 OR）",
    "not": "not(条件)：取反（也可直接写 NOT）",
    "xor": "xor(a, b)：异或",
    "if": "if(条件, 真值, 假值)：三目（也可直接写 条件 ? 真值 : 假值）",
    "between": "between(x, 下界, 上界)：是否落在闭区间内",
    "round": "round(x[, 小数位])：四舍五入",
    "abs": "abs(x)：绝对值",
    "ceil": "ceil(x)：向上取整",
    "floor": "floor(x)：向下取整",
    "sqrt": "sqrt(x)：平方根",
    "min": "min(a, b, …)：取最小",
    "max": "max(a, b, …)：取最大",
}


# ────────────────────────── 求值 ──────────────────────────

class Ctx:
    """求值上下文：df + 当前列（Multi Column）+ 行辅助列。"""

    def __init__(self, df, current_col=None):
        self.df = df
        self.current_col = current_col
        self.n = len(df)
        self._rowid = None
        self._rowidx = None
        self._rowcount = None

    def col(self, name):
        if name == "$$CURRENTCOLUMN$$" or name.upper() == "CURRENTCOLUMN":
            if self.current_col is None:
                raise ExprError("表达式里用了 $$CURRENTCOLUMN$$，但没有选中任何列")
            name = self.current_col
        up = str(name).upper()
        if up == "ROWID":
            if self._rowid is None:
                self._rowid = pd.Series([f"Row{i}" for i in range(self.n)], index=self.df.index)
            return self._rowid
        if up == "ROWINDEX":
            if self._rowidx is None:
                self._rowidx = pd.Series(range(self.n), index=self.df.index)
            return self._rowidx
        if up == "ROWCOUNT":
            if self._rowcount is None:
                self._rowcount = pd.Series([self.n] * self.n, index=self.df.index)
            return self._rowcount
        if name not in self.df.columns:
            # 数值下标
            try:
                i = int(name)
                if 0 <= i < len(self.df.columns):
                    return self.df.iloc[:, i]
            except (TypeError, ValueError):
                pass
            raise ExprError(f"表达式引用了不存在的列：${name}$")
        return self.df[name]


def _arith(op, l, r):
    """算术运算。`+` 对字符串是拼接（与 KNIME/JS 一致）；其余运算遇字符串给人话报错。"""
    if op == "+":
        try:
            return l + r
        except TypeError as e:
            raise ExprError(f"加法失败（两边类型不能相加）：{e}")
    if isinstance(l, str) or isinstance(r, str):
        raise ExprError(f"运算 {op} 不能用于字符串（字符串只能用 + 拼接）")
    try:
        if op == "-":
            return l - r
        if op == "*":
            return l * r
        if op == "/":
            return l / r
        if op == "%":
            return l % r
        return l ** r
    except TypeError as e:
        raise ExprError(f"运算 {op} 失败：{e}")


def _like_to_regex(pat):
    """KNIME LIKE：* = 任意多个字符，? = 任意单个字符（整串匹配）。"""
    out, i, n = [], 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            out.append(".*")
        elif c == "?":
            out.append(".")
        elif c == "%":
            out.append(".*")
        elif c == "_":
            out.append(".")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("(?s)^" + "".join(out) + "$")


# ────────────────────────── 多语句脚本（Column Expressions 用） ──────────────────────────

def split_statements(script):
    """把脚本按「顶层换行 / 分号」切成语句。
    括号内、字符串内、注释里的换行与分号不算分隔。返回 [(语句文本, 行号)]。"""
    stmts, buf, ln = [], [], 1
    depth = 0
    i, n = 0, len(script)
    in_str = None
    while i < n:
        c = script[i]
        if in_str:
            buf.append(c)
            if c == "\\" and i + 1 < n:
                buf.append(script[i + 1])
                i += 2
                continue
            if c == in_str:
                in_str = None
            i += 1
            continue
        if c in "\"'":
            in_str = c
            buf.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and script[i + 1] == "/":
            j = script.find("\n", i)
            i = n if j < 0 else j
            continue
        if c in "([":
            depth += 1
        elif c in ")]":
            depth = max(0, depth - 1)
        if depth == 0 and c in "\n;":
            s = "".join(buf).strip()
            if s:
                stmts.append((s, ln))
            buf = []
            ln += script.count("\n", 0, i + 1) - script.count("\n", 0, i)
            ln = ln if c == ";" else ln + 1
            i += 1
            continue
        buf.append(c)
        i += 1
    s = "".join(buf).strip()
    if s:
        stmts.append((s, ln))
    return stmts


_ASSIGN_RE = re.compile(r"^([A-Za-z_\u4e00-\u9fa5][A-Za-z0-9_\u4e00-\u9fa5]*)\s*=(?!=)\s*(.+)$", re.S)


def run_script(script, ctx):
    """执行 Column Expressions 的一条脚本；支持 `变量 = 表达式`，返回最后一条语句的值。

    与 KNIME 一致：变量可在后续语句复用；变量名不得与函数名冲突（冲突时报人话错误）。
    """
    last = _NA
    vars_ = {}
    for text, ln in split_statements(script):
        m = _ASSIGN_RE.match(text)
        if m and str(m.group(1)).lower() in FUNCS:
            raise ExprError(f"第 {ln} 行：变量名 {m.group(1)} 与内置函数重名，请换一个名字")
        if m:
            name, rhs = m.group(1), m.group(2)
            node = parse_expr(rhs, f"第 {ln} 行")
            if vars_:
                node = _substitute_vars(node, vars_)
            vars_[name] = evaluate(node, ctx, vars_)      # 变量可在后续语句复用
            last = vars_[name]
            continue
        node = parse_expr(text, f"第 {ln} 行")
        if vars_:
            node = _substitute_vars(node, vars_)
        last = evaluate(node, ctx, vars_)
    return last


class VarRef(Node):
    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name


def _substitute_vars(node, vars_):
    """把「裸标识符」节点替换成已赋值的变量（变量优先于列名，与 KNIME 一致）。"""
    if isinstance(node, ColRef):
        if node.name in vars_:
            return VarRef(node.name)
        return node
    if isinstance(node, (Lit, VarRef)):
        return node
    if isinstance(node, Call):
        return Call(node.fn, [_substitute_vars(a, vars_) for a in node.args])
    if isinstance(node, Bin):
        return Bin(node.op, _substitute_vars(node.l, vars_), _substitute_vars(node.r, vars_))
    if isinstance(node, Un):
        return Un(node.op, _substitute_vars(node.x, vars_))
    if isinstance(node, Ternary):
        return Ternary(_substitute_vars(node.c, vars_), _substitute_vars(node.a, vars_), _substitute_vars(node.b, vars_))
    return node


def evaluate(node, ctx, vars_=None):            # noqa: F811
    if isinstance(node, VarRef):
        if not vars_ or node.name not in vars_:
            raise ExprError(f"变量 {node.name} 还没赋值就被用了")
        return vars_[node.name]
    if isinstance(node, ColRef) and vars_ and node.name in vars_:
        return vars_[node.name]
    if isinstance(node, Lit):
        return node.v
    if isinstance(node, ColRef):
        return ctx.col(node.name)
    if isinstance(node, Call):
        fname = str(node.fn).lower()
        # KNIME 的列/变量访问函数（不是普通函数，需要 ctx 与 vars_）
        if fname == "column":
            if not node.args:
                raise ExprError("column() 需要参数：写列名 column(\"列名\") 或列序号 column(0)")
            a = node.args[0]
            if isinstance(a, Lit):
                return ctx.col(str(a.v))
            if isinstance(a, ColRef):
                return ctx.col(a.name)
            raise ExprError("column() 的参数要写列名（加引号）或列序号")
        if fname in ("variable", "flowvariable", "flow_variable"):
            raise ExprError("本项目没有 KNIME 的「流变量」：需要的值请直接写进表达式，或在「配置中心」里维护常量后再引用列")
        if fname == "currentcolumn":
            return ctx.col("$$CURRENTCOLUMN$$")
        fn = FUNCS.get(fname)
        if fn is None:
            raise ExprError(f"不认识的函数：{node.fn}()（可从函数清单里挑）")
        args = [evaluate(a, ctx, vars_) for a in node.args]
        try:
            return fn(*args)
        except ExprError:
            raise
        except TypeError as e:
            raise ExprError(f"函数 {node.fn}() 的参数个数/类型不对：{e}")
        except Exception as e:                                    # noqa: BLE001
            raise ExprError(f"函数 {node.fn}() 计算失败：{type(e).__name__}: {e}")
    if isinstance(node, Un):
        x = evaluate(node.x, ctx, vars_)
        return -x if node.op == "-" else _f_not(x)
    if isinstance(node, Ternary):
        return _f_if(evaluate(node.c, ctx, vars_), evaluate(node.a, ctx, vars_), evaluate(node.b, ctx, vars_))
    if isinstance(node, Bin):
        op = node.op
        if op in ("AND", "OR", "XOR"):
            l = evaluate(node.l, ctx, vars_)
            r = evaluate(node.r, ctx, vars_)
            return {"AND": _f_and, "OR": _f_or, "XOR": _f_xor}[op](l, r)
        if op == "IN":
            l = evaluate(node.l, ctx, vars_)
            vals = [evaluate(x, ctx, vars_) for x in node.r]
            return l.isin(vals).fillna(False) if _is_series(l) else (l in vals)
        l = evaluate(node.l, ctx, vars_)
        r = evaluate(node.r, ctx, vars_)
        if op in ("+", "-", "*", "/", "%", "**"):
            return _arith(op, l, r)
        if op == "LIKE":
            return _apply2(l, r, lambda a, b: (not is_missing_scalar(a)) and (not is_missing_scalar(b))
                           and bool(_like_to_regex(_s(b)).match(_s(a))))
        if op == "MATCHES":
            return _apply2(l, r, lambda a, b: (not is_missing_scalar(a)) and (not is_missing_scalar(b))
                           and bool(re.match("(?s)^(?:" + _s(b) + ")$", _s(a))))
        if op in ("=", "=="):
            if _is_series(l) or _is_series(r):
                res = (l == r)
                return res.fillna(False).astype(bool) if _is_series(res) else bool(res)
            return (not is_missing_scalar(l)) and (not is_missing_scalar(r)) and l == r
        if op == "=,=":
            lser = l if _is_series(l) else pd.Series([l] * ctx.n, index=ctx.df.index)
            rser = r if _is_series(r) else pd.Series([r] * ctx.n, index=ctx.df.index)
            return ((lser == rser) | (lser.isna() & rser.isna())).fillna(False).astype(bool)
        if op == "!=":
            lser = l if _is_series(l) else pd.Series([l] * ctx.n, index=ctx.df.index)
            rser = r if _is_series(r) else pd.Series([r] * ctx.n, index=ctx.df.index)
            return lser.ne(rser).fillna(False).astype(bool)
        if _is_series(l) or _is_series(r):
            lser = l if _is_series(l) else pd.Series([l] * ctx.n, index=ctx.df.index)
            rser = r if _is_series(r) else pd.Series([r] * ctx.n, index=ctx.df.index)
            try:
                res = {"<": lser < rser, "<=": lser <= rser, ">": lser > rser, ">=": lser >= rser}[op]
            except TypeError as e:
                raise ExprError(f"比较失败（两边类型不可比）：{e}")
            return res.fillna(False).astype(bool)
        if is_missing_scalar(l) or is_missing_scalar(r):
            return False
        return {"<": l < r, "<=": l <= r, ">": l > r, ">=": l >= r}[op]
    raise ExprError("表达式结构无法求值（可能是写法不被支持）")


# ────────────────────────── 统一入口 ──────────────────────────

def eval_text(text, ctx, where=""):
    """解析并求值单条表达式（Rule Engine / String Manipulation 共用入口）。"""
    return evaluate(parse_expr(text, where), ctx)


def as_column(value, ctx):
    """把求值结果整理成「与输入表等长的列」：标量自动广播到每一行（KNIME 未引用列时的行为）。"""
    if _is_series(value):
        return value.reindex(ctx.df.index) if not value.index.equals(ctx.df.index) else value
    if isinstance(value, (list, tuple)):
        return pd.Series(list(value), index=ctx.df.index)
    return pd.Series([value] * ctx.n, index=ctx.df.index)


def collect_colrefs(node, out=None):
    """收集表达式里引用到的列名（用于「未勾选 Insert Missing As Null 时，输入缺失则不求值」）。"""
    if out is None:
        out = set()
    if isinstance(node, ColRef):
        out.add(node.name)
    elif isinstance(node, Call):
        for a in node.args:
            collect_colrefs(a, out)
    elif isinstance(node, Bin):
        collect_colrefs(node.l, out)
        collect_colrefs(node.r, out)
    elif isinstance(node, Un):
        collect_colrefs(node.x, out)
    elif isinstance(node, Ternary):
        collect_colrefs(node.c, out)
        collect_colrefs(node.a, out)
        collect_colrefs(node.b, out)
    return out


def missing_mask(expr_text, ctx):
    """表达式引用列里「任一为空」的行掩码（KNIME：未勾 Insert Missing As Null 时这些行直接输出缺失）。"""
    node = parse_expr(expr_text)
    cols = [c for c in collect_colrefs(node) if c in ctx.df.columns]
    if not cols:
        return pd.Series(False, index=ctx.df.index)
    m = pd.Series(False, index=ctx.df.index)
    for c in cols:
        m = m | ctx.df[c].isna()
    return m


# ────────────────────────── 常用示例（IT-278：配置面板「点了哪个函数、怎么配、什么效果」） ──────────────────────────
# 点击函数名插入的「可运行示例片段」——与 FUNCS 一一对应（没有的函数回落 fn( 形式）
FUNC_EX = {
    "capitalize": 'capitalize($客户名称$)',
    "upperCase": 'upperCase($配置类别$)',
    "lowerCase": 'lowerCase($配置类别$)',
    "compare": 'compare($配置类别$, "政企")',
    "count": 'count($客户名称$, "科技")',
    "countChars": 'countChars($客户名称$, "市")',
    "indexOf": 'indexOf($客户名称$, "科技")',
    "lastIndexOf": 'lastIndexOf($客户名称$, "-")',
    "length": 'length($客户名称$)',
    "substr": 'substr($配置键$, 0, 2)',
    "strip": 'strip($客户名称$)',
    "replace": 'replace($客户名称$, "有限公司", "")',
    "replaceChars": 'replaceChars($客户名称$, "*", "")',
    "removeChars": 'removeChars($客户名称$, "（）()")',
    "reverse": 'reverse($配置键$)',
    "join": 'join($客户名称$, "-", $配置键$)',
    "split": 'split($配置键$, "-")',
    "regexReplace": 'regexReplace($客户名称$, "[0-9]+", "N")',
    "regexMatcher": 'regexMatcher($客户名称$, "^北京.*")',
    "between": 'between($收入$, 1000, 10000)',
    "padLeft": 'padLeft($配置键$, 6, "0")',
    "padRight": 'padRight($配置键$, 6, " ")',
    "abbreviate": 'abbreviate($客户名称$, 8)',
    "toNull": 'toNull($备注$)',
    "md5": 'md5($客户名称$)',
    "isMissing": 'isMissing($备注$)',
    "notMissing": 'notMissing($备注$)',
    "toInt": 'toInt($收入$)',
    "urlEncode": 'urlEncode($客户名称$)',
    "urlDecode": 'urlDecode($配置键$)',
    "abs": 'abs($成本$)',
    "round": 'round($收入$ / 10000, 1)',
    "floor": 'floor($收入$ / 1000)',
    "ceil": 'ceil($收入$ / 1000)',
    "sqrt": 'sqrt($收入$)',
    "log": 'log($收入$)',
    "min": 'min($收入$, $成本$)',
    "max": 'max($收入$, $成本$)',
    "if": 'if($收入$ > 10000, "大客户", "普通")',
    "isNaN": 'isNaN($收入$)',
    "toBoolean": 'toBoolean($配置类别$)',
    "toDouble": 'toDouble($收入$)',
    "and": 'and($收入$ > 1000, $成本$ < 100)',
    "or": 'or($配置类别$ = "政企", $收入$ > 10000)',
    "xor": 'xor($配置类别$ = "政企", $收入$ > 10000)',
    "not": 'not($收入$ > 10000)',
    "size": 'size($配置键$)',
    "toString": 'toString($收入$)',
}

# 面板底部「常用示例」（IT-282 扩充版）：{ 节点type: [[场景组, 整条表达式, 效果说明], ...] }
# 点一下整条插入；按场景分组展示。所有条目必须能用引擎跑通（scripts/验证脚本逐条核验）。
RECIPE = {
    "rule_engine": [
        ["分层", '$收入$ > 10000 => "重点客户"', "收入超 1 万的行标记为「重点客户」，其余行不命中（留空）"],
        ["分层", '$收入$ > 10000 => "A档"\n$收入$ > 5000 => "B档"\nTRUE => "C档"', "多档分层：从上到下第一条命中的生效；TRUE 是兜底行"],
        ["分层", '$收入$ / $成本$ > 2 => "高毛利"\nTRUE => "一般"', "条件里可以做算术：收入÷成本 > 2 判为高毛利"],
        ["判断", '$行业$ = "政企" => "政企客户"', "等于判断：行业是「政企」就标记"],
        ["判断", '$行业$ IN ("政企", "校园") => "重点行业"', "属于集合之一即命中（IN 列表）"],
        ["判断", '$客户名称$ LIKE "北京*" => "北京客户"', "通配匹配：* 任意多个字符、? 单个字符"],
        ["判断", '$合同编号$ MATCHES "^HT[0-9]+$" => "编号合规"', "正则匹配：以 HT 开头 +纯数字 才命中"],
        ["判断", 'isMissing($备注$) => "待补录"', "备注缺失（空值）的行标记「待补录」"],
        ["判断", '$收入$ > 8000 AND $成本$ < 100 => "优质"', "两个条件同时满足才命中（AND）"],
        ["判断", '$行业$ = "政企" OR $收入$ > 15000 => "优先跟进"', "任一条件满足即命中（OR）"],
        ["标记", '$收入$ > 8000 => $客户名称$', "结果可以直接引用另一列：命中时把客户名称填进结果列"],
        ["标记", 'TRUE => "常规客户"', "兜底规则：前面都没命中的行全部归到这里"],
        ["清洗", 'NOT ($客户名称$ LIKE "*测试*") => "正式"', "名称里不含「测试」的行标记为正式（NOT 取反）"],
        ["清洗", '$客户名称$ = "甲科技" => "样品数据"', "精确匹配单值，命中即标记（测试数据排查常用）"],
    ],
    "string_manipulation": [
        ["清洗", 'strip($客户名称$)', "去掉首尾空格（清洗最常用）"],
        ["清洗", 'replace($客户名称$, "有限公司", "")', "把「有限公司」全部删掉"],
        ["清洗", 'regexReplace($合同编号$, "[^A-Za-z0-9]", "")', "正则替换：只保留字母和数字"],
        ["清洗", 'removeChars($客户名称$, "（）()")', "删掉指定的字符（这里是括号）"],
        ["清洗", 'replaceChars($客户名称$, "*", "·")', "逐字符替换：星号换成间隔号"],
        ["提取", 'substr($合同编号$, 0, 2)', "取前 2 位（下标从 0 起，同 Excel LEFT）"],
        ["提取", 'substr($合同编号$, length($合同编号$) - 4, 4)', "取后 4 位（length 算总长再往前数）"],
        ["提取", 'size(split($合同编号$, "-"))', "按「-」拆开看有几段（返回段数）"],
        ["拼接", 'join($客户名称$, "-", $行业$)', "两列用「-」拼起来"],
        ["拼接", 'join($客户名称$, "（", $行业$, "）")', "多段拼接：客户名称（行业）"],
        ["拼接", 'join($客户名称$, "-", toString($收入$))', "文本和数字拼在一起（toString 先转文本）"],
        ["转换", 'upperCase($行业$)', "整列转大写"],
        ["转换", 'lowerCase($行业$)', "整列转小写"],
        ["转换", 'padLeft($合同编号$, 8, "0")', "不足 8 位在左边补 0（编号规整常用）"],
        ["转换", 'toString($收入$)', "数字转文本（拼字符串前先转）"],
        ["判断", 'if($收入$ > 10000, "高", "低")', "条件取值：条件成立取第 2 参，否则第 3 参"],
        ["脱敏", 'join(substr($联系电话$, 0, 3), "****", substr($联系电话$, 7, 4))', "手机号脱敏：保留前 3 后 4，中间打星"],
        ["脱敏", 'regexReplace($联系电话$, "\\d{4}$", "****")', "正则脱敏：末尾 4 位替换成星号"],
    ],
    "string_multi": [
        ["清洗", 'strip($$CURRENTCOLUMN$$)', "勾选的每一列都去首尾空格"],
        ["清洗", 'replace($$CURRENTCOLUMN$$, "-", "_")', "勾选的每一列把「-」换成「_」"],
        ["清洗", 'removeChars($$CURRENTCOLUMN$$, "（）()")', "勾选的每一列删掉括号"],
        ["转换", 'upperCase($$CURRENTCOLUMN$$)', "勾选的每一列转大写"],
        ["转换", 'lowerCase($$CURRENTCOLUMN$$)', "勾选的每一列转小写"],
        ["提取", 'substr($$CURRENTCOLUMN$$, 0, 6)', "勾选的每一列都取前 6 位"],
        ["规整", 'padLeft($$CURRENTCOLUMN$$, 6, "0")', "勾选的每一列不足 6 位左边补 0"],
        ["说明", '$$CURRENTCOLUMN$$', "占位符：执行时会逐个替换成勾选的列名；勾「替换选中输入列」= 直接覆盖原列不新增"],
    ],
    "column_expressions": [
        ["计算", 'column("收入") - column("成本")', "两列相减 → 毛利"],
        ["计算", 'column("收入") / column("成本")', "两列相除 → 毛利率倍数"],
        ["计算", 'round(column("收入") / column("成本"), 2)', "相除后保留 2 位小数"],
        ["计算", 'column("收入") / 10000', "换算成万元"],
        ["计算", 'a = column("收入")\na * 1.13', "先定义变量 a = 收入列，输出 = a × 1.13（含税）"],
        ["计算", 'max(column("收入"), column("成本"))', "取两列的较大值"],
        ["计算", 'abs(column("收入") - column("成本"))', "差值的绝对值"],
        ["分层", 'if(column("收入") > 10000, "A档", if(column("收入") > 5000, "B档", "C档"))', "三档分层：if 里再套 if"],
        ["分层", 'if(between(column("收入"), 5000, 10000), "中档", "非中档")', "区间判断：between 含头含尾"],
        ["分层", 'x = column("收入") * 0.1\nif(x > 1000, "高提成", "普通提成")', "中间变量 + 条件判断"],
        ["条件", 'and(column("收入") > 5000, column("成本") < 100)', "两条件同时成立 → TRUE/FALSE"],
        ["条件", 'or(column("行业") = "政企", column("收入") > 15000)', "任一条件成立 → TRUE/FALSE"],
        ["条件", 'not(isMissing(column("备注")))', "没有缺备注 → TRUE（数据检查用）"],
        ["判空", 'if(isMissing(column("备注")), "（无备注）", column("备注"))', "备注为空时填「（无备注）」"],
        ["拼接", 'join(column("客户名称"), "-", column("行业"))', "两列拼接（同字符串表达式的 join）"],
    ],
}
