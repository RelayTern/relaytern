"""自动流转的 HTTP 接口；web.py 只调用 mount() 挂载。Host / Origin 校验由整个看板的 Guard 中间件负责（nexus/chat/routes.py）：
所有请求的 Host 必须是本看板；开关、立即停止、继续、全量测试、体检、清理日志、新建任务这些会改变状态的请求（都是 POST）还必须带本看板的 Origin，其他网页发来的一律 403。"""

from __future__ import annotations

import atexit
from pathlib import Path

from fastapi import APIRouter, Body, FastAPI
from fastapi.responses import PlainTextResponse

from nexus.auto import checks, globals as shared, health, notify, restart, starter
from nexus.auto.scheduler import Auto
from nexus.db import NexusError


def set_parallel(auto: Auto, on) -> dict:
    """允许同一个 AI 同时做两个项目（T-100），所有项目共用。和占用名额用同一把锁：关掉并返回之后不会再占第二个名额；正在做的不中断。"""
    if type(on) is not bool:
        raise NexusError("on 必须是 true 或 false。")
    try:
        with shared.locked(auto.root / "agents" / "gate.lock"):
            shared._write(auto.root / shared.SWITCH, {"enabled": on})
    except OSError as e:
        raise NexusError(f"开关没有保存（{e}），请稍后重试。") from None
    with auto.cond:
        auto.cond.notify_all()  # 本项目马上重新检查，其他项目下一次检查时读到
    return auto.status()


def router(auto: Auto) -> APIRouter:
    r = APIRouter()
    r.get("/api/auto/state")(auto.board_status)
    r.post("/api/auto/on")(lambda: auto.enable(True))
    r.post("/api/auto/off")(lambda: auto.enable(False))
    r.post("/api/auto/stop")(auto.stop)
    r.post("/api/auto/parallel")(lambda on=Body(None, embed=True): set_parallel(auto, on))  # 请求体 {"on": true / false}
    r.post("/api/auto/tasks/{task_id}/resume")(auto.resume)
    r.post("/api/auto/tasks/{task_id}/recover")(lambda task_id: restart.recover(auto, task_id))
    r.post("/api/auto/tasks/{task_id}/test")(lambda task_id: checks.start(auto, task_id))  # 运行全量测试（T-068）
    r.post("/api/auto/clean")(lambda tasks=Body(None, embed=True): auto.clean(tasks))  # 请求体 {"tasks": [...]}，原样交给 clean() 校验
    r.post("/api/auto/tasks")(lambda body=Body(None): starter.create(auto, body))  # 新建任务（T-021），请求体原样交给 create() 校验
    r.post("/api/auto/tasks/{task_id}/start")(lambda task_id, body=Body(None): starter.update(auto, task_id, body))

    r.post("/api/auto/check")(lambda: health.start(auto))  # 体检（T-102）
    r.post("/api/auto/check/clean")(lambda: health.clean(auto))

    def plain(text: str) -> PlainTextResponse:  # 纯文本，不让浏览器猜类型或执行任何内容
        return PlainTextResponse(text, headers={
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'", "Cache-Control": "no-store"})

    @r.get("/api/auto/logs/{task}/{name}")
    def read_log(task: str, name: str) -> PlainTextResponse:
        return plain(auto.read_log(task, name))

    @r.get("/api/auto/check/log")
    def check_log() -> PlainTextResponse:
        if not (path := auto.dir / health.LOG).is_file():
            raise NexusError("还没有体检日志。")
        return plain(path.read_text(encoding="utf-8", errors="replace"))

    return r


def mount(app: FastAPI, project: Path, dbp: Path, data_root: Path) -> Auto:
    """只挂载，不开启。nexus.web 取得看板锁后尝试开启；拿不到自动流转独占锁就不启动调度器。
    看板退出时立即停止，不留下正在运行的 CLI，并释放文件锁。"""
    auto = Auto(project, dbp, data_root)
    app.include_router(router(auto))
    app.state.notify = notify.mount(app, auto)  # 需要人工处理时在 GitHub 开 issue 提醒（T-024）：只有持有文件锁的实例发
    app.router.on_shutdown.append(auto.close)
    atexit.register(auto.close)
    return auto
