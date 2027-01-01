"""T-068 全量测试的看板部分：「运行全量测试」按钮的接口、提交时代替手动勾选、GitHub 提醒、MCP 工具没有入口。

假测试命令和辅助函数来自 test_checks.py，假 gh 来自 test_notify.py：不运行真实的测试、CLI 和 gh。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading

import pytest

from nexus import db as nx, mcp_server
from nexus.auto import checks, notify, starter
from nexus.auto.scheduler import Auto
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import git
from .test_auto import app_client, calls, fake_clis, make, project, status, to_review, wait_until  # noqa: F401
from .test_checks import REVIEW, TEST, enable_tests, paused, pids, real_test_process, result, runs, use  # noqa: F401
from .test_hub import alive
from .test_notify import fake_gh, notifier, notify_toml, opened, requests  # noqa: F401

RUN, STATE = "/api/auto/tasks/T-001/test", "/api/auto/state"
MSG = "feat: 改版本 (T-001)"


def to_approve(dbp, project) -> int:  # noqa: F811
    """人工会话走完实现和评审（不经过自动流转）。"""
    tid = to_review(dbp, project)
    nx.claim(dbp, Git(project), "codex", tid)
    nx.submit(dbp, Git(project), "codex", tid, "通过", verdict="pass")
    return tid


def finished(app) -> None:
    wait_until(lambda: not app.state.auto.running, "测试结束")


@pytest.fixture
def board(project, request):  # noqa: F811
    """[tests] 配置好之后才建看板（看板构造时就读一次配置）。开关关着。"""
    enable_tests(project, "pass")
    return request.getfixturevalue("app_client")


def commit(client, tests=False):
    return client.post("/api/tasks/1/commit", json={"message": MSG, "tests_confirmed": tests})


# ---------- 按钮 ----------


def test_button_works_with_switch_off_and_only_one_at_a_time(board, project, dbp):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    use(project, "wait", "pass")
    assert c.get(STATE).json()["tests"] == {"T-001": None} and not c.get(STATE).json()["enabled"]
    st = c.post(RUN)
    assert st.status_code == 200 and st.json()["running"]["role"] == "test"  # 立即返回，在后台运行
    again = c.post(RUN)
    assert again.status_code == 400 and "正在运行" in again.json()["error"]
    with pytest.raises(NexusError, match="正在运行"):
        app.state.auto.enable(True)
    (project / "go.txt").write_text("", encoding="utf-8")
    finished(app)
    st = c.get(STATE).json()
    assert st["tests"]["T-001"]["passed"] == 3 and st["tests"]["T-001"]["stale"] is False and len(runs(project)) == 1
    assert not st["enabled"] and status(dbp, 1) == "approve"
    assert c.post(RUN).status_code == 200  # 有结果了也可以再手动运行
    finished(app)
    assert len(runs(project)) == 2


def test_failure_from_button_is_reworked_once_the_switch_is_on(board, project, dbp, tmp_path):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    use(project, "fail")
    assert c.post(RUN).status_code == 200
    finished(app)
    assert status(dbp, 1) == "todo" and nx.task_detail(dbp, 1)["events"][-1]["action"] == "test_fail"
    use(project, "pass")
    app.state.auto.enable(True)  # 看板自己的后台线程接着返工
    wait_until(lambda: status(dbp, 1) in ("review", "reviewing", "approve"), "原实现者返工并提交")
    [rework] = [x for x in calls(tmp_path) if x["name"] == "claude"]
    assert "最近一次评审意见" in rework["prompt"]


def test_button_result_clears_only_test_pauses(board, project, dbp):  # noqa: F811
    app, c = board
    auto = app.state.auto
    to_approve(dbp, project)
    use(project, "empty")
    c.post(RUN)
    finished(app)
    assert paused(auto).startswith(checks.EMPTY)
    use(project, "pass")
    c.post(RUN)
    finished(app)
    assert paused(auto) == "" and result(auto)["state"] == "pass"
    auto._pause("T-001", "别的原因")
    c.post(RUN)
    finished(app)
    assert paused(auto) == "别的原因"


def test_stop_button_kills_manual_run(board, project, dbp):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    use(project, "hang")
    c.post(RUN)
    wait_until(lambda: len(pids(project)) == 2, "测试运行起来")
    st = c.post("/api/auto/stop").json()
    assert "结束了 T-001 的全量测试" in st["halt"]
    wait_until(lambda: not any(map(alive, pids(project))), "没有残留进程")
    finished(app)
    assert c.get(STATE).json()["tests"] == {"T-001": None} and status(dbp, 1) == "approve"


def test_button_is_refused_before_review_and_without_origin(board, project, dbp, nexus_data):  # noqa: F811
    app, c = board
    to_review(dbp, project)
    r = c.post(RUN)
    assert r.status_code == 400 and "只在评审通过后运行" in r.json()["error"]
    assert c.post(RUN, headers={"Origin": ""}).status_code == 403
    assert c.post("/api/auto/tasks/T-999/test").status_code == 400
    other = Auto(project, dbp, nexus_data, interval=None)  # 拿不到项目锁的看板实例
    nx.claim(dbp, Git(project), "codex", 1)
    nx.submit(dbp, Git(project), "codex", 1, "通过", verdict="pass")
    with pytest.raises(NexusError, match="另一个看板实例"):
        checks.start(other, 1)
    other.close()
    assert runs(project) == []


def test_agents_cannot_start_tests_or_write_results(project, dbp):  # noqa: F811
    tools = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert tools == {"list_tasks", "claim_task", "add_note", "submit_work", "handoff_task"}
    source = inspect.getsource(mcp_server)
    assert "fail_tests" not in source and "checks" not in source and "nexus.auto" not in source
    tid = to_approve(dbp, project)
    manifest = nx.task_detail(dbp, tid)["task"]["approve_manifest"]
    with pytest.raises(NexusError, match="清单"):  # 只认现在这份清单
        nx.fail_tests(dbp, Git(project), tid, manifest + " ", "失败")
    with pytest.raises(NexusError, match="8000"):
        nx.fail_tests(dbp, Git(project), tid, manifest, "x" * 8001)
    assert status(dbp, tid) == "approve"
    nx.reject(dbp, tid)
    with pytest.raises(NexusError, match="approve"):
        nx.fail_tests(dbp, Git(project), tid, manifest, "失败")


# ---------- 提交 ----------


def test_passing_result_replaces_the_checkbox(board, project, dbp):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    assert c.get("/api/tasks/1/commit-preview").json()["tests"] is None
    r = commit(c)
    assert r.status_code == 400 and "我已跑过全量测试" in r.json()["error"]
    c.post(RUN)
    finished(app)
    p = c.get("/api/tasks/1/commit-preview").json()
    assert p["problems"] == [] and p["tests"]["passed"] == 3 and p["tests"]["seconds"] >= 0
    r = commit(c)
    assert r.status_code == 200 and r.json()["task"]["status"] == "done", r.text


def test_code_changed_after_passing_needs_new_test_or_confirmation(board, project, dbp):  # noqa: F811
    app, c = board
    tid = to_approve(dbp, project)
    c.post(RUN)
    finished(app)
    (project / "app.py").write_text("print('v3')\n", encoding="utf-8")
    assert c.get(STATE).json()["tests"]["T-001"]["stale"] is True
    assert c.get("/api/tasks/1/commit-preview").json()["tests"] is None
    error = commit(c).json()["error"]
    assert "不完全相同" in error and "我已跑过全量测试" in error
    nx.reject(dbp, tid)  # 打回后重新评审通过：清单变了，旧结果不算
    nx.claim(dbp, Git(project), "claude", tid)
    nx.submit(dbp, Git(project), "claude", tid, "改成 v3")
    nx.claim(dbp, Git(project), "codex", tid)
    nx.submit(dbp, Git(project), "codex", tid, "通过", verdict="pass")
    assert c.get(STATE).json()["tests"] == {"T-001": None}
    p = c.get("/api/tasks/1/commit-preview").json()
    assert p["problems"] == [] and p["tests"] is None and "我已跑过全量测试" in commit(c).json()["error"]
    assert commit(c, tests=True).status_code == 200  # 手动确认照旧可用


@pytest.mark.parametrize("command", [None, ["python", "-m", "pytest", "-m", "not slow"]], ids=["没有记录", "不同"])
def test_result_of_another_command_needs_new_test_or_confirmation(board, project, dbp, command):  # noqa: F811
    """清单一致，但跑的命令和已提交的 [tests] 不同，或者是没有记录命令的旧结果（T-120）：不能直接提交。"""
    app, c = board
    to_approve(dbp, project)
    c.post(RUN)
    finished(app)
    good = result(app.state.auto)
    file = app.state.auto.dir / "T-001" / checks.FILE
    file.write_text(json.dumps({k: v for k, v in {**good, "command": command}.items() if v is not None}), encoding="utf-8")
    p = c.get("/api/tasks/1/commit-preview").json()
    assert p["problems"] == [] and p["tests"] is None and c.get(STATE).json()["tests"] == {"T-001": None}
    r = commit(c)
    assert r.status_code == 400 and "我已跑过全量测试" in r.json()["error"] and status(dbp, 1) == "approve"
    if command:
        assert commit(c, tests=True).status_code == 200  # 由人勾选确认
    else:
        c.post(RUN)  # 或者重测
        finished(app)
        assert commit(c).status_code == 200
    assert status(dbp, 1) == "done"


@pytest.mark.parametrize("mode", ["empty", "crash"])
def test_unfinished_result_does_not_count(board, project, dbp, mode):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    for m in ("pass", mode):  # 之前通过过，后来没测成：以最近一次为准
        use(project, m)
        c.post(RUN)
        finished(app)
    assert "我已跑过全量测试" in commit(c).json()["error"]


def test_existing_commit_checks_still_apply_with_passing_tests(board, project, dbp):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    c.post(RUN)
    finished(app)
    git(project, "add", "app.py")
    assert "暂存区已经有内容" in commit(c).json()["error"]
    assert "提交说明" in c.post("/api/tasks/1/commit", json={"message": " ", "tests_confirmed": False}).json()["error"]


def test_broken_result_file_counts_as_no_result(make, project, dbp):  # noqa: F811
    enable_tests(project, "pass")
    auto = make()
    to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST]
    (auto.dir / "T-001" / checks.FILE).write_text("{broken", encoding="utf-8")
    assert auto.board_status()["tests"] == {"T-001": None} and auto.tick() == TEST  # 当作没测过，重新运行


# ---------- GitHub 提醒 ----------


def test_waiting_notice_is_sent_only_after_tests_pass(make, project, dbp, fake_gh):  # noqa: F811
    notify_toml(project)
    enable_tests(project, "empty")
    auto = make()
    n = notifier(auto)
    to_review(dbp, project)
    assert auto.tick() == REVIEW
    n.sync()
    assert opened(fake_gh) == []  # 评审通过、还没测试：先不提醒
    assert auto.tick() == TEST
    n.sync()
    [issue] = opened(fake_gh)
    assert "T-001 已暂停" in issue["title"] and f"原因：{checks.EMPTY}，详情见看板" in issue["body"]
    use(project, "pass")
    auto.resume("T-001")
    assert auto.tick() == TEST
    n.sync()
    assert "T-001 等你确认" in opened(fake_gh)[1]["title"] and requests(fake_gh)[-3][0] == "PATCH"  # 暂停的那条关掉了
    assert "approve:T-001" in n._events()[0]
    old = {k: v for k, v in result(auto).items() if k != "command"}
    (auto.dir / "T-001" / checks.FILE).write_text(json.dumps(old), encoding="utf-8")
    assert "approve:T-001" not in n._events()[0]  # 没有记录命令的旧结果（T-120）：重测通过后才提醒


def test_pause_details_never_reach_github():
    for text in checks.PAUSES:
        assert notify.fixed(f"{text}：AGENT 写的文件名", notify.PAUSES) == f"{text}，详情见看板"


def test_tests_run_concurrently_with_board_queries(board, project, dbp):  # noqa: F811
    """测试运行期间看板照常能查询，也能改其他设置；评审者已经评审过，不能再改。"""
    app, c = board
    to_approve(dbp, project)
    use(project, "wait", "pass")
    c.post(RUN)
    done = threading.Event()
    threading.Thread(target=lambda: (c.get(STATE), c.get("/api/state"), done.set()), daemon=True).start()
    assert done.wait(20)
    with pytest.raises(NexusError, match="评审已开始"):
        starter.update(app.state.auto, 1, {"reviewer": "agy"})
    (project / "go.txt").write_text("", encoding="utf-8")
    finished(app)
