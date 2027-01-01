"""AI 的回复语言（T-153，SPEC 第 8 节「AI 的回复语言」）：每个项目一份，zh 或 en，存在自己的任务库 settings 表里。没有记录的（包括 T-153 以前的项目）是中文。

提示词的原文只有中文一份。设成英文时，在每份提示词的最末尾加上 TAIL，群聊规则里的「用中文」换成「用英文」；任务规格的字段、任务文档的小标题和
Nexus 自己写的提交说明按这里的 WORDS 换成英文。设成中文时什么都不加、不换。
看板、MCP 服务和自动流转都直接读任务库，所以改完马上生效，不用重启。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from nexus import db, lang as shown  # 和 db 互相导入：两边都只在函数里用对方

Lang = Literal["zh", "en"]
NAME = "reply_lang"
TAIL = """

## Language
This project works in English. Write everything you produce in English: task descriptions, review findings, notes, handoff reasons, submission summaries, commit messages and chat replies. This takes priority over anything above about which language to use. Keep code, commands, file paths and quoted text as they are. In a task spec, "Manual check" means the same as 「人工验收」: a person checks that part, and the review does not judge it."""
FORMAT_EN = r"""- When the owner wants a plan that can be imported, write exactly one plan in one message, with no text outside the plan.
  Task numbers are T and a number, starting at T1. Title, Scope, Acceptance and Depends on are required. Write "none" if there are no dependencies, and put commas between several.
  Manual check (a person checks it before committing, the review does not judge it) and Implementer (only Claude or Codex) are optional. Indent text of several lines.
  Copy the test command .\.venv\Scripts\python -m pytest exactly, and do not build your own path. Example:
T1: Add an API for the task list
Scope: Read the tasks and sort them by number
Acceptance: .\.venv\Scripts\python -m pytest passes and covers the empty list and the order
Depends on: none
Implementer: Codex

T2: Show the task list
Scope: Show the tasks from the API on the board
Acceptance: The order matches the API, and an empty list shows a hint
Manual check: Look at how titles wrap on a narrow screen
Depends on: T1
Implementer: Claude"""  # 群聊提示词里的方案格式，中文的是 plans.FORMAT，两份内容要一致
WORDS = {
    "zh": {"scope": "范围：", "acceptance": "验收标准：", "manual": "人工验收（由人检查，评审不判）：", "number": "方案编号：", "deps": "依赖：", "none": "无", "comma": "、",
           "implementer": "建议实现者：", "source": "来源：", "status": "状态：", "built": "实现者：", "base": "base_commit：", "head": "评审通过时 HEAD：",
           "spec": "规格", "changes": "改动统计", "unchanged": "（无改动）", "notes": "笔记",
           "sync": "同步"},
    "en": {"scope": "Scope: ", "acceptance": "Acceptance: ", "manual": "Manual check (a person checks this, the review does not judge it): ", "number": "Plan number: ",
           "deps": "Depends on: ", "none": "none", "comma": ", ", "implementer": "Implementer: ", "source": "Source: ",
           "status": "Status: ", "built": "Built by: ", "base": "base_commit: ", "head": "HEAD when the review passed: ",
           "spec": "Spec", "changes": "Changes", "unchanged": "(no changes)", "notes": "Notes",
           "sync": "sync"},
}


def lang(path: Path | None) -> Lang:
    """任务库 path 所在项目的回复语言。没有设置、没有这张表或者读不了时是中文，不报错：不能因为它让提示词发不出去。"""
    try:
        with db._read(path) as conn:
            row = conn.execute("SELECT value FROM settings WHERE name=?", (NAME,)).fetchone()
    except (sqlite3.Error, OSError, TypeError):
        return "zh"
    return "en" if row and row[0] == "en" else "zh"


def words(path: Path | None) -> dict[str, str]:
    return WORDS[lang(path)]


def tail(path: Path | None) -> str:
    """加在提示词最末尾的一段，中文项目是空串。"""
    return TAIL if lang(path) == "en" else ""


def choose(path: Path, value: Any) -> Lang:
    """设置页的「AI 的回复语言」。"""
    if value not in ("zh", "en"):
        raise db.NexusError("AI 的回复语言只能是 zh 或 en。")
    with db._tx(path) as conn:
        conn.execute("INSERT INTO settings(name, value) VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (NAME, value))
    return value


def prepare(path: Path, first: Lang | None = None) -> None:
    """看板和 MCP 服务启动时建好或升级任务库。库是这一次才有的，就是新项目：记下 first，没写时按命令行的语言；已经有的库不动。"""
    new = not Path(path).exists()
    db.init_db(path)
    if new:
        with db._tx(path) as conn:  # 两个进程同时第一次启动时，留先写的那个
            conn.execute("INSERT OR IGNORE INTO settings(name, value) VALUES (?,?)", (NAME, first or ("en" if shown.english() else "zh")))


def store(project: Path) -> Path:
    return Path(project) / "runtime" / "nexus.db"


def after_start(project: Path, first: Lang) -> Lang:
    """start 以后会是哪种语言，只读：已经有任务库的按它现在的，没有的是 first。接入的提交在 start 之前，用这个选提交说明。"""
    path = store(project)
    return lang(path) if path.exists() else first


def start(project: Path, first: Lang) -> None:
    """在看板上新建和接入项目时，按当时的界面语言记下。已经有任务库的是用过的项目，不动。"""
    path = store(project)
    try:
        prepare(path, first)
    except (sqlite3.Error, OSError) as e:
        raise db.NexusError(f"任务库 {path} 写不了（{type(e).__name__}），没有记下 AI 的回复语言。") from None
