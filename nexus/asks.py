"""专用密钥合并任务的条件，和「等你确认」的记录（T-136，SPEC 第 8 节「专用密钥」）。

- by_key()：密钥「提交并完成」「完成」。lacking() 列出还缺的条件，一条都不缺才执行；它在拿着提交锁时运行，和后面的提交、合并之间插不进别的提交。
  本人的合并不经过这里。
- 「等你确认」：密钥去做没有授权的事，或者合并条件不满足时，在任务库的 asks 表里留一条，看板的「待你处理」列出来，由本人照常操作或者忽略。
  页面上的「请本人处理」（T-139）走 POST /api/asks，只留这样一条，从不执行操作。
  只记固定的动作名、任务和固定的条件名，不记请求内容。同一个密钥对同一个任务做同一件事只留一条，最多 KEEP 条，挤掉最早的。
  任务上的事项记着当时最后一个事件的编号：任务有了新事件（打回、完成、同步等）就不再有效。不属于任务的，同一件事做成一次就消失。"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI
from starlette.middleware import Middleware

from nexus import auth, commit, db, integrity, merge, sync, worktree
from nexus.auto import checks
from nexus.db import VIA, Denied, NexusError
from nexus.gitops import Git

KEEP, NOTE_MIN, NOTE_MAX = 20, 10, 1000  # 每个项目最多留几条；验收说明的字数
MANUAL = re.compile(r"人工验收|manual\s+check", re.I)  # 规格里有这几个字，就要由人验收；页面上的 needsAccept 用同一条规则
CHOICE, TICK, DIFFERENT = "要由本人选择要不要重新评审", "「我已跑过全量测试」只能由本人勾选", "改动和评审通过时不一致"
NO_NOTE, REQUEST = "没有填写验收说明", "请本人处理"
ACTIONS = {  # 会记进「等你确认」的动作：名字，以及对应的接口（写法同 auth.TABLE）。auth.TABLE 里本人才能做的和要授权的都要在这里
    "commit": ("提交并完成", "/api/tasks/*/commit"), "done": ("完成", "/api/tasks/*/done"), "sync": ("同步目标分支", "/api/tasks/*/sync"),
    "clean": ("清理任务目录", "/api/tasks/*/clean"), "push": ("推送", "/api/push"), "project": ("新建项目", "/api/chat/messages/*/create_project"),
    "attach": ("添加项目", "/api/hub/attach /api/hub/create"), "workroot": ("改允许的工作根目录", "/api/hub/work-root"),
    "limits": ("改额度和限流", "/api/agents/*"), "parallel": ("改并行开关", "/api/auto/parallel"),
    "restart": ("重启看板", "/api/hub/restart"), "stop": ("关闭看板", "/api/hub/stop"),
    "language": ("改 AI 的回复语言", "/api/reply-lang"),
    "sessions": ("删除会话", "DELETE:/api/chat/groups"), "records": ("清空自动流转记录", "/api/auto/clean"),
    "keys": ("管理专用密钥", "/api/auth/keys /api/auth/keys/*/grant /api/auth/keys/*/revoke"), "logout": ("退出所有登录", "/api/auth/logout"),
    "api": ("管理 API 接入", "/api/connections /api/connections/*/edit /api/connections/*/key /api/connections/*/delete /api/connections/*/try /api/connections/use"),
}
RULES = [(action, method or "POST", re.compile(path.replace("*", "([^/]+)")))
         for action, (_, entries) in ACTIONS.items() for method, _, path in (e.rpartition(":") for e in entries.split())]
LIVE = """(task_id=0 OR CASE action WHEN 'clean' THEN EXISTS(SELECT 1 FROM task_git g JOIN tasks t ON t.id=g.task_id WHERE t.id=asks.task_id AND t.status='done')
           ELSE seen=(SELECT MAX(id) FROM events WHERE events.task_id=asks.task_id) END)"""  # 还有效的


def find(method: str, path: str) -> tuple[str, str] | None:
    """这个请求是哪个动作、哪个任务（不属于任务的是空串）；不会记进「等你确认」的返回 None。"""
    for action, m, pattern in RULES:
        if m == method and (hit := pattern.fullmatch(path)):
            return action, hit[1] if path.startswith("/api/tasks/") else ""
    return None


# ---------- 等你确认 ----------


def listing(dbp: Path) -> list[dict]:
    """只读：现在还有效的，早的在前。"""
    with db._read(dbp) as conn:
        rows = conn.execute(f"SELECT * FROM asks WHERE {LIVE} ORDER BY id").fetchall()
    return [{"id": r["id"], "via": r["via"], "action": r["action"], "name": ACTIONS[r["action"]][0] if r["action"] in ACTIONS else r["action"],
             "task": db.fmt_id(r["task_id"]) if r["task_id"] else None, "missing": r["missing"], "at": r["created_at"]} for r in rows]


def _refused(kind: str | None) -> list[str]:
    return [f"没有「{auth.GRANTS[kind]}」授权" if kind in auth.GRANTS else "只有本人能做"]


def _put(dbp: Path, action: str, tid: int, missing: list[str]) -> None:
    with db._tx(dbp) as conn:
        if tid and not conn.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
            return
        seen = conn.execute("SELECT MAX(id) FROM events WHERE task_id=?", (tid,)).fetchone()[0] or 0
        conn.execute(f"DELETE FROM asks WHERE NOT {LIVE}")
        conn.execute("INSERT INTO asks(via, action, task_id, missing, seen, created_at) VALUES (?,?,?,?,?,?) ON CONFLICT(via, action, task_id) "
                     "DO UPDATE SET missing=excluded.missing, seen=excluded.seen, created_at=excluded.created_at",
                     (VIA.get().name, action, tid, "；".join(missing), seen, db.now()))
        conn.execute("DELETE FROM asks WHERE id NOT IN (SELECT id FROM asks ORDER BY created_at DESC, id DESC LIMIT ?)", (KEEP,))


def record(dbp: Path, method: str, path: str, missing: list[str]) -> None:
    """替现在这个密钥记一条。没有对应的动作、没有这个任务的不记；写不了时照常回应请求，只在标准错误里说明。"""
    if not (found := find(method, path)) or not VIA.get():
        return
    action, task = found
    try:
        _put(dbp, action, db.parse_id(task) if task else 0, missing)
    except (NexusError, ValueError, OverflowError):  # 任务号不是编号，或者大得存不下
        return
    except sqlite3.Error as e:
        print(f"RelayTern：任务库写不了，没有记下「等你确认」（{ACTIONS[action][0]}）：{e}", file=sys.stderr)


def request(dbp: Path, git: Git, action: object, task: object) -> dict:
    """「请本人处理」（T-139）：替现在这个密钥只留一条，条件都满足也不执行。动作名、任务号不对，或者现在没有这件事可做的，拒绝。"""
    who, (name, entries) = VIA.get(), ACTIONS.get(str(action), ("", ""))
    of_task, (method, _, path) = entries.startswith("/api/tasks/"), entries.partition(" ")[0].rpartition(":")
    if why := ("「请本人处理」是给专用密钥用的，本人请直接操作" if not who else f"action 只能是 {' / '.join(ACTIONS)}" if not name else
               f"「{name}」不属于哪个任务，不要写任务号" if task is not None and not of_task else
               f"「{name}」要写明任务号，例如 T-003" if of_task and not re.fullmatch(r"(T-)?[0-9]{1,9}", str(task)) else ""):
        raise NexusError(f"{why}。没有留下「等你确认」。")
    tid, kind = 0, auth.rule(method or "POST", path)
    missing = [REQUEST] if kind in who.grants else _refused(kind)
    if of_task:
        now = db.task_detail(dbp, task)["task"]
        tid, status = now["id"], now["status"]
        if status != ("done" if action == "clean" else "approve") or action in ("clean", "sync") and not worktree.record(dbp, tid):
            raise NexusError(f"{db.fmt_id(tid)} 现在没有要{name}的（状态是 {status}），没有留下「等你确认」。")
        if action != "clean":  # 只读地看缺什么，给本人参考。同步和人工验收没有关系；验收说明是代做时才要写的
            lack, _ = lacking(dbp, git, {**now, "spec": ""} if action == "sync" else now, "done" if action == "done" else "commit", None)
            missing = [a for a, _ in lack if a != NO_NOTE] or [REQUEST]
    _put(dbp, action, tid, missing)
    return {"asks": listing(dbp)}


def drop(dbp: Path, where: str, *args: Any) -> None:
    with db._tx(dbp) as conn:
        conn.execute(f"DELETE FROM asks WHERE {where}", args)


class Watch:
    """ASGI 中间件，包在登录检查（auth.Gate）外面，看每个会改状态的请求最后的结果：没有授权被 Gate 拒绝的记一条；做成了的，去掉同一件事的事项。
    接口自己拒绝的（db.Denied）由 web.py 记。发往 /p/ 的由子看板自己记。"""

    def __init__(self, app, dbp: Path):
        self.app, self.db = app, dbp

    async def __call__(self, scope, receive, send) -> None:
        found = scope["type"] == "http" and find(scope["method"], scope["path"])
        if not found:
            return await self.app(scope, receive, send)
        method, path = scope["method"], scope["path"]
        VIA.set(None)  # 由 Gate 设成这次请求的密钥

        async def out(message) -> None:
            if message["type"] == "http.response.start":
                await asyncio.to_thread(self.look, method, path, found[0], message["status"])
            await send(message)

        await self.app(scope, receive, out)

    def look(self, method: str, path: str, action: str, status: int) -> None:
        kind, who = auth.rule(method, path), VIA.get()
        if status == 403 and who and kind != auth.ALLOW and kind not in who.grants:
            record(self.db, method, path, _refused(kind))
        elif status < 400:
            try:
                drop(self.db, "task_id=0 AND action=?", action)
            except sqlite3.Error as e:  # 事情已经做完了，照常回应
                print(f"RelayTern：任务库写不了，没有去掉「等你确认」（{ACTIONS[action][0]}）：{e}", file=sys.stderr)


def mount(app: FastAPI, dbp: Path, git: Git) -> None:
    """在 auth.mount 之前调用：先加的中间件在外层。"""
    app.user_middleware.append(Middleware(Watch, dbp=dbp))
    app.post("/api/asks")(lambda action=Body(None), task=Body(None): request(dbp, git, action, task))  # 「请本人处理」（T-139）：别的内容一律不看

    @app.post("/api/asks/{ask_id}/dismiss")
    def dismiss(ask_id: int) -> dict:  # 「忽略」，只有本人能点（auth.TABLE）。已经没有的也算成功
        drop(dbp, "id=?", ask_id)
        return {"asks": listing(dbp)}


# ---------- 密钥合并任务 ----------


def by_key(dbp: Path, git: Git, task_id: Any, action: str, body: Any) -> dict:
    """action 是 commit（提交并完成）或 done（完成）；body 是请求内容，可以是 None。提交说明用自动生成的，请求里写的不用。"""
    task, who = db.task_detail(dbp, task_id)["task"], VIA.get()
    key = db.fmt_id(task["id"])

    def check() -> str | None:
        """拿到锁以后调用：不缺条件时返回要记进历史的验收说明，不用人工验收的是 None。"""
        now = db.task_detail(dbp, task_id)["task"]
        if now["status"] == "done":
            raise NexusError(f"{key} 已经完成，不用再做，什么都没做。")
        missing, note = lacking(dbp, git, now, action, body)
        if missing:
            raise Denied(f"{key} 现在不能由「{who.name}」{ACTIONS[action][0]}，什么都没做。还缺：\n· " + "\n· ".join(f"{a}：{b}" if b else a for a, b in missing),
                         [a for a, _ in missing])
        return note

    try:
        if action == "commit":
            return merge.commit_done(dbp, git, task_id, commit.message(task), False, check)
        return merge.done(dbp, git, task_id, check=check)
    except integrity.Mismatch as e:  # 提交以后才看出来的（例如提交钩子改了内容）。「仍然完成」只有本人能选
        raise Denied(str(e), [DIFFERENT]) from None


def lacking(dbp: Path, git: Git, task: dict, action: str, body: Any) -> tuple[list[tuple[str, str]], str | None]:
    """只读：密钥合并 task 还缺哪些条件，[(固定的条件名, 具体情况)]；另返回验收说明，规格里没有「人工验收」（英文是 Manual check）的是 None。只有条件名会记进「等你确认」。"""
    out: list[tuple[str, str]] = []
    if getattr(body, "force", False):
        out.append(("强行完成只有本人能做", ""))
    if getattr(body, "tests_confirmed", False):
        out.append((TICK, ""))
    if task["status"] != "approve":
        out.append(("不是待人工确认", f"现在是 {task['status']}，内容和测试要等评审通过以后再看"))
    else:
        try:
            out += _content(dbp, git, task, action)
        except (NexusError, OSError) as e:
            out.append(("查不了能不能合并", str(e)))
    if not MANUAL.search(task["spec"]):
        return out, None
    note = getattr(body, "acceptance", None)
    note = note.strip() if isinstance(note, str) else ""
    if "accept" not in VIA.get().grants:
        out.append((f"没有「{auth.GRANTS['accept']}」授权", "规格里有「人工验收」，请本人验收，或者在设置页打开授权"))
    if not NOTE_MIN <= len(note) <= NOTE_MAX:
        out.append((NO_NOTE, f"acceptance 里写清楚做了哪些检查、结果是什么，{NOTE_MIN} 到 {NOTE_MAX} 字（现在 {len(note)} 字）"))
    return out, note


def _content(dbp: Path, git: Git, task: dict, action: str) -> list[tuple[str, str]]:
    """待人工确认的任务：内容、测试、能不能提交和合并。不看 merge._ready 记下的就绪提交：本人确认过「仍然完成」的，密钥不能接着用。"""
    out, raw, at = [], task["approve_manifest"], worktree.git_for(dbp, git, task["id"])
    dirty, info = at.dirty(), sync.preview(dbp, git, task["id"])
    if not raw:
        bad = [integrity.NO_MANIFEST]
    else:
        bad = integrity.drift(at, raw) if dirty else [i["path"] or i["reason"] for i in integrity.verify(at, raw, at.head())]
    if bad:
        out.append((DIFFERENT, commit._names(bad)))
    if not checks.passed(dbp, at, task):
        out.append(("没有全量测试通过的结果", "要有对应现在这份清单、按已提交的 [tests] 运行的结果"))
    if action == "done" and dirty:
        out.append(("内容还没有提交", "请改用「提交并完成」"))
    elif not bad and info["problems"] and (action == "commit" or info.get("committed")):
        out.append(("现在不能提交", "；".join(info["problems"])))
    result, blockers = info.get("sync", {}).get("result"), info.get("merge", {}).get("problems", [])
    if result == sync.CHOOSE:
        out.append((CHOICE, f"目标分支改了规则文件：{commit._names(info['sync']['rules'])}"))
    elif result not in (None, sync.NONE):
        out.append(("要先同步目标分支", f"目标分支 {info['merge']['target']} 有 {info['sync']['count']} 个新提交"))
    if rest := blockers[1:] if result not in (None, sync.NONE) else blockers:  # 要同步时第一条说的就是同步（merge._blockers）
        out.append(("现在不能合并", "；".join(rest)))
    return out
