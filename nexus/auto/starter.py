"""数据目录 starts.json：旧记录只指定自动开工的实现方。扩展记录同时保存开工开关和评审选择，直到任务完成。
在 auto.cond 和项目锁内原子更新。用任务号、创建时间和内容绑定任务，记录损坏时整体停下。
启用了任务目录的项目，第一次实现之前先建任务目录（prepare，T-108）。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime

from nexus import db, worktree
from nexus.auto import globals as shared
from nexus.config import AGENTS as REVIEWERS
from nexus.db import NexusError

ROLE = "first"  # 调度器里第一次实现的角色名
AGENTS = ("claude", "codex")
DISABLED_REVIEWERS = {"agy"}  # CONFIRMED.md 界面调整，后台只读命令修复后由人撤销
NO_TEMPLATE = ("没有第一次实现的提示词模板 .nexus/auto/first.md（只由人维护）：请从 templates/auto/first.md 复制过去并提交，"
               "关掉再打开自动流转开关，再点「继续」")
NO_DIR = "没有建成任务目录"  # 暂停原因的开头；GitHub 提醒只发固定文案，不发后面的细节
TASK = re.compile(r"T-(?!000)([0-9]{3}|[1-9][0-9]{3,8})")  # 与 db.fmt_id 的写法完全一致：T-001、T-1000；不接受 T-0001、T-000
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00")  # 任务库的时间格式（db.now()：UTC，精确到秒）
HASH = re.compile(r"[0-9a-f]{64}")  # SHA-256，小写十六进制
KEYS = {"agent", "created_at", "hash"}
EXTENDED = KEYS | {"reviewer", "auto_start"}


def digest(t: dict) -> str:
    return hashlib.sha256(json.dumps([t["title"], t["spec"]], ensure_ascii=False).encode("utf-8")).hexdigest()


def _unique(pairs: list) -> dict:
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError(f"有重复的键 {k!r:.40}：同一层里出现了两次，不取后一个值")
        result[k] = v
    return result


def _validate(who, on, reviewer, implementers="", *, existing=False):
    if type(on) is not bool or (on or who is not None) and who not in AGENTS:
        raise NexusError("auto_start 必须是 true 或 false，实现者只能选 Claude 或 Codex（Antigravity 待安全重测）。")
    if reviewer not in ("auto", *REVIEWERS):
        raise NexusError("评审者只能选自动、Claude 或 Codex。")
    if not existing and reviewer in DISABLED_REVIEWERS:
        raise NexusError("Antigravity 暂不能当评审者（后台只读命令待修复）。")
    if reviewer == who or reviewer in implementers.split(","):
        raise NexusError("评审者不能与实现者相同，请换一位评审者。")


def _check(k, v):
    if not TASK.fullmatch(k) or not isinstance(v, dict) or set(v) not in (KEYS, EXTENDED):
        raise ValueError("任务号或记录字段不正确")
    _validate(v["agent"], v.get("auto_start", True), v.get("reviewer", "auto"), existing=True)  # 保留旧分工，允许人工改派
    stamp = v["created_at"]
    if not isinstance(stamp, str) or not STAMP.fullmatch(stamp) or datetime.fromisoformat(stamp).isoformat() != stamp:
        raise ValueError("创建时间无效")
    if not isinstance(v["hash"], str) or not HASH.fullmatch(v["hash"]):
        raise ValueError("标题和规格哈希无效")


def read(auto) -> dict:
    """看板查询只读，记录异常时不改变开关状态。"""
    path, k = auto.dir / "starts.json", ""
    try:
        marks = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        if not isinstance(marks, dict):
            raise ValueError("最外层必须是 {任务号: 记录} 的对象")
        for k, v in marks.items():
            _check(k, v)
        return marks
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, NexusError) as e:
        raise NexusError(f"自动开工记录 {path} 读不了或内容异常（{k} {e}）：不会当作没有标记，也不会跳过这一条。请修复后再打开开关。") from None


def load(auto) -> dict | None:
    try:
        return read(auto)
    except NexusError as e:
        auto._off(f"{e} 自动流转已暂停。")
        return None


def bound(t, marks):
    m = marks.get(db.fmt_id(t["id"]))
    return m if m and m["created_at"] == t["created_at"] and m["hash"] == digest(t) else {}


def agent(t, marks):
    m = bound(t, marks)
    if t["status"] == "todo" and t["first"] is not None and m.get("auto_start", True):
        return m.get("agent")


def prepare(auto, t) -> bool:
    """建任务目录，建成返回 True。建不成只暂停这个任务，不占轮数和每日次数。"""
    try:
        return bool(worktree.prepare(auto.db, auto.git, t["id"]))
    except worktree.Busy:  # 提交、合并或清理正拿着锁：不算失败，下次检查再试
        return False
    except (NexusError, OSError, sqlite3.Error) as e:
        if any(x["id"] == t["id"] and db.unstarted(x) for x in auto._tasks()):  # 期间被人阻塞的不用暂停
            auto._pause(db.fmt_id(t["id"]), f"{NO_DIR}：{e}")
        return False


def _record(t, who, on, reviewer):
    m = {"agent": who, "created_at": t["created_at"], "hash": digest(t)}
    if not on or reviewer != "auto":
        m.update(auto_start=on, reviewer=reviewer)
    return m


def _editable(auto):
    if auto.lockfile is None:
        raise NexusError("另一个看板实例正在负责自动流转，请到负责的看板上设置任务分工。")
    if (marks := load(auto)) is None:
        raise NexusError(auto.halt)
    return marks


def _save(auto, marks):
    shared._write(auto.dir / "starts.json", marks)
    auto.cond.notify_all()


def create(auto, body) -> dict:
    b = body if isinstance(body, dict) else {}
    title, spec, who, on = (b.get(k) for k in ("title", "spec", "implementer", "auto_start"))
    reviewer = b.get("reviewer", "auto")
    if not (isinstance(title, str) and isinstance(spec, str)):
        raise NexusError("标题和规格必须是文字。")
    if who not in AGENTS:
        raise NexusError("实现者只能选 Claude 或 Codex（Antigravity 待安全重测）。")
    _validate(who, on, reviewer)
    def make():
        return {"id": db.create_task(auto.db, title, spec)}
    made = mark(auto, who, make, on, reviewer) if on or reviewer != "auto" else make()
    return {**made, "key": db.fmt_id(made["id"]), "implementer": who, "auto_start": on, **({"reviewer": reviewer} if "reviewer" in b else {})}


def mark(auto, who: str, make, on=True, reviewer="auto") -> dict:
    """新建或群聊导入。首次实现结束后仍要保留指定评审者，包括返工和等待人工确认期间。"""
    _validate(who, on, reviewer)
    if auto is None:
        raise NexusError("本看板不负责自动流转：请到负责的看板上操作，或者不勾选。")
    with auto.cond:
        marks = _editable(auto)
        made = make()
        keys = [db.fmt_id(db.parse_id(v)) for v in made.values()]
        try:
            live = {db.fmt_id(t["id"]): t for t in auto._tasks() if t["status"] != "done"}
            marks = {k: v for k, v in marks.items() if k in live and bound(live[k], marks)
                     and (live[k]["first"] is not None or "reviewer" in v)}
            for key in keys:
                marks[key] = _record(live[key], who, on, reviewer)
            _save(auto, marks)
        except (OSError, sqlite3.Error, KeyError) as e:
            raise NexusError(f"{'、'.join(keys)} 已创建，但未能保存任务分工（{e}），请在任务卡片上重新设置。") from None
    return made


def update(auto, task_id, body) -> dict:
    """可单独更换评审者。旧版开工或取消请求不覆盖评审选择，不解除暂停或清零轮数。"""
    tid = db.parse_id(task_id)
    key = db.fmt_id(tid)
    if not isinstance(body, dict) or not (body.keys() & {"auto_start", "reviewer"}):
        raise NexusError("请选择自动开工设置或评审者。")
    with auto.cond:
        marks = _editable(auto)
        t = next((t for t in auto._tasks() if t["id"] == tid), None)
        if not t:
            raise NexusError(f"{key} 不存在。")
        old = bound(t, marks)
        running = auto.running if auto.running and auto.running["task"] == key else {}
        who, on = old.get("agent"), old.get("auto_start", bool(old))
        if "auto_start" in body or "implementer" in body:
            if t["first"] is None or t["status"] not in ("todo", "blocked") or t["implementers"] or running:
                raise NexusError("只能为尚未开工的待领取或等待依赖任务更改实现者。")
            on = body.get("auto_start", on)
            who = body.get("implementer", None if on else who)
        edit = None
        if "reviewer" in body:
            if not auto._refresh():
                raise NexusError(auto.halt)
            edit = auto.review_edit(t, auto.state["paused"].get(key, ""), auto.running)
            if not edit:
                raise NexusError("评审已开始，不能更改评审者。")
        reviewer = body.get("reviewer", old.get("reviewer", "auto"))
        _validate(who, on, reviewer, t["implementers"])
        if on or reviewer != "auto":
            marks[key] = _record(t, who, on, reviewer)
        else:
            marks.pop(key, None)
        try:
            _save(auto, marks)
        except OSError as e:
            raise NexusError(f"{key} 任务分工未保存（{e}）。") from None
        if edit == "retry" and reviewer != old.get("reviewer", "auto"):
            try:
                if not auto._update(lambda st: st["paused"].pop(key, None)):
                    raise NexusError(auto.halt)
            except OSError as e:
                raise NexusError(f"{key} 分工已保存，但未解除暂停（{e}）。") from None
        auto.switch += 1  # 已经选好、尚未调起的旧决定作废
    return {"id": tid, "key": key, "implementer": who if on else None, "auto_start": on, "reviewer": reviewer}
