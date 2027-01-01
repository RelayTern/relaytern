"""T-115：有任务目录的任务没完成时，目标分支有新提交，看板的事件流也通知页面刷新。仓库和任务目录都在 tmp_path 里。"""

import asyncio
import sqlite3
import subprocess
import threading
from types import SimpleNamespace

import pytest

from nexus import config, web, worktree
from nexus import db as nx
from nexus.db import NexusError

from .conftest import git, with_task
from .test_auto_sync import advance  # 只提交指定的文件
from .test_sync import g, main, new_task  # noqa: F401

HELLO, CHANGED, QUIET = "retry: 2000\ndata: hello\n\n", "data: changed\n\n", ": ping\n\n"  # QUIET：连续看了 15 次都没有变化


@pytest.fixture
def env(main, dbp, monkeypatch):  # noqa: F811
    """看板的事件流，不真的等 1 秒；clock[0] 是限制问 git 用的时间，started 是看板启动过的程序。"""
    started, clock, popen, sleep = [], [1000.0], subprocess.Popen, asyncio.sleep

    class Spy(popen):
        def __init__(self, args, *rest, **kw):
            started.append([str(a) for a in args])
            super().__init__(args, *rest, **kw)

    app = web.create_app(config.Config(project=main, db=dbp, agent=None, stale_min=45, web_port=8765))
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/stream")
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: sleep(0))
    monkeypatch.setattr(web, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def connected() -> bool:
        return False

    async def open_page():
        return (await endpoint(SimpleNamespace(is_disconnected=connected))).body_iterator

    async def read(page) -> str:
        with pytest.MonkeyPatch.context() as m:  # 只记事件流启动的，不记测试自己的 git
            m.setattr(subprocess, "Popen", Spy)
            return await asyncio.wait_for(anext(page), 30)

    return SimpleNamespace(open=open_page, read=read, started=started, clock=clock)


@pytest.fixture
def task(main, dbp):  # noqa: F811
    """T-001 有任务目录，还没开始。"""
    with_task(main, dbp, new_task)


def by_symref(main) -> None:  # noqa: F811
    """main 改成指向 real 的符号引用：文件里没有提交号，只能问 git（和换了引用存法一样）。"""
    git(main, "branch", "real")
    git(main, "symbolic-ref", "refs/heads/main", "refs/heads/real")


def run(scenario) -> None:
    asyncio.run(asyncio.wait_for(scenario(), 120))


@pytest.mark.parametrize("packed", [False, True], ids=["松散引用", "打包引用"])
def test_new_commit_notifies_once_without_git(main, env, task, packed):  # noqa: F811
    def pack() -> None:
        if packed:
            git(main, "pack-refs", "--all")
            assert not (main / ".git" / "refs" / "heads" / "main").exists()

    async def scenario():
        pack()
        page = await env.open()
        assert [await env.read(page) for _ in range(2)] == [HELLO, QUIET]
        for i in range(2):
            advance(main, {"later.txt": f"第 {i} 次\n"})
            pack()
            assert [await env.read(page) for _ in range(3)] == [CHANGED, QUIET, QUIET]
        git(main, "pack-refs", "--all")  # 只换了存法，提交没变
        assert await env.read(page) == QUIET
        await page.aclose()

    run(scenario)
    assert env.started == []


def test_commit_before_the_page_loads_is_not_missed(main, env, task):  # noqa: F811
    """收到 hello 以后页面才去读状态：这时又有新提交，仍然通知。"""
    async def scenario():
        page = await env.open()
        assert await env.read(page) == HELLO
        advance(main, {"later.txt": "x\n"})
        assert [await env.read(page) for _ in range(2)] == [CHANGED, QUIET]
        await page.aclose()

    run(scenario)


def test_asks_git_at_most_once_in_30_seconds(main, env, task):  # noqa: F811
    by_symref(main)

    async def scenario():
        one, two = await env.open(), await env.open()
        assert [await env.read(p) for p in (one, two, one, two)] == [HELLO, HELLO, QUIET, QUIET]
        assert len(env.started) == 1  # 两个页面合起来只启动一次
        advance(main, {"later.txt": "x\n"})
        env.clock[0] += 29.9
        assert [await env.read(p) for p in (one, two)] == [QUIET, QUIET] and len(env.started) == 1
        env.clock[0] += 0.1
        assert [await env.read(p) for p in (one, two, one, two)] == [CHANGED, CHANGED, QUIET, QUIET] and len(env.started) == 2
        await one.aclose()
        await two.aclose()

    run(scenario)
    assert all("for-each-ref" in args for args in env.started)


def test_slow_git_does_not_block_other_requests(main, env, task, monkeypatch):  # noqa: F811
    """问 git 时事件循环照常运行，别的请求（例如立即停止）不用等它。"""
    by_symref(main)

    async def scenario():
        free, waited = threading.Event(), []

        def slow(self, *args):  # 等事件循环替它放行；事件循环被挡住时等不到
            waited.append(free.wait(5))
            raise NexusError("git 超时")

        monkeypatch.setattr(web.Git, "_run", slow)
        page = await env.open()
        asyncio.get_running_loop().call_later(0.05, free.set)
        assert await env.read(page) == HELLO and waited == [True]
        await page.aclose()

    run(scenario)


@pytest.mark.parametrize("error", [NexusError("git 超时"), PermissionError("打不开"), None], ids=["git 报错", "启动不了", "git 也认不出"])
def test_read_errors_keep_the_stream_quiet(main, env, task, monkeypatch, error):  # noqa: F811
    ref = main / ".git" / "refs" / "heads" / "main"

    def broken(self, *args):
        raise error

    async def scenario():
        page = await env.open()
        assert [await env.read(page) for _ in range(2)] == [HELLO, QUIET]
        good = ref.read_bytes()
        with monkeypatch.context() as m:
            if error:
                m.setattr(web.Git, "_run", broken)
            ref.write_text("写坏了\n", encoding="utf-8")
            for _ in range(3):  # 一直读不出来：不断开，也不通知
                assert await env.read(page) == QUIET
                env.clock[0] += 30
        ref.write_bytes(good)
        assert await env.read(page) == QUIET  # 恢复以后提交没变，不通知
        advance(main, {"later.txt": "x\n"})
        assert [await env.read(page) for _ in range(2)] == [CHANGED, QUIET]
        await page.aclose()

    run(scenario)


def test_first_seen_after_an_error_notifies_once(main, env, task):  # noqa: F811
    """打开页面时就读不出来，页面上可能是错误说明：读得出来以后通知一次。"""
    ref = main / ".git" / "refs" / "heads" / "main"

    async def scenario():
        good = ref.read_bytes()
        ref.write_text("写坏了\n", encoding="utf-8")
        page = await env.open()
        assert [await env.read(page) for _ in range(2)] == [HELLO, QUIET]
        ref.write_bytes(good)
        assert [await env.read(page) for _ in range(2)] == [CHANGED, QUIET]
        await page.aclose()

    run(scenario)


def forbid_reading(monkeypatch) -> None:
    monkeypatch.setattr(worktree, "tip", lambda *a: pytest.fail("不该读目标分支"))


def test_project_without_task_dirs_is_unchanged(main, env, dbp, monkeypatch):  # noqa: F811
    nx.create_task(dbp, "加功能", "规格")
    forbid_reading(monkeypatch)

    async def scenario():
        page = await env.open()
        assert await env.read(page) == HELLO
        advance(main, {"later.txt": "x\n"})
        assert await env.read(page) == QUIET
        nx.create_task(dbp, "另一个", "规格")  # 任务库的变化照常通知
        assert [await env.read(page) for _ in range(2)] == [CHANGED, QUIET]
        await page.aclose()

    run(scenario)
    assert env.started == []


def test_finished_tasks_are_not_watched(main, env, task, dbp, monkeypatch):  # noqa: F811
    async def scenario():
        page = await env.open()
        assert await env.read(page) == HELLO
        conn = sqlite3.connect(dbp)
        conn.execute("UPDATE tasks SET status='done'")
        conn.commit()
        conn.close()
        assert await env.read(page) == CHANGED  # 任务完成本身通知一次
        forbid_reading(monkeypatch)
        advance(main, {"later.txt": "x\n"})
        assert [await env.read(page) for _ in range(2)] == [QUIET, QUIET]
        await page.aclose()

    run(scenario)
    assert env.started == []


def test_new_task_dir_is_watched_without_extra_notice(main, g, env, dbp):  # noqa: F811
    """页面开着的时候才建任务目录：只为任务库的变化通知，之后开始看目标分支。"""
    nx.create_task(dbp, "加功能", "规格")

    async def scenario():
        page = await env.open()
        assert await env.read(page) == HELLO
        worktree.create_task(dbp, g, 1)
        assert [await env.read(page) for _ in range(2)] == [CHANGED, QUIET]
        advance(main, {"later.txt": "x\n"})
        assert [await env.read(page) for _ in range(2)] == [CHANGED, QUIET]
        await page.aclose()

    run(scenario)
