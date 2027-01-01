"""Web 看板后端（FastAPI，仅绑定 127.0.0.1）。

对应 SPEC.md 第 8 节（Web 看板）。所有写操作都调用 nexus.db，actor='human'；NexusError → 400 + 中文说明。
启动：python -m nexus.web --project F:/CGM（命令行参数优先于环境变量）
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from nexus import actions, api, asks, auth, commit, config, db, diff, exe, gitinfo, hub, integrity, lang, merge, projects, push, reply, security, setup, shots, spend, sync, worktree
from nexus.auto import routes as auto_routes, usage
from nexus.chat import routes as chat_routes
from nexus.gitops import Git

STATIC = Path(__file__).parent / "static"
tell = lambda text: print(lang.say(text) if sys.stderr.isatty() else text, file=sys.stderr)  # noqa: E731  窗口里按系统的语言（T-152），写进日志的一律是中文
HOST = "127.0.0.1"


class TaskIn(BaseModel):
    title: str = ""
    spec: str = ""


class ActionIn(BaseModel):
    reason: str | None = None
    force: bool = False  # 只对 done 有效：核对不一致时人确认「仍然完成」（T-033）
    tests_confirmed: Any = False  # 只对 done 有效：同步过、没有测试结果时人确认「我已跑过全量测试」（T-112），只认 JSON true
    acceptance: Any = None  # 只对 done 有效：专用密钥代做人工验收的说明（T-136）


class AgentIn(BaseModel):
    limited_until: str | None = None
    memo: str | None = None


class ChangeWatcher:
    """任务库写入、自动流转开关变化和调用结束都会刷新看板。停止后 CLI 退出可能没有数据库写入。"""

    def __init__(self, path: Path, auto=None):
        self.auto = auto
        self.conn = db.connect(path, ro=True)  # 库文件不存在时报错，不新建
        self.version = self._read()

    def _read(self) -> tuple:
        version = self.conn.execute("PRAGMA data_version").fetchone()[0]
        return version, self.auto and (self.auto.switch, bool(self.auto.running), usage.snapshot(self.auto.root), spend.stamp(self.auto.root))

    def changed(self) -> bool:
        current = self._read()
        changed, self.version = current != self.version, current
        return changed

    def close(self) -> None:
        self.conn.close()


def _flags(path: Path) -> dict[int, dict]:
    """tamper 标记：最近一次领取之后出现过 tamper 事件（重新领取后清除）；
    之后又有一次评审提交通过了指纹校验，则 tamper_recovered=True（看板显示灰色"篡改（已恢复）"）。"""
    with db._read(path) as conn:
        rows = conn.execute(
            "SELECT task_id, MAX(CASE WHEN action='tamper' THEN id END) t, MAX(CASE WHEN action='claim' THEN id END) c, "
            "MAX(CASE WHEN action IN ('review_pass','review_fail') THEN id END) s "
            "FROM events WHERE task_id IS NOT NULL GROUP BY task_id"
        ).fetchall()
    out = {}
    for r in rows:
        hit = r["t"] is not None and r["t"] > (r["c"] or 0)
        out[r["task_id"]] = {"tamper": hit, "tamper_recovered": hit and (r["s"] or 0) > r["t"]}
    return out


NO_FLAGS = {"tamper": False, "tamper_recovered": False}


def _behind(path: Path, git: Git, tasks: list[dict]) -> None:
    """给没完成、有任务目录的任务标上 behind（T-113）：count 是目标分支比它新几个提交，rules 是其中改过的规则文件，problem 是看不成的原因，
    held 是正在同步规则（或者上次断了），can 是现在能不能点「同步规则」。"""
    with db._read(path) as conn:
        rows = {r[0]: r[1:] for r in conn.execute("SELECT g.task_id, sync_commit, target, since FROM task_git g LEFT JOIN syncing s ON s.task_id = g.task_id")}
    for t in (t for t in tasks if t["id"] in rows and t["status"] != "done"):
        old, target, since = rows[t["id"]]
        try:
            info = sync.compare(git.main, old, worktree.tip(git, target))
        except (db.NexusError, OSError) as e:
            info = {"count": 0, "rules": [], "problem": str(e)}
        t["behind"] = {**info, "held": bool(since), "can": t["status"] in ("todo", "review") and bool(since or info["count"])}


def create_app(cfg: config.Config, *, name: str | None = None) -> FastAPI:
    app = FastAPI(title="RelayTern 看板", docs_url=None, redoc_url=None, openapi_url=None)
    git = Git(cfg.project)
    app.state.chat = chat_routes.mount(app, cfg.project, cfg.web_port, cfg.db)  # 群聊（SPEC 第 12 节）
    asks.mount(app, cfg.db, git)  # 「等你确认」（T-136）：排在登录检查外面，没有授权的请求它也看得到
    keys = auth.mount(app, app.state.chat.data.root, cfg.project, lambda action, detail: db.log(cfg.db, action, detail))  # 登录（T-134）：排在 Guard 里面、所有路由前面
    api.mount(app, app.state.chat.data.root, keys.record, app.state.chat)  # API 接入（T-140 到 T-142）：改动、「试一下」、切换都只有本人能做（auth.TABLE）
    actions.mount(app, cfg.db)
    app.state.auto = auto_routes.mount(app, cfg.project, cfg.db, app.state.chat.data.root)  # 自动流转（T-014）
    if app.state.chat.general:  # 总入口（H1）：和通用群一样只在 Nexus 安装目录的看板里，代管其他项目的看板
        app.state.hub = hub.mount(app, app.state.chat.data.root, cfg.project, cfg.web_port)
        setup.mount(app, app.state.hub)  # 接入已有项目、修改允许的工作根目录（T-146）
        projects.mount(app, app.state.hub)  # 新建空项目（T-147）

    @app.exception_handler(db.NexusError)
    async def nexus_error(request: Request, exc: db.NexusError) -> JSONResponse:
        if not isinstance(exc, db.Denied):
            return JSONResponse({"error": str(exc)}, status_code=400)
        await asyncio.to_thread(asks.record, cfg.db, request.method, request.scope["path"], exc.missing)
        return JSONResponse({"error": str(exc), "missing": exc.missing}, status_code=403)

    @app.exception_handler(integrity.Mismatch)
    async def mismatch(_: Request, exc: integrity.Mismatch) -> JSONResponse:
        return JSONResponse(exc.payload(), status_code=409)

    app.get("/api/auth/keys")(keys.keys)  # 专用密钥（T-135）：改动的三个只有本人能用（auth.TABLE），原文只在生成时返回这一次

    @app.post("/api/auth/keys")
    def key_create(name=Body(None, embed=True)) -> JSONResponse:
        return JSONResponse(keys.create_key(name), headers=auth.NO_STORE)

    @app.post("/api/auth/keys/{key_id}/grant")
    def key_grant(key_id: int, grant=Body(None), on=Body(None)) -> dict:
        return keys.change_key(key_id, str(grant), on) or keys.keys()

    @app.post("/api/auth/keys/{key_id}/revoke")
    def key_revoke(key_id: int) -> dict:
        return keys.change_key(key_id) or keys.keys()

    def need_db() -> None:  # GET 没有副作用：任务库文件不存在时返回 404（只读连接也不会新建库或目录）
        if not cfg.db.exists():
            raise HTTPException(404, f"任务库 {cfg.db} 不存在；请重启看板重新建库。")

    @app.get("/")
    @app.get("/v5")
    def v5() -> FileResponse:  # V5 工作台（T-038）：只读展示，数据都来自现有接口
        return FileResponse(STATIC / "v5.html", media_type="text/html; charset=utf-8")

    @app.get("/en.json")
    def english() -> FileResponse:  # 界面文字的英文（T-150）：中文原文 → 英文，只有英文界面才读
        return FileResponse(STATIC / "en.json", media_type="application/json")

    @app.get("/api/state", dependencies=[Depends(need_db)])
    def state() -> dict:
        tasks = db.list_tasks(cfg.db, "", "all", cfg.stale_min)
        flags, steps = _flags(cfg.db), merge.steps(cfg.db, git, tasks)
        for t in tasks:
            t["key"] = db.fmt_id(t["id"])
            t.update({**flags.get(t["id"], NO_FLAGS), **steps.get(t["id"], {})})  # merge：提交、合并、清理做到哪一步了（T-106）
        with db._read(cfg.db) as conn:
            rows = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM agents")}
        agents = [rows.get(a, {"name": a, "last_seen_at": None, "limited_until": None, "memo": None})
                  for a in config.AGENTS]
        in_flight = next((t for t in tasks if t["status"] in db.IN_FLIGHT), None)
        flow = worktree.board(cfg.db, git, tasks)  # 有没有启用任务目录；每个任务另有 prepare（T-107）
        _behind(cfg.db, git, tasks)
        return {"me": db.me(), "asks": asks.listing(cfg.db), "tasks": tasks, "agents": agents, "in_flight": in_flight, "flow": flow, "project": str(cfg.project),
                "work_root": projects.work_root(app.state.chat.data.root),
                "work_root_file": str(projects.work_root_file(app.state.chat.data.root)),
                "project_name": config.project_slug(cfg.project, name=name), "stale_min": cfg.stale_min, "reply_lang": reply.lang(cfg.db), "now": db.now()}

    @app.get("/api/trails", dependencies=[Depends(need_db)])
    def trails() -> dict:  # 接力线（T-077）：一次返回所有任务的事件，按任务号分组；不带 detail
        out: dict[str, list[dict]] = {}
        with db._read(cfg.db) as conn:
            for r in conn.execute("SELECT task_id, actor, action, from_status, to_status, created_at, via FROM events "
                                  "WHERE task_id IS NOT NULL ORDER BY id"):
                event = dict(r)
                out.setdefault(db.fmt_id(event.pop("task_id")), []).append(event)
        return out

    @app.get("/api/tasks/{task_id}")
    def detail(task_id: str, packet: str = "1") -> dict:  # packet=0：不生成交接包（右栏只用 events 和 notes），packet 为 null
        if packet not in ("0", "1"):
            raise db.NexusError("packet 只能是 0 或 1。")
        res = db.task_detail(cfg.db, task_id, git if packet == "1" else None)
        res["task"]["key"] = db.fmt_id(res["task"]["id"])
        res["task"].update(_flags(cfg.db).get(res["task"]["id"], NO_FLAGS))
        res["task"]["stale"] = db.is_stale(res["task"], cfg.stale_min)
        return res

    @app.post("/api/tasks")
    def create(body: TaskIn) -> dict:
        tid = db.create_task(cfg.db, body.title, body.spec, actor=db.HUMAN)
        return {"id": tid, "key": db.fmt_id(tid)}

    @app.get("/api/tasks/{task_id}/commit-preview")
    def commit_preview(task_id: str) -> dict:  # 一键提交的确认框（T-034）：只读
        return sync.preview(cfg.db, git, task_id)

    @app.get("/api/tasks/{task_id}/diff", dependencies=[Depends(need_db)])
    def diff_list(task_id: str, scope: str = "all") -> dict:  # scope：全部改动 all / 这一轮 round，只对有任务目录的任务有区别（T-104）
        return diff.review(cfg.db, git, task_id, scope=scope)

    @app.get("/api/tasks/{task_id}/diff/file", dependencies=[Depends(need_db)])
    def diff_file(task_id: str, path: str = "", scope: str = "all") -> dict:
        return diff.review(cfg.db, git, task_id, path, scope)

    app.include_router(shots.router(app.state.auto), dependencies=[Depends(need_db)])  # 审查页的画面对比（T-089）：两个 GET 只读

    @app.post("/api/tasks/{task_id}/commit")  # 必须在 /{action} 之前注册
    def commit_done(task_id: str, body: commit.CommitIn) -> dict:
        if db.VIA.get():
            return by_key(task_id, "commit", body)
        return merge.commit_done(cfg.db, git, task_id, body.message, body.tests_confirmed)

    def idle(task_id: str) -> None:  # 同步会改任务目录：测试跑到一半时结果会作废，自动流转也会当成 agent 动了提交而停下
        if (app.state.auto.running or {}).get("task") == (key := db.fmt_id(db.parse_id(task_id))):
            raise db.NexusError(f"{key} 正在运行全量测试，或者评审还没有退出：请等它结束，或先点「立即停止」，再同步或重新评审。")

    def by_key(task_id: str, action: str, body) -> dict:  # 专用密钥完成任务（T-136）：条件都满足才执行
        if (app.state.auto.running or {}).get("task") == (key := db.fmt_id(db.parse_id(task_id))):
            raise db.NexusError(f"{key} 正在运行全量测试，或者评审还没有退出：请等它结束以后再试，什么都没做。")
        return asks.by_key(cfg.db, git, task_id, action, body)

    @app.post("/api/tasks/{task_id}/sync", dependencies=[Depends(idle)])  # 同步目标分支（T-112）
    def sync_target(task_id: str, body: commit.SyncIn) -> dict:
        if db.VIA.get() and (body.choice is not None or body.tests_confirmed):  # 专用密钥只能做不需要人选择、也不需要人确认测试的同步
            raise db.Denied("这次同步要由本人选择要不要重新评审，或者确认测试已经跑过，专用密钥不能代替。什么都没做。",
                            [asks.CHOICE] * (body.choice is not None) + [asks.TICK] * bool(body.tests_confirmed))
        return sync.request(cfg.db, git, task_id, body.message, body.tests_confirmed, body.choice)

    @app.post("/api/tasks/{task_id}/rereview", dependencies=[Depends(idle)])  # 重新评审（T-112）：人解决冲突并提交以后用，只看任务号
    def rereview(task_id: str) -> dict:
        return sync.rereview(cfg.db, git, task_id)

    app.get("/api/push/status")(lambda: push.status(git))  # 一键推送（T-035）：两个 GET 只读
    app.get("/api/push/preview")(lambda: push.preview(git))
    app.get("/api/git/overview")(lambda: gitinfo.overview(git))  # Git 页（T-048）：两个 GET 只读
    app.get("/api/git/log")(lambda limit=None: gitinfo.log(git, limit))
    app.get("/api/security/overview")(lambda: security.overview(git, cfg.db))  # 安全页（T-049）：两个 GET 只读
    app.get("/api/security/confirmed")(lambda: security.confirmed(git))
    app.get("/api/auto/ready")(lambda: {"problems": security.ready(app.state.auto), "enabled": app.state.auto.enabled})  # 向导第三步（T-154），只读

    @app.post("/api/push")
    def push_now(body: push.PushIn) -> dict:
        return push.push(git, body.confirmed, body.public_ok, body.target)

    @app.post("/api/tasks/{task_id}/{action}")
    def act(task_id: str, action: str, body: ActionIn | None = None) -> dict:
        reason = (body.reason if body else None) or None
        ops = {
            "release": lambda: db.release(cfg.db, git, task_id, reason or "人工释放"),
            "block": lambda: db.block(cfg.db, git, task_id, reason),
            "unblock": lambda: db.unblock(cfg.db, task_id),
            "done": lambda: by_key(task_id, "done", body) if db.VIA.get() else merge.done(cfg.db, git, task_id, force=bool(body and body.force), tests_confirmed=body and body.tests_confirmed),
            "reject": lambda: db.reject(cfg.db, task_id, reason),
            "clean": lambda: merge.clean(cfg.db, git, task_id),  # 重试清理已完成任务的任务目录和分支（T-106）
            "prepare": lambda: worktree.prepare(cfg.db, git, task_id),  # 准备工作目录（T-107）：路径、分支和提交号都由后端定，不看请求
            "sync-rules": lambda: sync.rules(cfg.db, git, task_id, lambda take: app.state.auto.hold(task_id, take)),  # 同步规则（T-113）：同样不看请求
        }
        if action not in ops:
            raise db.NexusError(f"未知操作 {action!r}；只支持 {' / '.join(ops)}。")
        return ops[action]()

    @app.post("/api/agents/{name}")
    def agent(name: str, body: AgentIn) -> dict:
        db.set_agent_limit(cfg.db, name, body.limited_until, body.memo)
        return {"ok": True}

    @app.post("/api/reply-lang")
    def reply_lang(lang: Any = Body(None, embed=True)) -> dict:  # AI 的回复语言（T-153）：只有本人能改（auth.TABLE），改完马上生效
        return {"reply_lang": reply.choose(cfg.db, lang)}

    tips = SimpleNamespace(main=git.main, known={}, asked=float("-inf"))  # 所有事件流共用；没有 _text：worktree.tip 要问 git 时抛 AttributeError，不会启动

    async def targets_now(conn) -> dict:  # 没完成、有任务目录的任务用的目标分支现在的提交（T-115）；这次看不到的沿用上次的，从没看到过是 None
        targets = [r[0] for r in conn.execute("SELECT DISTINCT target FROM task_git g JOIN tasks t ON t.id = g.task_id WHERE t.status != 'done'")]
        found = {}
        for target in targets:
            with suppress(AttributeError):
                found[target] = worktree.tip(tips, target)
        if len(found) < len(targets) and time.monotonic() - tips.asked >= 30:  # 只能问 git：一次问完，30 秒内不再问；放在线程里，git 卡住时不挡别的请求
            tips.asked = time.monotonic()
            with suppress(db.NexusError, OSError):
                refs = await asyncio.to_thread(git._text, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", "refs/heads/")
                found.update(line.split(" ") for line in refs.splitlines())
        tips.known.update(found)
        return {target: tips.known.get(target) for target in targets}

    @app.get("/api/stream", dependencies=[Depends(need_db)])
    async def stream(request: Request) -> StreamingResponse:
        async def events():
            watcher = ChangeWatcher(cfg.db, app.state.auto)
            try:
                now = await targets_now(watcher.conn)  # 先记下再让页面读，中间的新提交不会漏掉
                yield "retry: 2000\ndata: hello\n\n"
                idle = 0
                while not await request.is_disconnected():
                    await asyncio.sleep(1)
                    old, now = now, await targets_now(watcher.conn)
                    if watcher.changed() or any(old.get(target, tip) != tip for target, tip in now.items()):  # 新出现的目标分支不算：任务库的变化已经通知过
                        idle = 0
                        yield "data: changed\n\n"
                    elif (idle := idle + 1) >= 15:
                        idle = 0
                        yield ": ping\n\n"  # 保活注释行
            finally:
                watcher.close()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


def main(argv: list[str] | None = None) -> None:
    sys.stderr.reconfigure(encoding="utf-8")
    exe.prepare_children()  # 不搜当前目录、不弹窗口：本进程和子进程（代管的看板、git、agent CLI）都继承
    parser = argparse.ArgumentParser(prog="nexus.web", description="RelayTern 看板")
    parser.add_argument("--project", help="目标项目 git 根目录（覆盖 NEXUS_PROJECT）")
    parser.add_argument("--db", help="数据库路径（覆盖 NEXUS_DB）")
    parser.add_argument("--port", help="端口（覆盖 NEXUS_WEB_PORT）")
    parser.add_argument("--name", help="指定看板复制指令中的 Antigravity 项目名")
    parser.add_argument("--launched", action="store_true", help="由 nexus.tools.launch 在后台启动：总入口可以在页面上重启和关闭")
    args = parser.parse_args(argv)
    env = dict(os.environ)
    for key, value in (("NEXUS_PROJECT", args.project), ("NEXUS_DB", args.db), ("NEXUS_WEB_PORT", args.port)):
        if value:
            env[key] = value
    try:
        cfg = config.load(require_agent=False, env=env)
        reply.prepare(cfg.db)
        app = create_app(cfg, name=args.name)  # 群聊的数据目录检查不通过时同样拒绝启动（SPEC 第 12 节）
    except (config.ConfigError, db.NexusError) as e:
        tell(f"RelayTern 看板启动失败：{e}")
        sys.exit(2)
    board = hub.board_lock(app.state.chat.data.root, cfg.project)  # 一个项目只有一个看板（H1）；进程退出时释放
    if board is None:
        tell(f"这个项目已有看板在运行（独立看板或总入口代管的），本次不再启动：{cfg.project}")
        sys.exit(3)
    spend.recover(app.state.chat.data.root, cfg.project)  # 上次看板中断时正在用 API 的调用：拿不到用量了（T-142）
    app.state.auto.poller = usage.Poller(app.state.auto)
    app.state.auto.poller.start()
    app.state.notify.startup()  # 总入口与代管的子进程都只在拿到看板锁后尝试一次
    import uvicorn

    tell(f"RelayTern 看板：http://{HOST}:{cfg.web_port}  项目={cfg.project}  数据库={cfg.db}")
    if sys.stderr.isatty():  # 只显示在窗口里：输出写进日志时（launch.py、总入口代管）没有这一行，日志里不会有登录码
        tell(f"打开看板（{auth.CODE_SEC} 秒内有效，只能用一次；过期了就关掉窗口重新启动）：\n{auth.link(app.state.chat.data.root, cfg.web_port)}")
    if args.launched and app.state.chat.general:  # 页面上点了重启或关闭：最多等 3 秒让请求结束（事件流不会自己断），再按正常流程清理
        server = app.state.hub.server = uvicorn.Server(
            uvicorn.Config(app, host=HOST, port=cfg.web_port, log_level="warning", timeout_graceful_shutdown=3))
        server.run()
        sys.exit(app.state.hub.code)
    uvicorn.run(app, host=HOST, port=cfg.web_port, log_level="warning")


if __name__ == "__main__":
    main()
