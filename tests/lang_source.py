"""从 nexus/ 的 Python 源码里列出全部中文句式（T-152），给 tests/test_lang.py 用。只解析源码，不运行。

一条句式是一句完整的话，变量写成 {0}、{1}，和 en.json 的键一样。f"…"、相加、「甲 if 条件 else 乙」、「甲 or 乙」、模块顶层的
文字常量和 文字表[写死的键] 都展开成最后显示的样子；「变量 += 文字」写成 {0}文字；文档字符串不算。
只用标点把变量连起来的（例如 {0}：{1}）也列出来：两段分别有英文，合起来不一定认得对。"""

from __future__ import annotations

import ast
import itertools
import math
import re
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1] / "nexus"
WORD = re.compile(r"[\u4e00-\u9fff]")
MARK = re.compile(r"[\u3000-\u303f\uff00-\uffef]")  # 中文标点
HOLE = "\0"  # 展开时变量的占位
MOST = 48  # 一处最多展开成几种，再多就把里面的条件当成变量


class Found(NamedTuple):
    file: str  # 例如 auto/quota.py
    top: str  # 在哪个函数里（类.方法），不在函数里的是常量名
    line: int
    text: str


def _names(target: ast.expr) -> list[str]:
    return [target.id] if isinstance(target, ast.Name) else [n for t in target.elts for n in _names(t)] if isinstance(target, ast.Tuple) else []


def constants(tree: ast.Module) -> dict[str, ast.expr]:
    """模块顶层的 名字 = 值；A, B = 甲, 乙 也拆开，C = A, B = 甲, 乙 里每个等号左边都算。"""
    out = {}
    for node in tree.body:
        for target in node.targets if isinstance(node, ast.Assign) else ():
            value = node.value
            if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple) and len(target.elts) == len(value.elts):
                out.update({t.id: v for t, v in zip(target.elts, value.elts) if isinstance(t, ast.Name)})
            elif isinstance(target, ast.Name):
                out[target.id] = value
    return out


class Reader:
    def __init__(self, root: Path = ROOT):
        self.trees = {p.relative_to(root).as_posix(): ast.parse(p.read_text(encoding="utf-8")) for p in sorted(root.rglob("*.py"))}
        self.consts = {file: constants(tree) for file, tree in self.trees.items()}
        self.modules = {Path(file).stem: file for file in self.trees if not file.endswith("__init__.py")}

    def constant(self, file: str, node: ast.expr, kinds=(ast.Constant, ast.JoinedStr, ast.BinOp)) -> tuple[str, ast.expr] | None:
        """名字指的是哪个文件里的哪个常量：本模块的 NAME，或者别的模块的 模块.NAME。"""
        if isinstance(node, ast.Name):
            where, name = file, node.id
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.modules:
            where, name = self.modules[node.value.id], node.attr
        else:
            return None
        value = self.consts[where].get(name)
        return (where, value) if isinstance(value, kinds) else None

    def expand(self, file: str, node: ast.expr) -> list[str]:
        """这个表达式可能写出来的文字；认不出的部分是一个变量。"""
        if isinstance(node, ast.Constant):
            return [node.value if isinstance(node.value, str) else HOLE]
        if isinstance(node, ast.JoinedStr):
            return self.product([self.expand(file, v) for v in node.values])
        if isinstance(node, ast.FormattedValue):
            return self.expand(file, node.value) if node.conversion == -1 and node.format_spec is None else [HOLE]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.product([self.expand(file, node.left), self.expand(file, node.right)])
        if isinstance(node, ast.IfExp):
            return list(dict.fromkeys([*self.expand(file, node.body), *self.expand(file, node.orelse)]))
        if isinstance(node, ast.BoolOp):
            return list(dict.fromkeys(t for v in node.values for t in self.expand(file, v)))
        if isinstance(node, ast.Subscript) and (table := self.constant(file, node.value, (ast.Dict,))):  # 表[…]：写死了是哪一项的才展开
            key = self.expand(file, node.slice)
            return next((self.expand(table[0], v) for k, v in zip(table[1].keys, table[1].values) if k and HOLE not in key[0] and self.expand(table[0], k) == key), [HOLE])
        if found := self.constant(file, node):
            return self.expand(*found)
        return [HOLE]

    @staticmethod
    def product(parts: list[list[str]]) -> list[str]:
        while (size := math.prod(map(len, parts))) > MOST:
            most = max(range(len(parts)), key=lambda i: len(parts[i]))
            parts[most] = [HOLE]
        return ["".join(p) for p in itertools.product(*parts)] if size else []

    def found(self) -> list[Found]:
        out: dict[Found, None] = {}

        def walk(file: str, node: ast.AST, top: str, inside: bool) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
                if not isinstance(node, ast.Module):
                    top, inside = f"{top}.{node.name}".strip("."), False
                body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
                for child in (*getattr(node, "decorator_list", ()), *([node.args] if hasattr(node, "args") else ()), *body):
                    walk(file, child, top, False)
                return
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                return  # 只有一个字符串的语句：说明，不会显示
            if isinstance(node, ast.Assign) and not top:
                pairs = zip(node.targets[0].elts, node.value.elts) if (isinstance(node.targets[0], ast.Tuple) and isinstance(node.value, ast.Tuple)
                                                                      and len(node.targets[0].elts) == len(node.value.elts)) else [(node.targets[0], node.value)]
                for target, value in pairs:
                    walk(file, value, ",".join(_names(target)), False)
                return
            if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add):
                node = ast.copy_location(ast.BinOp(node.target, node.op, node.value), node)
            text = isinstance(node, (ast.JoinedStr, ast.BinOp, ast.IfExp, ast.BoolOp)) or isinstance(node, ast.Constant) and isinstance(node.value, str)
            if text and not inside:
                texts = [t for t in self.expand(file, node) if WORD.search(t) or HOLE in t and MARK.search(t)]
                for t in texts:
                    out.setdefault(Found(file, top, node.lineno, number(t)))
                inside = True
            if isinstance(node, ast.FormattedValue) and (node.conversion != -1 or node.format_spec is not None):
                inside = False
            if inside and not isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.BinOp, ast.IfExp, ast.BoolOp, ast.Constant)):
                inside = False  # 变量里又写了一段文字，例如 '、'.join(…)，单独算一条
            for name, child in ast.iter_fields(node):
                for c in child if isinstance(child, list) else [child]:
                    if isinstance(c, ast.AST):
                        walk(file, c, top, inside and not (isinstance(node, ast.IfExp) and name == "test"))

        for file, tree in self.trees.items():
            walk(file, tree, "", False)
        return list(out)


def number(text: str) -> str:
    """占位依次写成 {0}、{1}。"""
    count = itertools.count()
    return re.sub(HOLE + "+", lambda _: f"{{{next(count)}}}", text)
