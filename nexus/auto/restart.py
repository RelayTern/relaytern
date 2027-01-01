"""看板重启。开关标记用于判断上次是否正常退出，调用记录用于识别需要人工释放的任务。
只有持有 auto.lock 的实例读写这些文件。启动成功清掉待提醒记录，失败时由 Notifier 决定是否发提醒。"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone

from nexus import db
from nexus.auto import globals as shared, starter

log = logging.getLogger("nexus.auto")
MARKER, PENDING = "auto-on.flag", "restart-notice.flag"  # 都在 auto-runs/<项目>/ 里，agent 改不了
KEY = "restart"  # notify.json 里这条提醒的事件名
EVENT = "自动流转没能开启"
REASON = "上次看板非正常退出，重启后未能开启自动流转，请在看板检查原因"
UNCONFIGURED = "未配置自动流转"
ACTIVE = "active.json"
RELEASE = "看板中断，人工释放并继续"


def _touch(path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


def mark(auto, on: bool) -> None:
    """（调用方持有 auto.cond）开关打开：写运行标记、删待提醒记录（这条 issue 随后关闭）；关闭：删运行标记。
    文件操作失败只记日志，不影响开关（最坏是重启后少发或多发一条提醒）。"""
    if auto.lockfile is None:  # 不负责自动流转的实例：标记属于持有锁的那个实例
        return
    try:
        if on:
            _touch(auto.dir / MARKER)
            (auto.dir / PENDING).unlink(missing_ok=True)
        else:
            (auto.dir / MARKER).unlink(missing_ok=True)
    except OSError:
        log.exception("看板重启提醒的运行标记写入或删除失败")


def detect(auto) -> None:
    """（看板启动、刚拿到文件锁时调用一次）运行标记还在：上次非正常退出时开关开着，换成待提醒记录。"""
    if auto.lockfile is None:
        return
    try:
        if (auto.dir / MARKER).is_file():
            _touch(auto.dir / PENDING)
            (auto.dir / MARKER).unlink()
    except OSError:
        log.exception("看板重启提醒的运行标记读取失败")
    with auto.cond:
        if item := finish(auto):
            auto.boot_claim = item["claim"]


def pending(auto) -> bool:
    """只读：有没有待提醒的看板重启。"""
    return auto.lockfile is not None and (auto.dir / PENDING).is_file()


def _legacy(auto, data):
    """仅兼容完整的 T-064 记录。旧文件在调起前原子写入，用文件写入时间近似开始时间。"""
    if type(data["id"]) is not int or data["status"] not in ("doing", "reviewing") or type(data["after"]) is not int:
        raise ValueError("旧记录字段不正确")
    tid = db.fmt_id(data.pop("id"))
    review = data.pop("status") == "reviewing"
    with db._read(auto.db) as conn:
        failed = conn.execute("SELECT 1 FROM events WHERE task_id=? AND action='review_fail' AND id<=? LIMIT 1",
                              (db.parse_id(tid), data["after"])).fetchone()
    rounds = auto._load()["rounds"].get(tid, 0)
    stamp = datetime.fromtimestamp((auto.dir / ACTIVE).stat().st_mtime, timezone.utc)
    return dict(data, task=tid, role="review" if review else "implement" if failed else starter.ROLE,
                round=max(1, rounds + (not review)), since=stamp.isoformat(timespec="seconds"))


def read(auto):
    """损坏的记录不能当成没有记录，也不能被下一次调用覆盖。"""
    try:
        data = json.loads((auto.dir / ACTIVE).read_text(encoding="utf-8"), object_pairs_hook=starter._unique)
        if isinstance(data, dict) and set(data) == {"id", "created", "digest", "after", "agent", "status"}:
            data = _legacy(auto, data)
        if not (isinstance(data, dict) and set(data) == {"task", "created", "digest", "after", "agent", "role", "round", "since"}
                and starter.TASK.fullmatch(data["task"]) and starter.HASH.fullmatch(data["digest"])
                and type(data["after"]) is int and 0 < data["after"] < 2**63
                and type(data["round"]) is int and 1 <= data["round"] <= 20
                and data["role"] in ("review", "implement", starter.ROLE)
                and data["agent"] in (db.AGENTS if data["role"] == "review" else starter.AGENTS)
                and all(starter.STAMP.fullmatch(s) and datetime.fromisoformat(s).isoformat() == s
                        for s in (data["created"], data["since"]))):
            raise ValueError("字段不正确")
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, RecursionError, OverflowError, sqlite3.Error) as e:
        raise db.NexusError(f"自动运行记录 {ACTIVE} 读不了或内容异常（{e}），请人工检查。") from None


def record(auto, task, role, agent):
    """与 running 共用同一份调用信息。先记录事件序号，同一秒内的再次领取也能区分。"""
    tid = db.fmt_id(task["id"])
    done = auto.state["rounds"].get(tid, 0)  # 同步引起的重新评审不算新的一轮（T-112）
    run = dict(task=tid, agent=agent, role=role, round=max(1, done) if task.get("resync") else done + 1, since=db.now())
    with db._read(auto.db) as conn:
        row = conn.execute("SELECT status, (SELECT MAX(id) FROM events WHERE task_id=tasks.id) FROM tasks WHERE id=?",
                           (task["id"],)).fetchone()
    if not row or row[0] != task["status"]:
        return None
    if _write(auto, dict(run, created=task["created_at"], digest=starter.digest(task), after=row[1])):
        return run


def _write(auto, data):
    try:
        shared._write(auto.dir / ACTIVE, data)
        return True
    except OSError as e:
        auto._off(f"自动运行记录 {ACTIVE} 写入失败（{e}），未启动调用。")
        return False


def clear(auto):
    try:
        (auto.dir / ACTIVE).unlink(missing_ok=True)
    except OSError:
        log.exception("删除自动调用记录失败")


def detail(auto, *, cleanup=False):
    """持有 cond。只有启动和调用结束时清理已不在途的记录，看板查询只读。"""
    if auto.lockfile is None or auto.lockfile.closed or auto.running or not (saved := read(auto)):
        return None
    with db._read(auto.db) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (db.parse_id(saved["task"]),)).fetchone()
        if not row or row["status"] not in ("doing", "reviewing"):
            if cleanup:
                clear(auto)
            return None
        status = "reviewing" if saved["role"] == "review" else "doing"
        if (row["created_at"] != saved["created"] or starter.digest(row) != saved["digest"]
                or row["status"] != status or row["owner"] != saved["agent"]):
            return None
        events = conn.execute("SELECT id, action, actor FROM events WHERE task_id=? AND id>? ORDER BY id LIMIT 2",
                              (row["id"], saved["after"])).fetchall()
    if len(events) == 1 and events[0]["action"] == "claim" and events[0]["actor"] == saved["agent"]:
        return dict(saved, claim=events[0]["id"])


def held(auto, tid, role, agent):
    """调用结束后核对（额度用完时用）：任务仍在这次调用自己的领取里，返回它现在最后一条事件的序号，否则返回 None。
    调用前记下的序号之后，第一条必须是这个成员的领取，此后没有离开过这个状态。重复调用 claim_task（reclaim）不改变状态，不算重新领取。"""
    try:
        saved = read(auto)
    except db.NexusError:
        return None  # 记录损坏：随后更新计数时会整体停下并写明原因
    if not saved or (saved["task"], saved["role"], saved["agent"]) != (tid, role, agent):
        return None
    with db._read(auto.db) as conn:
        events = conn.execute("SELECT id, action, actor, to_status FROM events WHERE task_id=? AND id>? ORDER BY id",
                              (db.parse_id(tid), saved["after"])).fetchall()
    status = "reviewing" if role == "review" else "doing"
    if events and (events[0]["action"], events[0]["actor"]) == ("claim", agent) and all(e["to_status"] == status for e in events):
        return events[-1]["id"]


def finish(auto):
    try:
        return detail(auto, cleanup=True)
    except (db.NexusError, sqlite3.Error) as e:
        auto._off(f"无法核对自动运行记录：{e}")


def interrupted(auto, state=None):
    """返回中断的任务号，同时给看板提供调用详情。"""
    with auto.cond:
        try:
            item = detail(auto)
        except db.NexusError as e:
            if state is not None:
                state["halt"] = str(e)
            return None
        if state is not None:
            state["interruption"] = item and {k: item[k] for k in ("agent", "role", "round", "since")}
        return item and item["task"]


def recover(auto, task_id):
    """仅供人点「释放并继续」。先正常开启，释放事务再核对领取事件。每日次数不退。"""
    tid = db.fmt_id(db.parse_id(task_id))
    with auto.cond:
        if auto.running:
            raise db.NexusError("自动调用仍在运行，不能释放。")
        if not (item := detail(auto)) or item["task"] != tid:
            raise db.NexusError(f"{tid} 没有匹配的中断记录或已被重新领取，请刷新看板。")
        enable = not auto.enabled
    if enable:
        auto.enable(True)  # 读配置期间允许「立即停止」作废这次开启
    with auto.cond:
        if not auto.enabled or detail(auto) != item:
            raise db.NexusError(f"{tid} 的领取状态已变化，请刷新看板。")
        # 在释放前用原内容验证原子替换仍然可用，避免释放后才发现下一次调用根本无法记录。
        if not auto._refresh() or not _write(auto, {k: v for k, v in item.items() if k != "claim"}):
            raise db.NexusError(auto.halt)
        db.handoff(auto.db, auto.git, db.HUMAN, tid, RELEASE, expected_claim=item["claim"])
        if item["role"] == "review" and not any(t["resync"] and db.fmt_id(t["id"]) == tid for t in auto._tasks()):  # 同步引起的没算轮数
            def refund(st):
                st["rounds"][tid] = max(0, st["rounds"].get(tid, 0) - 1)
            try:
                if not auto._update(refund):
                    raise db.NexusError(auto.halt)
            except OSError as e:
                auto._off(f"已释放 {tid}，退回评审轮数失败：{e}")
                raise db.NexusError(auto.halt) from None
        clear(auto)
        auto.cond.notify_all()
    return auto.status()
