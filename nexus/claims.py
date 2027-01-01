"""领取码（T-137）：谁领取的任务，只有那个会话能记笔记、提交、交还和查看改动。对应 SPEC.md 第 7 节「领取码」。

一个会话就是一个 MCP 服务进程。领取时生成随机的领取码，任务库的 claims 表只存 SHA-256，原文记在领取的进程里，模型平时不用管；
进程中途重启过，才由模型用 claim_task 的 code 接回。领取码是凭据，不是身份：持有者还必须是 owner。
claims 里另记它属于哪一次领取（events 里 claim 事件的编号），只对最近一次领取有效：交还、提交、释放以后不用清除，
仍在运行旧代码的看板或 MCP 服务释放、领取过也不会认错。最近一次领取没有领取码（升级前领取的，或旧代码领取的）时，照旧只看 owner。
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from pathlib import Path

from nexus import db  # 和 db 互相导入：两边都只在函数里用对方

CODE = re.compile(r"nxt_[0-9a-f]{32}")
HELD: dict[tuple[Path, int], str] = {}  # 这个进程领取或接回过的：（任务库，任务）→ 领取码。作废的也留着，用来认出它已经不是持有者


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8", "replace")).hexdigest()


def _key(dbp: Path, task_id: int) -> tuple[Path, int]:
    return Path(dbp).resolve(), task_id


def hide(text: str | None) -> str | None:
    """写进笔记、事件、日志和暂停原因之前，去掉里面的领取码：看板会显示这些内容。"""
    return text and CODE.sub("（领取码已隐藏）", text)


def issue(dbp: Path, conn: sqlite3.Connection, task_id: int, given: str | None) -> str:
    """刚领取成功（claim 事件已经写进同一个事务）：生成领取码并记住。given 是调用者带来的 code：它想接回的那次领取已经结束，拒绝。"""
    if given:
        raise db.NexusError(f"{db.fmt_id(task_id)} 现在没有人持有，这个领取码已经作废，没有领取；要重新领取，请不带 code 再调用 claim_task。")
    code = "nxt_" + secrets.token_hex(16)
    conn.execute("INSERT OR REPLACE INTO claims(task_id, claim, hash) SELECT ?, MAX(id), ? FROM events WHERE task_id=? AND action='claim'",
                 (task_id, _hash(code), task_id))
    HELD[_key(dbp, task_id)] = code
    return code


def require(dbp: Path, row: sqlite3.Row | dict, agent: str, given: str | None = None) -> str | None:
    """核对调用者就是持有这个任务的会话，不是就拒绝。given 是 claim_task 带来的 code，对了就记住（接回）。
    返回领取码；最近一次领取没有领取码时返回 None。"""
    tid = db.fmt_id(row["id"])
    if row["owner"] != agent:
        raise db.NexusError(f"你（{agent}）不是 {tid} 的 owner（当前 owner={row['owner'] or '-'}）；"
                            "只有领取者能执行此操作，请先 claim_task，或用 list_tasks(scope=\"mine\") 查看自己的任务。")
    with db._read(dbp) as conn:
        saved = conn.execute("SELECT hash FROM claims WHERE task_id=? AND claim=(SELECT MAX(id) FROM events WHERE task_id=? AND action='claim')",
                             (row["id"], row["id"])).fetchone()
    code = given or HELD.get(_key(dbp, row["id"]))
    if saved is None and code is None:
        return None
    if saved is None or code is None or not secrets.compare_digest(saved["hash"], _hash(code)):
        hint = "带来的领取码不对，或者已经作废。" if given else (
            f"如果就是你领取的、只是 nexus 服务中途重启过，用 claim_task(task_id=\"{tid}\", code=\"领取时返回的领取码\") 接回。")
        raise db.NexusError(f"{tid} 这个任务由另一个 {agent} 会话持有，什么都没有改。{hint}否则请停下，由人在看板上点「释放」后再重新领取。")
    HELD[_key(dbp, row["id"])] = code = code.strip()
    return code
