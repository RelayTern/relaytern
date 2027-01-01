"""群聊任务块。预览与确认使用同一个解析器，保留原消息行号。字段名中文、英文都认，可以混用（T-153）。"""

import re
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from nexus import db, reply

FORMAT = r"""- 人要可导入的方案时，一条消息只写一套方案，方案外不要加说明文字。
  编号只能是 T 加数字，从 T1 开始。必填标题、范围、验收标准、依赖，没有依赖写「无」，多个依赖用顿号分隔。
  选填人工验收（由人提交前检查，评审不判）、建议实现者（只能是 Claude 或 Codex）。多行正文请缩进。
  测试命令照抄 .\.venv\Scripts\python -m pytest，不要自己拼路径。示例：
T1：提供任务列表接口
范围：查询任务并按编号排序
验收标准：.\.venv\Scripts\python -m pytest 通过，覆盖空列表和排序
依赖：无
建议实现者：Codex

T2：展示任务列表
范围：在看板上展示接口返回的任务
验收标准：列表顺序与接口一致，空列表显示提示
人工验收：在窄屏上检查标题换行
依赖：T1
建议实现者：Claude"""

HEADER = re.compile(r"(T[1-9][0-9]*)(?:\s*[:：.、\-—]\s*|\s+|$)(.*)")
BAD_ID = re.compile(r"T[0-9]+(?:[a-zA-Z_]|\.[0-9])")
ID_HINT = "任务编号只能是 T 加数字，如 T4。"
FIELDS = ("标题", "范围", "验收标准", "依赖")
ALL_FIELDS = (*FIELDS, "人工验收", "建议实现者", "依赖关系")
MULTILINE = ("范围", "验收标准", "人工验收")
ENGLISH = {"标题": "Title", "范围": "Scope", "验收标准": "Acceptance", "依赖": "Depends on", "人工验收": "Manual check", "建议实现者": "Implementer"}
SAME = {"依赖关系": "依赖", **{en.lower(): zh for zh, en in ENGLISH.items()}}  # 另外的写法 → 字段名；英文不分大小写
FIELD = re.compile(rf"({'|'.join([*ALL_FIELDS, *ENGLISH.values()])})\s*[:：]\s*(.*)".replace(" ", r"\s+"), re.I)
LIST_ITEM = re.compile(r"(?:[-*+]|\d+[.)、])\s+")


def _label(line: str) -> str:
    label = re.sub(r"^(?:#{1,6}|[-*+])\s+", "", line.strip())
    return label[2:].replace("**", "", 1) if label.startswith("**") else label


def _field(label: str) -> tuple[str, str] | None:
    """这一行是字段行时返回（字段名, 内容）；字段名一律是中文的那个。"""
    if not (m := FIELD.fullmatch(label)):
        return None
    name = " ".join(m[1].lower().split())
    return SAME.get(name, name), m[2]


def _english(text: str) -> bool:
    """报错时用哪种字段名：英文字段名比中文的多，或者一个字段都没有、也没有汉字，就用英文。"""
    names = [m[1] for m in map(FIELD.fullmatch, map(_label, text.splitlines())) if m]
    english = sum(name.isascii() for name in names)
    return english * 2 > len(names) or not names and not re.search(r"[\u4e00-\u9fff]", text)


def check(text: str) -> dict | None:
    """只检查同时有任务开头和范围或验收标准字段的消息，包括编号写错的方案。"""
    header = field = False
    for line in map(_label, text.splitlines()):
        if HEADER.fullmatch(line) or BAD_ID.match(line):
            header = True
        if (found := _field(line)) and found[0] in ("范围", "验收标准"):
            field = True
        if header and field:
            try:
                return {"ok": True, "count": len(parse(text))}
            except db.NexusError as e:
                return {"ok": False, "error": str(e)}
    return None


def parse(text: str, manual_label: str = reply.WORDS["zh"]["manual"]) -> list[dict]:
    """manual_label：人工验收并进验收标准时前面写的字，按项目的回复语言（reply.WORDS）。"""
    blocks, locations = {}, {}
    block = field = None
    field_indent, field_list = 0, False
    english = _english(text)
    called = ENGLISH if english else {zh: zh for zh in ENGLISH}  # 报错里怎么称呼字段

    def error(line, reason):
        raise db.NexusError(f"原文第 {line} 行：{reason}")

    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line in ("---", "```", "```text", "```markdown"):
            continue
        indent = len(raw) - len(raw.lstrip())
        listed = bool(LIST_ITEM.match(line))
        # 先保留缩进的续行和普通字段下的列表，避免把正文中的 T2、依赖等当成结构标记。
        multiline = field in MULTILINE
        if multiline and (indent > field_indent or (listed and not field_list and indent == field_indent)):
            block[field].append(raw)
            continue
        label = _label(line)
        if BAD_ID.match(label):
            error(n, ID_HINT)
        if m := HEADER.fullmatch(label):
            key, title = m.groups()
            if key in blocks:
                error(n, f"{key} 编号重复。")
            blocks[key] = block = {"line": n}
            field = None
            if title:
                block["标题"] = re.sub(r"^(标题|title)\s*[:：]\s*" if english else r"^标题\s*[:：]\s*", "", title, flags=re.I).strip()
                locations[key, "标题"] = n
            continue
        if block is not None and (found := _field(label)):
            field, value = found
            if field in block:
                error(n, f"{key} 的{called[field]}重复。")
            if field == "建议实现者" and value.lower() not in ("claude", "codex"):
                error(n, f"{called[field]}只能是 Claude 或 Codex。")
            field_indent, field_list = indent, listed
            block[field] = [value] if field in MULTILINE else value
            locations[key, field] = n
        elif multiline and listed:
            block[field].append(raw)
        elif english:
            error(n, "无法识别该行。请用 T1: Title 开始任务块，多行正文请缩进。可用字段：" + "、".join(ENGLISH.values()))
        else:
            error(n, "无法识别该行。请用 T1：标题 开始任务块，多行正文请缩进。可用字段：" + "、".join(ALL_FIELDS))

    if not blocks:
        error(1, "未找到任务块，请用 T1: Title 开始。" if english else "未找到任务块，请用 T1：标题 开始。")
    tasks, graph = [], {}
    for key, b in blocks.items():
        for field in MULTILINE:
            b[field] = "\n".join(b.get(field, [])).strip()
        for field in FIELDS:
            if not b.get(field, "").strip():
                hint = "" if field != "依赖" else "没有依赖请写「Depends on: none」。" if english else "没有依赖请写「依赖：无」。"
                error(locations.get((key, field), b["line"]), f"{key} 缺少{called[field]}。{hint}")
        deps = [] if b["依赖"].lower() in ("无", "none") else re.split(r"\s*[,，、]\s*|\s+", b["依赖"])
        for dep in deps:
            if BAD_ID.match(dep):
                error(locations[key, "依赖"], ID_HINT)
            if dep not in blocks:
                error(locations[key, "依赖"], f"{key} 的依赖「{dep}」不是本方案中的任务。")
        if len(deps) != len(set(deps)):
            error(locations[key, "依赖"], f"{key} 存在重复依赖。")
        graph[key] = deps
        acceptance = b["验收标准"]
        if manual := b["人工验收"]:
            acceptance += f"\n{manual_label}{manual}"
        tasks.append(dict(key=key, title=b["标题"], scope=b["范围"],
                          acceptance=acceptance, dependencies=deps, line=b["line"],
                          implementer=b.get("建议实现者", "").lower() or None))
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as e:
        cycle = e.args[1]
        error(locations[cycle[0], "依赖"], "循环依赖：" + " → ".join(reversed(cycle)))
    return tasks


def import_tasks(path: Path, tasks: list[dict], origin: str = "") -> dict[str, str]:
    """origin 是「群 id#消息号」：规格末尾加一行来源，同一条消息再次导入时整个拒绝（H6b），中途改过回复语言的也认得出。"""
    batch, w = {}, reply.words(path)
    source = f"\n{w['source']}{origin}" if origin else ""
    for t in tasks:
        deps = t["dependencies"]
        spec = (f"{w['scope']}{t['scope']}\n{w['acceptance']}{t['acceptance']}\n"
                f"{w['number']}{t['key']}\n{w['deps']}{w['comma'].join(deps) or w['none']}")
        if t.get("implementer"):
            spec += f"\n{w['implementer']}{t['implementer'].capitalize()}"
        batch[t["key"]] = t["title"], spec + source, deps
    sources = tuple(f"\n{x['source']}{origin}" for x in reply.WORDS.values()) if origin else ()
    return {k: db.fmt_id(v) for k, v in db.create_batch(path, batch, sources=sources).items()}
