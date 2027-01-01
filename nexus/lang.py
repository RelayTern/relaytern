"""后台提示的英文（T-152，SPEC 第 8 节「界面语言」）。提示在代码、任务库和日志里一律是中文，只在显示的时候翻译。

句式在 static/en.json 的 backend 一节：中文句式 → 英文，变量写成 {0}、{1}。拿整句话去对句式，取出变量填进英文。
英文里 {0:t} 是后台提示，接着翻译；{0:c} 是名称列表，只换分隔符；其他字母是一串路径，只翻译该类列表里后台加的说明（见 paths）。任务标题、单个路径、命令、程序的输出原样保留。
认不出的原样返回中文，不拼凑。看板页面读同一份句式，按同样的规则翻译（static 里 v5.html、chat.html 的 trMsg），改了规则要一起改。

命令行、弹框和 GitHub 提醒用 say()：Windows 的显示语言是中文时用中文，其他用英文；环境变量 NEXUS_LANG 可以指定 zh 或 en。
只导入标准库：nexus 的其他模块坏了，环境检查和启动失败的弹框也能用。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from functools import cache, lru_cache
from pathlib import Path

TABLE = Path(__file__).parent / "static" / "en.json"
HAN = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
WORD = re.compile(r"[\u4e00-\u9fff]")
HOLE = re.compile(r"\{(\d+)(?::([a-z]))?\}")
JOINS = (("\n· ", "\n· "), ("\n", "\n"), ("。", ". "), ("；", "; "), ("：", ": "), ("、", ", "))  # 几句话连在一起时用的分隔，和英文里的写法
TRIES = 200  # 一条提示对一个句式，最多试几处切开的位置
LEAST = {"个": 10, "项": 8}  # 后台列路径时至少列出这么多，才会用「 等 12 个」「 等 9 项」省掉后面的；更短的一串以它结尾，那就是文件名
TAIL = re.compile(r" 等 ([0-9]+) ([个项])\Z")
PICK = """<script data-lang>
let saved = null;
try { saved = localStorage.getItem("nexus:lang"); } catch {}
if (["zh", "en"].includes(saved) ? saved === "en" : !/^zh\\b/i.test(navigator.language || "zh")) {
  document.documentElement.lang = "en";
  document.body.replaceChildren(document.querySelector("template").content);
  document.title = document.querySelector("h1").textContent;
}
</script>"""  # 后台直接写出来的页面（hub.py 的 _down）：正文是中文，英文放在 <template> 里，浏览器按和登录页相同的规则选
CHINESE = 0x04  # Windows 语言编号的低 10 位：中文，不分简体繁体


@cache
def sentences(kind: str) -> list[tuple[list[str], str, dict[int, str]]]:
    """按固定文字从长到短排好句式。t 是整条提示，路径说明按列表类型分组，大写是省略的结尾。"""
    try:
        table = json.loads(TABLE.read_text(encoding="utf-8"))
        table = table["backend"] if kind == "t" else {zh: en for kinds, notes in table["paths"].items() if kind in kinds for zh, en in notes.items()}
    except (OSError, ValueError, KeyError):
        return []
    found = [(HOLE.split(zh)[::3], en, {int(m[1]): m[2] for m in HOLE.finditer(en) if m[2] and m[2] != "c"}) for zh, en in table.items()]
    return sorted(found, key=lambda s: (-sum(map(len, s[0])), len(s[0])))


def closed(value: str) -> bool:
    """括号和引号成对，也不是「甲（…）、乙」这样的一串。变量里有「第（1）版」这样的内容时，靠它不切错地方。"""
    if "）、" in value:
        return False
    for left, right in ("（）", "「」"):
        depth = 0
        for char in value:
            depth += (char == left) - (char == right)
            if depth < 0:
                return False
        if depth:
            return False
    return True


def cut(text: str, parts: list[str], fits: Callable[[int, str], bool]) -> list[str] | None:
    """text 是不是这个句式，是的话返回每个变量的值。中间的几段先取最先出现的位置，切出来的值不合适（fits）才往后找。"""
    first, last = parts[0], parts[-1]
    if len(parts) == 1:
        return [] if text == first else None
    if not (text.startswith(first) and text.endswith(last) and len(text) >= len(first) + len(last)):
        return None
    end, left = len(text) - len(last), TRIES

    def rest(n: int, at: int) -> list[str] | None:
        nonlocal left
        if n == len(parts) - 1:
            return [text[at:end]] if fits(n - 1, text[at:end]) else None
        found = text.find(parts[n], at, end)
        while found >= 0 and left:
            left -= 1
            if fits(n - 1, text[at:found]) and (more := rest(n + 1, found + len(parts[n]))) is not None:
                return [text[at:found], *more]
            found = text.find(parts[n], found + 1, end)
        return None

    return rest(1, len(first))


def alone(value: str, head: bool, tail: bool) -> bool:
    """这串路径没有把连在一起的另一条提示也带进来。head、tail：它在句式的最前面、最后面，再往前、往后可能还有别的提示。"""
    marks = [m.start() for m in re.finditer("；", value)]
    others = [value[:at] for at in marks if head] + [value[at + 1:] for at in marks if tail]
    if head and any(kinds.get(len(parts) - 2, "t") != "t" and not parts[-1] and cut(value + "：", parts, lambda i, v: True) for parts, _, kinds in sentences("t")):
        return False  # 「暂存区里多了别的内容：某个文件」：冒号前面是提示，后面才是路径
    return "\n" not in value and all(translate(x) == x for x in others)


def whole(text: str, strict: bool, kind: str = "t") -> str | None:
    """整句认得出来时的英文。strict：每个变量都是 closed，先找连要接着翻译的也都认得出来的句式，没有再放宽；否则取最先出现的切法。
    变量只填一遍，里面的 {0} 不会再被当成变量。"""
    for known in (True, False) if strict else (False,):
        for parts, english, kinds in sentences(kind):
            def fits(i: int, v: str, parts=parts, kinds=kinds, known=known) -> bool:
                if not strict:
                    return True
                if kinds.get(i, "t") != "t":
                    return (parts[i + 1] != " 等 " or v.count("、") >= LEAST["项"] - 1) and alone(v, i == 0 and not parts[0], i == len(parts) - 2 and not parts[-1])
                if known and i not in kinds and v.endswith("。"):  # 多半是把更长的一句吞进来了，留给放宽以后先认长的
                    return False
                return closed(v) and not (known and i in kinds and (WORD.search(v) or {*kinds.values()} != {"t"}) and translate(v) == v)  # 旁边是路径时「（v2）」不算提示
            if (values := cut(text, parts, fits)) is not None:
                return HOLE.sub(lambda m, v=values: v[int(m[1])] if not m[2] else translate(v[int(m[1])]) if m[2] == "t" else paths(v[int(m[1])], m[2]), english)
    return None


def note(text: str, kind: str) -> str:  # 单独一个这种路径，可能带说明
    return whole(text, True, kind) or whole(text, False, kind) or text


def paths(text: str, kind: str) -> str:
    """名称列表只换分隔符。路径里也可能有「、」，只换说明（译完末尾的字变了）后面的分隔符。"""
    if kind == "c":
        return text.replace("、", ", ")
    more = (m := TAIL.search(text)) and min(int(m[1]) - 1, text.count("、") + 1) >= LEAST[m[2]] and whole(m[0], True, kind.upper()) or ""
    parts, out, i = (text[:m.start()] if more else text).split("、"), "", 0
    while i < len(parts):
        j = next((j for j in range(i + 1, len(parts) + 1) if whole("、".join(parts[i:j]), True, kind)), i + 1)
        done = note(piece := "、".join(parts[i:j]), kind)
        out += done + ("" if j == len(parts) else "、" if done[-1:] == piece[-1:] else ", ")
        i = j
    return out + more


def joined(text: str) -> str | None:
    """几句连在一起的：每一句都认得出来才翻译，有一句认不出就整段不动。"""
    for mark, english in JOINS:
        parts = text.split(mark)
        out, i = [], 0
        while len(parts) > 1 and i < len(parts):
            for j in range(len(parts), i, -1):  # 一句话里也可能有这个分隔，先试长的
                piece = mark.join(parts[i:j])
                done = piece.replace("、", ", ") if not WORD.search(piece) else whole(piece, True)
                if done is None and mark == "。" and (done := whole(piece + mark, True)):  # 句式自己带着句号
                    done = done.removesuffix(".")
                if done is None and j == i + 1:
                    done = joined(piece) or whole(piece, False)
                if done is not None:
                    break
            else:
                break
            out.append(done)
            i = j
        if len(parts) > 1 and i == len(parts):
            return english.join(out).rstrip(" ")
    return None


@lru_cache(2000)
def translate(text: str) -> str:
    """后台的一条提示的英文；不含中文的、认不出的原样返回。"""
    if not HAN.search(text):
        return text
    return whole(text, True) or joined(text) or whole(text, False) or text


def english() -> bool:
    """命令行和弹框用不用英文。"""
    if (chosen := os.environ.get("NEXUS_LANG", "").strip().lower()) in ("zh", "en"):
        return chosen == "en"
    try:
        import ctypes
        return ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF != CHINESE
    except (ImportError, AttributeError, OSError):  # 不是 Windows
        return True


def say(text: str) -> str:
    """命令行、弹框和 GitHub 提醒里要显示的一条提示：中文系统原样，其他翻译成英文。"""
    return translate(text) if english() else text
