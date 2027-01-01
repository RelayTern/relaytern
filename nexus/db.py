"""数据库 schema、连接与全部状态迁移函数（写库的唯一入口）。

对应 SPEC.md 第 4 节（数据库）和第 5 节（状态机）。web 与 mcp 都只通过本模块写库。
需要 git 信息的迁移通过参数接收一个 git 操作对象（见 GitOps 协议），方便测试替换。
"""

from __future__ import annotations

import sqlite3
import sys
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, NamedTuple, Protocol

from nexus import claims, reply  # 和它们互相导入：两边都只在函数里用对方
from nexus.config import AGENTS

HUMAN, NEXUS = "human", "nexus"  # 不是 agent 的 actor：人在看板上操作，或 Nexus 自己（全量测试失败时退回）
STATUSES = ("todo", "doing", "review", "reviewing", "approve", "done", "blocked")
IN_FLIGHT = ("doing", "review", "reviewing", "approve")
NOTE_MAX, FINDING_MAX = 4000, 8000  # agent 的一条笔记；全量测试失败时的返工意见
RETEST = "要重新测试"  # 事件 sync 的说明里有这几个字，就是同步以后换了新清单、要重测（nexus/sync.py 写，must_test 读）

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  spec TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'todo',
  owner TEXT,
  implementers TEXT NOT NULL DEFAULT '',
  base_commit TEXT,
  has_wip INTEGER NOT NULL DEFAULT 0,
  review_fp TEXT,
  done_commit TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  claimed_at TEXT, last_seen_at TEXT,
  approve_manifest TEXT
);
CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL REFERENCES tasks(id),
  agent TEXT NOT NULL, kind TEXT NOT NULL,
  body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, actor TEXT NOT NULL,
  action TEXT NOT NULL, from_status TEXT, to_status TEXT, detail TEXT, created_at TEXT NOT NULL, via TEXT
);
CREATE TABLE IF NOT EXISTS agents(name TEXT PRIMARY KEY, last_seen_at TEXT, limited_until TEXT, memo TEXT);
CREATE TABLE IF NOT EXISTS waiting(
  prerequisite INTEGER REFERENCES tasks(id), successor INTEGER REFERENCES tasks(id),
  PRIMARY KEY(prerequisite, successor)
);
CREATE TABLE IF NOT EXISTS task_git(  -- 任务的独立目录（T-101）；没有记录的任务就是在主目录里做
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id), worktree TEXT NOT NULL, branch TEXT NOT NULL, target TEXT NOT NULL,
  sync_commit TEXT NOT NULL, ready_commit TEXT, repo TEXT, issue INTEGER, pr INTEGER, remote_branch TEXT, pushed_head TEXT, pr_seen TEXT
);
CREATE TABLE IF NOT EXISTS syncing(task_id INTEGER PRIMARY KEY REFERENCES tasks(id), since TEXT NOT NULL);  -- 正在「同步规则」的任务（T-113）
CREATE TABLE IF NOT EXISTS claims(  -- 领取码（T-137，nexus/claims.py），只存哈希。不放在 tasks 里：看板和 list_tasks 会读出 tasks 的所有列
  task_id INTEGER PRIMARY KEY REFERENCES tasks(id), claim INTEGER NOT NULL, hash TEXT NOT NULL  -- claim：属于哪一次领取，即那条 claim 事件的编号
);
CREATE TABLE IF NOT EXISTS asks(  -- 「等你确认」（T-136，nexus/asks.py）：专用密钥没做成、要由本人来做的事。task_id 是 0 表示不属于任务
  id INTEGER PRIMARY KEY AUTOINCREMENT, via TEXT NOT NULL, action TEXT NOT NULL, task_id INTEGER NOT NULL, missing TEXT NOT NULL,
  seen INTEGER NOT NULL, created_at TEXT NOT NULL, UNIQUE(via, action, task_id)  -- seen：记下时这个任务最后一个事件的编号
);
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);  -- 这个项目的设置（T-153，nexus/reply.py）：现在只有 AI 的回复语言
"""


class NexusError(Exception):
    """业务错误：消息为中文，写明原因和下一步该怎么做。"""


class Moved(NexusError):
    """任务目录不见了、被换掉或不在任务分支上（nexus/worktree.py 的 git_for）。"""


class Denied(NexusError):
    """专用密钥不能做这件事，要由本人来做（T-135）。看板返回 403，并把 missing（缺的条件，只有固定的名字）记进「等你确认」（T-136）。"""

    def __init__(self, message: str, missing: list[str]):
        super().__init__(message)
        self.missing = missing


class Who(NamedTuple):
    """谁在操作看板，由 nexus/auth.py 判断。"""

    id: int  # 0 是本人，其他是专用密钥
    name: str
    grants: tuple[str, ...]
    renew: bool = False  # 刚更新了登录状态的使用时间，要重新发一次 Cookie


VIA: ContextVar[Who | None] = ContextVar("via", default=None)  # 这次请求是哪个专用密钥发的；本人操作、MCP 服务和自动流转都是 None


def me() -> dict | None:
    """给页面：这次是哪个专用密钥，有哪些授权。页面据此显示名字、标出没有授权的按钮；本人是 None。"""
    return (who := VIA.get()) and {"name": who.name, "grants": list(who.grants)}


class GitOps(Protocol):
    """db 需要的只读 git 操作（nexus.gitops.Git 是正式实现）。"""

    def head(self) -> str: ...
    def dirty(self) -> bool: ...
    def fingerprint(self) -> str: ...
    def snapshot(self) -> str: ...
    def changes(self, base: str) -> dict[str, str]: ...
    def change(self, base: str, rel: str, status: str) -> tuple[str, str]: ...
    def handoff_packet(self, task: dict, notes: list[dict]) -> str: ...
    def render_task(self, task: dict, notes: list[dict], words: dict[str, str]) -> Path: ...


# ---------- 基础工具 ----------


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fmt_id(task_id: int) -> str:
    return f"T-{task_id:03d}"


def parse_id(value: Any) -> int:
    s = str(value).strip().upper()
    if s.startswith("T-"):
        s = s[2:]
    if not s.isdigit() or int(s) <= 0:
        raise NexusError(f"任务编号 {value!r} 无效；请用 \"T-003\" 或 \"3\" 这样的写法。")
    return int(s)


def connect(db: Path, ro: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=ro" if ro else db, uri=ro, isolation_level=None, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode" + ("" if ro else "=WAL"))  # 只读连接（查询、GET）：库不存在时报错不新建，journal_mode 只查不改
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _read(db: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(db, ro=True)) as conn:
        yield conn


@contextmanager
def _tx(db: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect(db)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def init_db(db: Path) -> None:
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(db)) as conn:
        conn.executescript(SCHEMA)
    with _tx(db) as conn:  # 旧库升级：补上 approve_manifest 列（T-033）和 via 列（T-135），原有数据不变
        for table, column in (("tasks", "approve_manifest"), ("events", "via")):
            if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")


def _check_agent(agent: str) -> None:
    if agent not in AGENTS:
        raise NexusError(f"未知身份 {agent!r}；NEXUS_AGENT 只能是 {' / '.join(AGENTS)} 之一，请检查 MCP 配置。")


def _text(value: str | None, what: str, limit: int | None = None) -> str:
    value = (value or "").strip()
    if not value:
        raise NexusError(f"{what}不能为空；请补充内容后重试。")
    if limit is not None and len(value) > limit:
        raise NexusError(f"{what}超过 {limit} 字（当前 {len(value)} 字）；请精简，或拆成多条。")
    return value


def _task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise NexusError(f"任务 {fmt_id(task_id)} 不存在；请用 list_tasks(scope=\"all\") 查看现有任务。")
    return row


def _git_for(db: Path, git: GitOps, task_id: int) -> GitOps:
    """任务在哪个目录里做，就用哪个目录的 git（T-104）；没有任务目录的任务原样返回传入的。"""
    from nexus import worktree  # worktree 依赖本模块，不能在开头导入
    return worktree.git_for(db, git, task_id)


def _implementers(row: sqlite3.Row | dict) -> list[str]:
    return [a for a in row["implementers"].split(",") if a]


def _event(conn, task_id, actor, action, frm=None, to=None, detail=None) -> None:
    """via 是代人操作的专用密钥的名字（T-135），这时 actor 仍是 human；本人操作的、agent 和 Nexus 自己的事件都是空。"""
    who = VIA.get() if actor == HUMAN else None
    conn.execute(
        "INSERT INTO events(task_id, actor, action, from_status, to_status, detail, created_at, via) VALUES (?,?,?,?,?,?,?,?)",
        (task_id, actor, action, frm, to, claims.hide(detail), now(), who and who.name),
    )


def log(db: Path, action: str, detail: str) -> None:
    """记一条不属于某个任务的人工事件：专用密钥和授权的变化，密钥用授权做的操作（nexus/auth.py）。"""
    try:
        with _tx(db) as conn:
            _event(conn, None, HUMAN, action, detail=detail)
    except sqlite3.Error as e:
        print(f"RelayTern：任务库写不了，没有记下「{detail}」：{e}", file=sys.stderr)
        raise NexusError(f"任务库写不了（{type(e).__name__}），没有记下「{detail}」，请稍后重试。") from None


def _note(conn, task_id: int, agent: str, kind: str, body: str) -> None:
    conn.execute(
        "INSERT INTO notes(task_id, agent, kind, body, created_at) VALUES (?,?,?,?,?)",
        (task_id, agent, kind, claims.hide(body), now()),
    )


def _move(conn, row: sqlite3.Row, to: str, actor: str, action: str, detail: str | None = None, **fields) -> None:
    """带条件的状态迁移：status 与 owner 都必须仍是读到的值，rowcount 必须为 1；同事务写 events。"""
    fields = {"status": to, "updated_at": now(), **fields}
    sets = ", ".join(f"{k}=?" for k in fields)
    cur = conn.execute(
        f"UPDATE tasks SET {sets} WHERE id=? AND status=? AND owner IS ?",
        (*fields.values(), row["id"], row["status"], row["owner"]),
    )
    if cur.rowcount != 1:
        raise NexusError(f"{fmt_id(row['id'])} 的状态刚被其他操作改变；请重新 list_tasks 查看后再试。")
    _event(conn, row["id"], actor, action, row["status"], to, detail)


def _require(row: sqlite3.Row, *statuses: str, doing: str) -> None:
    if row["status"] not in statuses:
        raise NexusError(
            f"{fmt_id(row['id'])} 当前状态为 {row['status']}，不能{doing}（需要 {' / '.join(statuses)}）；请刷新看板确认状态。"
        )


def _load(db: Path, task_id: int) -> tuple[dict, list[dict]]:
    with _read(db) as conn:
        task = dict(_task(conn, task_id))
        notes = [dict(r) for r in conn.execute("SELECT * FROM notes WHERE task_id=? ORDER BY created_at, id", (task_id,))]
    return task, notes


def is_stale(task: dict, stale_min: int, at: datetime | None = None) -> bool:
    if not task.get("owner") or not task.get("last_seen_at"):
        return False
    at = at or datetime.now(timezone.utc)
    return at - datetime.fromisoformat(task["last_seen_at"]) > timedelta(minutes=stale_min)


# ---------- 创建 / 查询 ----------


def create_task(db: Path, title: str, spec: str, actor: str = HUMAN) -> int:
    return create_batch(db, {"single": (title, spec, [])}, actor)["single"]


def create_batch(db: Path, tasks: dict[str, tuple[str, str, list[str]]], actor: str = HUMAN, sources: tuple[str, ...] = ()) -> dict[str, int]:
    """同一事务分配实际编号、登记尚未完成的前置任务，允许前向引用。sources 是群聊导入的来源行（H6b）的中文和英文写法：已有任务的
    规格以其中一种结尾就是同一条消息导入过，整个拒绝；检查与建任务在同一事务里。"""
    ids, ts = {}, now()
    with _tx(db) as conn:
        if sources and (old := [fmt_id(r["id"]) for r in conn.execute("SELECT id, spec FROM tasks ORDER BY id") if r["spec"].endswith(sources)]):
            raise NexusError(f"这条消息已经导入过（{'、'.join(old)}），同一条消息只能导入一次，这次什么都没建。")
        for key, (title, spec, deps) in tasks.items():
            status = "blocked" if deps else "todo"
            ids[key] = conn.execute("INSERT INTO tasks(title,spec,status,created_at,updated_at) VALUES (?,?,?,?,?)",
                                    (_text(title, "标题"), _text(spec, "规格"), status, ts, ts)).lastrowid
            _event(conn, ids[key], actor, "create", None, status)
        for key, (_, _, deps) in tasks.items():
            conn.executemany("INSERT INTO waiting VALUES (?,?)", [(ids[d], ids[key]) for d in deps])
    return ids


def unstarted(task: dict | sqlite3.Row) -> bool:  # 启用任务目录后，只有这样的任务可以建任务目录（T-107）：待领取、从没被领取过、没有遗留改动
    return task["status"] == "todo" and not task["implementers"] and not task["has_wip"]


def set_task_git(db: Path, task_id: Any, row: tuple[str, str, str, str] | str | None, new: bool = False) -> None:
    """登记任务的独立目录（worktree、branch、target、sync_commit），None 删除记录，只由 nexus/worktree.py 调用；字符串是就绪提交，由 nexus/merge.py 记下，空串是清掉它（nexus/sync.py）。"""
    with _tx(db) as conn:
        tid = (task := _task(conn, parse_id(task_id)))["id"]
        if new and not unstarted(task):  # 准备工作目录：在同一个事务里检查，不会和领取、阻塞撞上
            why = task["status"] + "，已经领取过" * bool(task["implementers"]) + "，有遗留改动" * bool(task["has_wip"])
            raise NexusError(f"{fmt_id(tid)} 不能准备工作目录（现在是 {why}）：只有待领取、从没被领取过的任务可以，已经开始做的仍在主目录做完。")
        if row is None:
            conn.execute("DELETE FROM task_git WHERE task_id=?", (tid,))
        elif isinstance(row, str):
            conn.execute("UPDATE task_git SET ready_commit=NULLIF(?, '') WHERE task_id=?", (row, tid))
        else:
            conn.execute("INSERT INTO task_git(task_id, worktree, branch, target, sync_commit) VALUES (?,?,?,?,?)", (tid, *row))


def touch_agent(db: Path, agent: str) -> None:
    """每次工具调用都执行：更新 agents.last_seen_at，以及该 agent 名下任务的 last_seen_at。"""
    _check_agent(agent)
    ts = now()
    with _tx(db) as conn:
        conn.execute(
            "INSERT INTO agents(name, last_seen_at) VALUES (?,?) ON CONFLICT(name) DO UPDATE SET last_seen_at=excluded.last_seen_at",
            (agent, ts),
        )
        conn.execute("UPDATE tasks SET last_seen_at=? WHERE owner=?", (ts, agent))


def list_tasks(db: Path, agent: str, scope: str = "available", stale_min: int = 45) -> list[dict]:
    if scope not in ("available", "mine", "all"):
        raise NexusError(f"scope={scope!r} 无效；只能是 available、mine 或 all。")
    with _read(db) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id")]
        blocked = {r["id"]: r for r in rows if r["status"] == "blocked"}
        for sid, pid in conn.execute("SELECT successor, prerequisite FROM waiting ORDER BY prerequisite"):
            if sid in blocked:
                blocked[sid].setdefault("waiting_for", []).append(fmt_id(pid))
    if scope == "mine":
        rows = [r for r in rows if r["owner"] == agent]
    elif scope == "available":
        busy = any(r["status"] in IN_FLIGHT for r in rows)
        rows = [
            r for r in rows
            if (r["status"] == "todo" and not busy) or (r["status"] == "review" and agent not in _implementers(r))
        ]
    for r in rows:
        r["stale"] = is_stale(r, stale_min)
    return rows


def task_detail(db: Path, task_id: Any, git: GitOps | None = None) -> dict:
    tid = parse_id(task_id)
    task, notes = _load(db, tid)
    with _read(db) as conn:
        events = [dict(r) for r in conn.execute("SELECT * FROM events WHERE task_id=? ORDER BY id", (tid,))]
    packet = None
    if git is not None:
        try:
            packet = _git_for(db, git, tid).handoff_packet(task, notes)
        except NexusError as e:
            packet = f"（交接包生成失败：{e}）"
    return {"task": task, "notes": notes, "events": events, "packet": packet}


def active_limit_until(db: Path, name: str) -> str | None:
    with _read(db) as conn:
        row = conn.execute("SELECT limited_until FROM agents WHERE name=?", (name,)).fetchone()
    from nexus.auto import globals as shared  # H3：看板登记过的任务库还要看全局限流，取更晚的那个（已过期的忽略）
    g = shared.limits_of(db).get(name, {}).get("until")
    live = {u: at for u in (row and row["limited_until"], g)
            if u and (at := datetime.fromisoformat(u).astimezone()) > datetime.now(timezone.utc)}  # 没有时区的按本机时间
    return max(live, key=live.get) if live else None


def set_agent_limit(db: Path, name: str, limited_until: str | None, memo: str | None) -> None:
    _check_agent(name)
    limited_until = (limited_until or "").strip() or None
    if limited_until:
        try:
            datetime.fromisoformat(limited_until)
        except ValueError:
            raise NexusError(f"limited_until={limited_until!r} 不是 ISO8601 时间；请用 2026-01-31T18:00:00+00:00 这样的格式，或留空。") from None
    with _tx(db) as conn:
        conn.execute(
            "INSERT INTO agents(name, limited_until, memo) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET limited_until=excluded.limited_until, memo=excluded.memo",
            (name, limited_until, (memo or "").strip() or None),
        )
        _event(conn, None, HUMAN, "agent_limit", detail=f"{name} limited_until={limited_until or '-'}")
    from nexus.auto import globals as shared  # H3：同时写全局限流（清空时一起清空）
    shared.set_limit(db, name, limited_until, memo)


# ---------- agent 迁移 ----------


def claim(db: Path, git: GitOps, agent: str, task_id: Any, code: str | None = None) -> dict:
    """执行 T1 或 T4，或让当前持有者取回交接包（进程重启过的要带领取码 code，T-137）。返回 {task, role, packet, code}，
    升级前领取的没有领取码，code 是 None；有任务目录时另有 workdir（指向那个目录的 Git）。"""
    _check_agent(agent)
    tid = parse_id(task_id)
    with _tx(db) as conn:
        row = _task(conn, tid)
        if row["status"] in ("todo", "review") and syncing(db, tid):  # 和 hold_sync 都在写事务里：同时发生时只有一方成功
            raise NexusError(f"{fmt_id(tid)} 正在同步规则，现在不能领取，请等它结束。一直不结束多半是看板中途退出过，请让人在看板上再点一次「同步规则」。")
        main, git = git, _git_for(db, git, tid)
        own = git is not main  # 有自己的任务目录：只看那里干不干净，从同步点算起
        status = row["status"]
        ts = now()
        if row["owner"] == agent and status in ("doing", "reviewing"):
            code = claims.require(db, row, agent, code)
            _event(conn, tid, agent, "reclaim", status, status)
            role = "implementer" if status == "doing" else "reviewer"
        elif status == "todo":
            q = ",".join("?" * len(IN_FLIGHT))
            busy = conn.execute(f"SELECT id, status FROM tasks WHERE status IN ({q}) LIMIT 1", IN_FLIGHT).fetchone()
            if busy:
                raise NexusError(
                    f"已有在途任务 {fmt_id(busy['id'])}（{busy['status']}）；MVP 同时只允许一个在途任务，"
                    "请等它完成，或先去评审它（list_tasks 查看）。"
                )
            from nexus import flow  # 和 worktree 一样依赖本模块
            if not own and not row["implementers"] and flow.current(main).worktree:
                raise NexusError(f"{fmt_id(tid)} 还没有工作目录，不能领取；请让人在看板的任务卡上点「准备工作目录」，建好后再领取。")
            if not row["has_wip"] and git.dirty():
                raise NexusError(
                    f"{f'任务目录 {git.project} 里' if own else '工作区'}有未提交的改动，而本任务没有遗留的 WIP；请让人工先 commit 或清理工作区后再领取。"
                )
            impl = _implementers(row)
            if agent not in impl:
                impl.append(agent)
            _move(conn, row, "doing", agent, "claim", owner=agent,
                  base_commit=git.sync if own else row["base_commit"] or git.head(), implementers=",".join(impl), claimed_at=ts, last_seen_at=ts)
            role = "implementer"
        elif status == "review":
            if agent in _implementers(row):
                raise NexusError(
                    f"你（{agent}）参与过 {fmt_id(tid)} 的实现，不能评审自己的任务；请换另一家 agent 来评审。"
                )
            _move(conn, row, "reviewing", agent, "claim", owner=agent, review_fp=git.fingerprint(),
                  claimed_at=ts, last_seen_at=ts)
            role = "reviewer"
        else:
            raise NexusError(
                f"{fmt_id(tid)} 当前状态为 {status}，不能领取；只有 todo 或 review 的任务可以领取，请用 list_tasks 查看。"
            )
        if row["owner"] is None:  # 新的一次领取，不是取回交接包
            code = claims.issue(db, conn, tid, code)
    task, notes = _load(db, tid)
    try:
        packet = git.handoff_packet(task, notes)
    except NexusError as e:
        packet = f"（交接包生成失败：{e}）"
    return {"task": task, "role": role, "packet": packet, "code": code, **({"workdir": git} if own else {})}


def view_change(db: Path, git: GitOps, agent: str, task_id: Any, path: str | None, code: str | None = None) -> tuple[str, str, str]:
    """claim_task 带 path（T-110）：当前持有者看改动清单里的一个文件，返回（状态，完整差异或全文，看不到内容的原因）。
    只读：不领取，不改状态，不记事件。"""
    _check_agent(agent)
    task = _load(db, parse_id(task_id))[0]
    claims.require(db, task, agent, code)
    _require(task, "doing", "reviewing", doing="查看改动")
    git = _git_for(db, git, task["id"])
    base = git.sync or task["base_commit"]
    if (status := git.changes(base).get(path)) is None:
        raise NexusError(f"改动清单里没有 {path!r}，没有读取，也没有领取任务；path 必须和交接包「改动清单」里的写法完全相同，page 要和 path 一起用。")
    return status, *git.change(base, path, status)


def submit(db: Path, git: GitOps, agent: str, task_id: Any, summary: str,
           verdict: str | None = None, findings: str | None = None) -> dict:
    """doing 时执行 T2；reviewing 时执行 T6（pass）或 T7（fail）。指纹不一致时拒绝并记录 tamper。"""
    _check_agent(agent)
    tid = parse_id(task_id)
    summary = _text(summary, "summary")
    tamper: NexusError | None = None
    with _tx(db) as conn:
        row = _task(conn, tid)
        claims.require(db, row, agent)
        try:
            git = _git_for(db, git, tid)
        except Moved as e:
            if row["status"] != "reviewing":
                raise
            _event(conn, tid, agent, "tamper", "reviewing", "reviewing", f"verdict={verdict}")
            tamper = NexusError(f"评审期间任务目录发生了变化，本次提交被拒绝，{fmt_id(tid)} 保持 reviewing：{e}")
        if tamper:
            pass  # 出了事务再抛，保留上面的事件
        elif row["status"] == "doing":
            if verdict is not None:
                raise NexusError("实现阶段提交时 verdict 必须为空；verdict 只在评审时使用。请去掉 verdict 后重试。")
            _note(conn, tid, agent, "summary", summary)
            _move(conn, row, "review", agent, "submit", owner=None, has_wip=int(git.dirty()))
        elif row["status"] == "reviewing":
            if verdict not in ("pass", "fail"):
                raise NexusError("评审提交必须带 verdict=\"pass\" 或 verdict=\"fail\"；请补上后重试。")
            if verdict == "fail":
                findings = _text(findings, "verdict=fail 时 findings ")
            same = git.fingerprint() == row["review_fp"]
            manifest = None
            if same and verdict == "pass":  # 生成清单后再算一次指纹，防止生成期间工作区被改（T-033）
                from nexus import integrity
                manifest = integrity.dumps(integrity.manifest(git))
                same = git.fingerprint() == row["review_fp"]
            if not same:
                _event(conn, tid, agent, "tamper", "reviewing", "reviewing", f"verdict={verdict}")
                tamper = NexusError(
                    f"评审期间工作区发生了变化（指纹与领取时不一致），本次提交被拒绝，{fmt_id(tid)} 保持 reviewing。"
                    "评审者不能修改任何文件；请停止操作并通知人工处理，或调用 handoff_task 交还。"
                )
            elif verdict == "pass":
                _note(conn, tid, agent, "summary", summary)
                _move(conn, row, "approve", agent, "review_pass", owner=None, approve_manifest=manifest)
            else:
                _note(conn, tid, agent, "summary", summary)
                _note(conn, tid, agent, "finding", findings)
                _move(conn, row, "todo", agent, "review_fail", owner=None, review_fp=None, has_wip=int(git.dirty()))
        else:
            _require(row, "doing", "reviewing", doing="提交")
    if tamper:
        raise tamper
    task, notes = _load(db, tid)
    if task["status"] == "approve":
        git.render_task(task, notes, reply.words(db))
    return task


def fail_tests(db: Path, git: GitOps, task_id: Any, manifest: str, findings: str) -> dict:
    """T11（approve→todo）：评审通过后的全量测试失败，与评审不通过一样退回返工。只由 nexus/auto/checks.py 调用，没有对应的
    MCP 工具和看板接口；测试的必须是现在这份评审清单。"""
    tid = parse_id(task_id)
    with _tx(db) as conn:
        row = _task(conn, tid)
        _require(row, "approve", doing="按全量测试失败退回")
        if row["approve_manifest"] != manifest:
            raise NexusError(f"{fmt_id(tid)} 的评审清单在测试期间变了，这次测试结果作废。")
        git = _git_for(db, git, tid)
        _note(conn, tid, NEXUS, "finding", _text(findings, "测试失败说明", FINDING_MAX))
        _move(conn, row, "todo", NEXUS, "test_fail", owner=None, review_fp=None, approve_manifest=None, has_wip=int(git.dirty()))
    return _load(db, tid)[0]


def add_note(db: Path, agent: str, task_id: Any, text: str) -> int:
    _check_agent(agent)
    tid = parse_id(task_id)
    text = _text(text, "笔记内容", NOTE_MAX)
    with _tx(db) as conn:
        claims.require(db, _task(conn, tid), agent)
        _note(conn, tid, agent, "note", text)
        conn.execute("UPDATE tasks SET last_seen_at=? WHERE id=?", (now(), tid))
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def handoff(db: Path, git: GitOps, actor: str, task_id: Any, reason: str, *, expected_claim: int | None = None) -> dict:
    """T3（doing→todo）或 T5（reviewing→review）。actor 为 owner 或 human（人工释放）。"""
    tid = parse_id(task_id)
    reason = _text(reason, "交接原因")
    with _tx(db) as conn:
        row = _task(conn, tid)
        if expected_claim is not None and expected_claim != conn.execute(
                "SELECT MAX(id) FROM events WHERE task_id=?", (tid,)).fetchone()[0]:
            raise NexusError(f"{fmt_id(tid)} 的领取状态已变化，请刷新看板。")
        if actor != HUMAN:
            _check_agent(actor)
            claims.require(db, row, actor)
        if row["status"] == "doing":
            git = _git_for(db, git, tid)
            _note(conn, tid, actor, "handoff", reason)
            _note(conn, tid, actor, "snapshot", git.snapshot())
            _move(conn, row, "todo", actor, "handoff", reason, owner=None, has_wip=int(git.dirty()))
        elif row["status"] == "reviewing":
            _note(conn, tid, actor, "handoff", reason)
            _move(conn, row, "review", actor, "handoff", reason, owner=None, review_fp=None)
        else:
            _require(row, "doing", "reviewing", doing="交接/释放")
    return _load(db, tid)[0]


# ---------- 人工操作（actor='human'） ----------


def release(db: Path, git: GitOps, task_id: Any, reason: str = "人工释放") -> dict:
    return handoff(db, git, HUMAN, task_id, reason)


def recount(db: Path, task_id: Any) -> None:
    with _tx(db) as conn:  # 任务因 AI 连续交还暂停以后，人点了「继续」（T-155）：从这条事件起重新数，状态不变
        row = _task(conn, parse_id(task_id))
        _event(conn, row["id"], HUMAN, "resume", row["status"], row["status"])


def block(db: Path, git: GitOps, task_id: Any, reason: str | None = None) -> dict:
    """T10：从在途状态进入 blocked 时记录 has_wip=dirty，unblock 后才能被重新领取。"""
    tid = parse_id(task_id)
    with _tx(db) as conn:
        row = _task(conn, tid)
        if row["status"] in ("done", "blocked"):
            raise NexusError(f"{fmt_id(tid)} 当前状态为 {row['status']}，不能再标记为 blocked。")
        wip = {"has_wip": int(_git_for(db, git, tid).dirty())} if row["status"] in IN_FLIGHT else {}
        _move(conn, row, "blocked", HUMAN, "block", reason, owner=None, approve_manifest=None, **wip)
    return _load(db, tid)[0]


def unblock(db: Path, task_id: Any) -> dict:
    tid = parse_id(task_id)
    with _tx(db) as conn:
        row = _task(conn, tid)
        _require(row, "blocked", doing="解除阻塞")
        if conn.execute("SELECT 1 FROM waiting WHERE successor=?", (tid,)).fetchone():
            raise NexusError("还有未完成的前置任务，完成后会自动解除阻塞。")
        _move(conn, row, "todo", HUMAN, "unblock", owner=None)
    return _load(db, tid)[0]


def mark_done(db: Path, git: GitOps, task_id: Any, force: bool = False, merged: str | None = None, accept: str | None = None) -> dict:
    """T8：工作区必须干净；再拿提交 H 核对评审通过时的清单。不一致时拒绝（Mismatch → 409），人确认后 force=True 仍然完成，记为
    done_unverified。force 不能跳过「工作区干净」检查。有任务目录时由 nexus/merge.py 调用：git 指向任务目录，merged 是合并提交。
    accept 是专用密钥代做人工验收的说明（T-136），在同一个事务里另记一条事件，via 是代做的密钥。"""
    from nexus import integrity
    tid = parse_id(task_id)
    with _tx(db) as conn:
        row = _task(conn, tid)
        _require(row, "approve", doing="标记完成")
        if git.dirty():
            raise NexusError(f"工作区还有未提交的改动；请先人工 git commit {fmt_id(tid)} 的改动，再点\"完成\"。")
        head = git.head()
        bad = integrity.verify(git, row["approve_manifest"], head)
        if bad and not force:
            raise integrity.Mismatch(f"{fmt_id(tid)} 的提交内容和评审通过时不一致（{len(bad)} 处）；"
                                     "请核对后再决定是否「仍然完成（记为未核对）」。", bad)
        action, detail = ("done_unverified", integrity.describe(bad)) if bad else ("done", "已核对")
        if accept:
            _event(conn, tid, HUMAN, "accept", row["status"], row["status"], accept)
        _move(conn, row, "done", HUMAN, action, detail, done_commit=merged or head, has_wip=0)
        successors = conn.execute("DELETE FROM waiting WHERE prerequisite=? RETURNING successor", (tid,)).fetchall()
        for (sid,) in successors:
            if not conn.execute("SELECT 1 FROM waiting WHERE successor=?", (sid,)).fetchone():
                _move(conn, _task(conn, sid), "todo", HUMAN, "unlock", f"前置任务完成，自动解锁：{fmt_id(tid)}")
    return _load(db, tid)[0]


def synced(db: Path, was: dict, old: str, sync: str, manifest: str | None, detail: str) -> dict:
    """T13、T14（T-111）：目标分支已经合进任务分支，在同一个事务里换掉同步点、清单和状态。manifest 是新清单，任务留在 approve；
    None 表示要重新评审，回到 review。只由 nexus/sync.py 调用；was、old 是它开始时读到的任务和同步点，期间变过就什么都不改。"""
    with _tx(db) as conn:
        row = _task(conn, was["id"])
        _require(row, "approve", doing="同步目标分支或重新评审")
        moved = conn.execute("UPDATE task_git SET sync_commit=?, ready_commit=NULL WHERE task_id=? AND sync_commit=?", (sync, row["id"], old)).rowcount
        if moved != 1 or row["approve_manifest"] != was["approve_manifest"]:
            raise NexusError(f"{fmt_id(row['id'])} 的同步点或评审清单刚被其他操作改变，任务没有更新；请刷新看板后再试，会接着做。")
        if manifest:
            _move(conn, row, "approve", HUMAN, "sync", detail, approve_manifest=manifest)
        else:
            _move(conn, row, "review", HUMAN, "resync", detail, owner=None, review_fp=None, approve_manifest=None, has_wip=0)
    return _load(db, was["id"])[0]


def syncing(db: Path, task_id: Any) -> bool:  # 正在「同步规则」（T-113），或者上次断了、还没接着做完：不能领取，自动流转也不调起
    with _read(db) as conn:
        return conn.execute("SELECT 1 FROM syncing WHERE task_id=?", (parse_id(task_id),)).fetchone() is not None


def hold_sync(db: Path, task_id: Any, on: bool = True) -> None:
    """「同步规则」开始前占住任务，on=False 放开。没有 agent 持有的任务才能占住。和 rules_synced 都只由 nexus/sync.py 调用。"""
    with _tx(db) as conn:
        row = _task(conn, parse_id(task_id))
        conn.execute("DELETE FROM syncing WHERE task_id=?", (row["id"],))
        if on:
            _require(row, "todo", "review", doing="同步规则")
            conn.execute("INSERT INTO syncing VALUES (?,?)", (row["id"], now()))


def rules_synced(db: Path, task_id: Any, old: str, sync: str, detail: str) -> None:
    """「同步规则」合并好了：在同一个事务里更新同步点和 base_commit，并放开任务。状态不变。"""
    with _tx(db) as conn:
        row = _task(conn, parse_id(task_id))
        if conn.execute("UPDATE task_git SET sync_commit=?, ready_commit=NULL WHERE task_id=? AND sync_commit=?", (sync, row["id"], old)).rowcount != 1:
            raise NexusError(f"{fmt_id(row['id'])} 的同步点刚被其他操作改变，任务没有更新；请刷新看板后再点一次「同步规则」，会接着做。")
        conn.execute("DELETE FROM syncing WHERE task_id=?", (row["id"],))
        conn.execute("UPDATE tasks SET base_commit=?, updated_at=? WHERE id=?", (sync, now(), row["id"]))
        _event(conn, row["id"], HUMAN, "sync_rules", row["status"], row["status"], detail)


def must_test(db: Path, task_id: Any) -> bool:
    """同步目标分支以后要重测、或者重新评审过的任务（T-112）：现在的清单要有全量测试通过的结果，或者由人确认，才能合并。
    结论是「不用重测」的同步不换清单，不算。"""
    with _read(db) as conn:
        return conn.execute("SELECT 1 FROM events WHERE task_id=? AND (action='resync' OR action='sync' AND instr(detail, ?)) LIMIT 1",
                            (parse_id(task_id), RETEST)).fetchone() is not None


def reject(db: Path, task_id: Any, reason: str | None = None) -> dict:
    tid = parse_id(task_id)
    with _tx(db) as conn:
        row = _task(conn, tid)
        _require(row, "approve", doing="打回")
        _move(conn, row, "todo", HUMAN, "reject", reason, approve_manifest=None)
    return _load(db, tid)[0]
