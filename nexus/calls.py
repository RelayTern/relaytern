"""任务的调用记录：每次自动调用用的是会员还是哪个接入、费用（T-142）和实际的模型名（T-143）。只用来显示，写不了、读不了都不影响任务。

存在日志旁边的 calls.json：{日志文件名: [每次调用一条], "models": {"implement" / "review": {"agent", "model"}}}。
usage 按日志名保存每次调用的四项用量和成功标记，顺序与显示文字相同。
模型名从启动的命令里读：接入里填的已经换进命令（config.launch_command）；命令里没写的由命令行工具自己决定，结果里读得到就用（actual），读不到记成空串。"""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path

from nexus.auto import globals as shared
from nexus.cli_output import actual, summary

FILE, MODELS, KINDS = "calls.json", "models", ("implement", "review")


def model_of(command: tuple[str, ...]) -> str:
    """命令里写的模型名，没写是空串。"""
    for i, a in enumerate(command):
        name, eq, value = a.partition("=")
        if name in ("--model", "-m"):
            return value if eq else "".join(command[i + 1:i + 2])
    return ""


def same(a: str | None, b: str | None) -> bool:
    """是不是同一个模型：不分大小写，不看服务方加在前面的「厂商/」。不知道模型名时不算。"""
    one, other = ((x or "").lower().rpartition("/")[2] for x in (a, b))
    return bool(one) and one == other


def note(logfile: Path, label: str, kind: str, agent: str, model: str, counts: dict | None = None) -> None:
    """记一次调用。label 是会员登录还是哪个接入，以及费用；kind 是 implement（第一次实现和返工）或 review。"""
    with suppress(OSError):
        path = logfile.parent / FILE
        uses, models, usage = _read(logfile.parent)
        previous = len(uses.get(logfile.name, []))
        rows = usage.get(logfile.name)
        if not isinstance(rows, list) or len(rows) != previous:
            rows = [None] * previous  # 旧版本只保存了显示文字
        usage[logfile.name] = [*rows, counts]
        uses[logfile.name] = [*uses.get(logfile.name, []), label + (f" · 模型 {model}" if model else " · 默认模型")]
        shared._write(path, {**uses, "usage": usage, MODELS: {**models, kind: {"agent": agent, "model": model}}})


def _read(folder: Path) -> tuple[dict[str, list[str]], dict[str, dict], dict]:
    """（每个日志的记录，最近一次实现和评审用的模型，用量），内容不对的去掉。"""
    data = shared._read(folder / FILE)
    data = data if isinstance(data, dict) else {}
    models = data.get(MODELS) if isinstance(data.get(MODELS), dict) else {}
    return ({k: v for k, v in data.items() if k not in (MODELS, "usage") and isinstance(v, list) and all(isinstance(x, str) for x in v)},
            {k: v for k in KINDS if isinstance(v := models.get(k), dict) and set(v) == {"agent", "model"} and all(isinstance(x, str) for x in v.values())},
            data["usage"] if isinstance(data.get("usage"), dict) else {})


def shown(folder: Path) -> dict:
    """给任务页的：calls、models 和 same_model（最近一次实现和评审是不是同一个模型）。没有记录的不写。"""
    uses, models, _ = _read(folder)
    out = {"calls": uses} if uses else {}
    return out | ({"models": models, "same_model": same(*(models.get(k, {}).get("model") for k in KINDS))} if models else {})
