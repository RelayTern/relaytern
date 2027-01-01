"""T-100 开关「允许同一个 AI 同时做两个项目」：几个项目共用一个数据目录，沿用 test_auto_globals.py 的假 CLI 和 make。"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nexus import db as nx
from nexus.auto import globals as shared, quota, routes, starter, usage
from nexus.db import NexusError

from .conftest import first_line, git, together
from .test_auto import ROOT, TEMPLATES, WAIT, app_client, calls, fake_clis, project, wait_until  # noqa: F401
from .test_auto_globals import in_background, make, review, saved, tick  # noqa: F401


def switch(root: Path, on: bool) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / shared.SWITCH).write_text(json.dumps({"enabled": on}), encoding="utf-8")


def working(root: Path, agent: str = "codex") -> list[str]:
    return sorted(h["project"] for h in shared.busy(root, agent))


def info(name: str) -> dict:
    return {"project": name, "key": f"{name}-1", "task": "T-001"}


# ---------- 名额：关闭时一个，打开时两个不同的项目 ----------


def test_off_queues_second_and_on_runs_two_while_third_waits(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    a, b, c = (make(n, reviewer_order=["codex"]) for n in ("alpha", "beta", "gamma"))
    for auto in (a, b, c):
        review(auto)
    first = in_background(a, monkeypatch, tmp_path)
    assert tick(b, monkeypatch) is None and working(nexus_data) == ["alpha"]  # 关闭：第二个项目排队，和以前一致
    routes.set_parallel(c, True)  # 在任意一个看板上打开，对所有项目生效
    second = in_background(b, monkeypatch, tmp_path)
    assert working(nexus_data) == ["alpha", "beta"] and b.status()["waiting"] == {}
    assert tick(c, monkeypatch) is None and len(calls(tmp_path)) == 2
    st = c.status()
    held = st["waiting"]["T-001"]["held"]  # 等待提示和「三家现在在做」都有两个任务
    assert [h["project"] for h in held] == ["alpha", "beta"] and held == st["global"]["agents"]["codex"]
    assert not st["tasks"].get("T-001", {}).get("paused") and st["global"]["parallel"] == {"on": True, "problem": ""}
    a.stop()  # 立即停止只停自己的，另一个项目里的同一个 AI 不受影响
    assert first.wait(WAIT) and working(nexus_data) == ["beta"] and b.status()["running"] and not second.is_set()
    third = in_background(c, monkeypatch, tmp_path)  # 空出来的名额给第三个项目
    assert working(nexus_data) == ["beta", "gamma"]
    b.stop(), c.stop()
    assert second.wait(WAIT) and third.wait(WAIT) and working(nexus_data) == []


def test_rework_and_first_implementation_run_together(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "hang")
    a, b = make("alpha"), make("beta")
    (b.project / ".nexus/auto/first.md").write_bytes((TEMPLATES / "auto/first.md").read_bytes())
    git(b.project, "add", ".nexus/auto/first.md")
    git(b.project, "commit", "-q", "--no-verify", "-m", "first template")
    b.enable(True)
    review(a)
    starter.create(b, {"title": "新任务", "spec": "规格", "implementer": "claude", "auto_start": True})
    assert tick(a, monkeypatch) == "codex review T-001"
    done = [in_background(a, monkeypatch, tmp_path)]
    assert a.status()["running"]["role"] == "implement"
    assert tick(b, monkeypatch) is None  # 关闭时排队
    switch(nexus_data, True)
    done.append(in_background(b, monkeypatch, tmp_path))
    assert sorted((h["project"], h["role"]) for h in shared.busy(nexus_data, "claude")) == [("alpha", "implement"), ("beta", "first")]
    a.stop(), b.stop()
    assert all(d.wait(WAIT) for d in done)


def test_same_project_never_gets_two(make, nexus_data, tmp_path, monkeypatch):
    switch(nexus_data, True)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    a = make("alpha")
    review(a)
    nx.create_task(a.db, "第二个", "规格")
    done = in_background(a, monkeypatch, tmp_path)
    assert tick(a, monkeypatch) is None and len(calls(tmp_path)) == 1
    mine = {"project": "alpha", "key": a.dir.name, "task": "T-002"}
    assert shared.try_hold(nexus_data, "codex", mine) is None  # 名额按项目区分，同一个项目占不到第二个
    with shared.try_hold(nexus_data, "codex", {**mine, "key": "同名的另一个目录"}):  # 按目录认，不按名字
        assert len(shared.busy(nexus_data, "codex")) == 2
    a.stop()
    assert done.wait(WAIT)


def test_unreadable_holder_counts_as_same_project(nexus_data):
    switch(nexus_data, True)
    with shared.try_hold(nexus_data, "codex", info("alpha")):
        (nexus_data / "agents/codex.json").write_text("坏了", encoding="utf-8")
        assert shared.busy(nexus_data, "codex") == [{"project": "？", "task": "？"}]
        assert shared.try_hold(nexus_data, "codex", info("beta")) is None  # 不能确认是不同项目，就不开第二个


# ---------- 释放 ----------


def test_turning_off_keeps_running_and_starts_no_second(nexus_data):
    switch(nexus_data, True)
    one, two = (shared.try_hold(nexus_data, "codex", info(n)) for n in ("alpha", "beta"))
    assert one and two
    switch(nexus_data, False)
    assert working(nexus_data) == ["alpha", "beta"]  # 正在做的不受影响
    one.close()
    assert working(nexus_data) == ["beta"] and shared.try_hold(nexus_data, "codex", info("gamma")) is None  # 第一把锁空着也不行
    two.close()
    with shared.try_hold(nexus_data, "codex", info("gamma")):
        assert working(nexus_data) == ["gamma"]


def test_one_failing_call_releases_only_its_own(make, nexus_data, tmp_path, monkeypatch):
    switch(nexus_data, True)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    a, b = make("alpha"), make("beta")
    review(a), review(b)
    done = in_background(a, monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "error")
    assert tick(b, monkeypatch) == "codex review T-001" and "没有按预期变化" in b.status()["tasks"]["T-001"]["paused"]
    assert working(nexus_data) == ["alpha"] and a.status()["running"]
    def crash(*_):
        raise RuntimeError("意外")
    b.resume("T-001")
    monkeypatch.setattr(b, "_invoke", crash)
    with pytest.raises(RuntimeError):
        tick(b, monkeypatch)
    assert working(nexus_data) == ["alpha"] and b.status()["running"] is None
    a.stop()
    assert done.wait(WAIT)


def test_killed_board_releases_only_its_own(nexus_data):
    switch(nexus_data, True)
    code = ("import json, sys, time; sys.path.insert(0, sys.argv[1]); from nexus.auto import globals as g; "
            "f = g.try_hold(sys.argv[2], 'codex', json.loads(sys.argv[3])); print('held' if f else 'busy', flush=True); time.sleep(60)")
    boards = []
    try:
        for name in ("alpha", "beta"):
            boards.append(subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(nexus_data), json.dumps(info(name))],
                                           stdout=subprocess.PIPE, text=True))
            assert first_line(boards[-1]).strip() == "held"
        assert shared.try_hold(nexus_data, "codex", info("gamma")) is None
        boards[0].kill()
        wait_until(lambda: working(nexus_data) == ["beta"], "被强制结束的看板由系统释放占用")
        with shared.try_hold(nexus_data, "codex", info("gamma")):
            assert working(nexus_data) == ["beta", "gamma"]
    finally:
        for p in boards:
            p.kill()
            p.communicate(timeout=WAIT)


# ---------- 指定的评审者正忙：排队 ----------


def test_pinned_reviewer_queues_then_reviews(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    a, b = make("alpha"), make("beta")
    review(a), review(b)
    starter.update(b, "T-001", {"reviewer": "codex"})
    done = in_background(a, monkeypatch, tmp_path)
    before = b.switch
    assert tick(b, monkeypatch) is None
    st = b.status()
    assert not st["tasks"].get("T-001", {}).get("paused") and st["waiting"]["T-001"]["held"][0]["project"] == "alpha"
    assert b.switch == before + 1  # 开始排队时看板刷新一次
    assert tick(b, monkeypatch) is None and b.switch == before + 1
    with monkeypatch.context() as m:
        m.setattr(quota.shared, "blockers", lambda *_: [])  # 选人时空着、占用时刚被抢走：也不暂停
        m.setattr(shared, "try_hold", lambda *_: None)
        assert tick(b, monkeypatch) is None and not b.status()["tasks"].get("T-001", {}).get("paused")
    a.stop()
    assert done.wait(WAIT) and len(calls(tmp_path)) == 1


def test_pinned_reviewer_runs_after_release(make, nexus_data, tmp_path, monkeypatch):
    b = make("beta")
    review(b)
    starter.update(b, "T-001", {"reviewer": "codex"})
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    with shared.try_hold(nexus_data, "codex", info("alpha")):
        assert tick(b, monkeypatch) is None and b.status()["waiting"]
    assert tick(b, monkeypatch) == "codex review T-001" and b.status()["waiting"] == {}  # 空出来就自动评审，不用人点继续
    assert nx.task_detail(b.db, 1)["task"]["status"] == "approve"


# ---------- 同时计数、限流和额度数字 ----------


def test_concurrent_counts_are_not_lost_and_stop_at_limit(nexus_data):
    nexus_data.mkdir(parents=True, exist_ok=True)
    (nexus_data / "limits.toml").write_text("daily_runs_total = 30\n", encoding="utf-8")
    results: list[str | None] = []
    def run(name: str) -> None:
        for _ in range(20):
            results.append(shared.take(nexus_data, name))
    together(lambda: run("alpha"), lambda: run("beta"))
    st = saved(nexus_data, "auto-global.json")
    assert results.count(None) == st["runs"] == sum(st["by_project"].values()) == 30  # 一次不多、一次不少
    assert all("全局上限 30 次" in r for r in results if r)


def test_two_running_projects_count_and_both_stop_at_limit(make, nexus_data, tmp_path, monkeypatch):
    switch(nexus_data, True)
    (nexus_data / "limits.toml").write_text("daily_runs_total = 2\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    a, b = make("alpha"), make("beta")
    review(a), review(b)
    done = [in_background(auto, monkeypatch, tmp_path) for auto in (a, b)]
    assert saved(nexus_data, "auto-global.json")["by_project"] == {"alpha": 1, "beta": 1}
    a.stop(), b.stop()
    assert all(d.wait(WAIT) for d in done)
    a.enable(True), b.enable(True)
    assert tick(a, monkeypatch) is None and tick(b, monkeypatch) is None and len(calls(tmp_path)) == 2
    assert working(nexus_data) == []


def test_later_automatic_limit_wins(make, nexus_data):
    a, b = make("alpha"), make("beta")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    far, near = now + timedelta(days=3), now + timedelta(hours=2)
    for auto, until in ((a, far), (b, near)):  # 两个项目差不多同时识别到额度用完，较晚的恢复时间不能被盖掉
        nx.create_task(auto.db, "任务", "规格")
        quota.handle(auto, "T-001", "implement", "claude", until)
    assert saved(nexus_data, "agent-limits.json")["claude"]["until"] == far.isoformat()
    assert {nx.active_limit_until(x.db, "claude") for x in (a, b)} == {far.isoformat()}
    nx.set_agent_limit(a.db, "claude", near.isoformat(), quota.MEMO)  # 人在面板上改早仍然有效
    assert saved(nexus_data, "agent-limits.json")["claude"]["until"] == near.isoformat()


def test_claude_usage_from_two_calls(nexus_data):
    nexus_data.mkdir(parents=True, exist_ok=True)
    reset = int(time.time()) + 3600
    def event(used: float, at: int = reset) -> str:
        window = {"utilization": used, "resetsAt": at}
        return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": window, "seven_day": window}}})
    def left() -> float:
        return usage.read(nexus_data, "claude")["windows"]["5h"]["remaining"]
    since = datetime.now(timezone.utc).isoformat(timespec="seconds")
    usage.claude(nexus_data, event(0.6), None, True, since)
    usage.claude(nexus_data, event(0.5), None, True, since)  # 同时在跑、后结束的那个带的是较早的数字
    assert left() == 40
    usage.claude(nexus_data, "", "失败", True, since)
    assert left() == 40
    usage.claude(nexus_data, event(0.1, reset + 18000), None, True, since)  # 窗口已经重置：重置时间更晚的才是新的
    assert left() == 90
    later = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(timespec="seconds")
    usage.claude(nexus_data, event(0.05, reset + 18000), None, True, later)  # 之后才开始的调用：照常用它的数字
    assert left() == 95


# ---------- 开关文件和接口 ----------


@pytest.mark.parametrize("content", ["不是 JSON", "", "[]", "true", "{}", '{"enabled": 1}', '{"enabled": "true"}', '{"enabled": true, "x": 1}', b"\xff\xfe"])
def test_bad_switch_file_means_off_with_reason(make, nexus_data, content):
    nexus_data.mkdir(parents=True, exist_ok=True)
    (nexus_data / shared.SWITCH).write_bytes(content if isinstance(content, bytes) else content.encode())
    a = make("alpha")
    got = a.status()["global"]["parallel"]
    assert got["on"] is False and shared.SWITCH in got["problem"] and "按关闭处理" in got["problem"]
    with shared.try_hold(nexus_data, "codex", info("alpha")):
        assert shared.try_hold(nexus_data, "codex", info("beta")) is None
    assert routes.set_parallel(a, True)["global"]["parallel"] == {"on": True, "problem": ""}  # 重新点一次就改写好


def test_missing_switch_file_means_off(make, nexus_data):
    got = make("alpha").status()["global"]["parallel"]
    assert got["on"] is False and "还没有设置过" in got["problem"] and not (nexus_data / shared.SWITCH).exists()


def test_switch_that_cannot_be_saved_reports(make, nexus_data, monkeypatch):
    a = make("alpha")
    monkeypatch.setattr(shared, "WAIT", 0.1)
    with shared._lock(nexus_data / "agents/gate.lock"):
        with pytest.raises(NexusError, match="开关没有保存"):
            routes.set_parallel(a, True)
    assert not shared.parallel(nexus_data)[0]


def test_switch_endpoint_needs_board_origin(app_client):
    app, c = app_client
    root, url = app.state.auto.root, "/api/auto/parallel"
    for origin in ("", "http://evil.example"):
        assert c.post(url, json={"on": True}, headers={"Origin": origin}).status_code == 403
    assert not (root / shared.SWITCH).exists()
    for body in ({}, {"on": 1}, {"on": "true"}, {"on": None}):
        assert c.post(url, json=body).status_code == 400
    assert not (root / shared.SWITCH).exists()
    for on in (True, False):
        assert c.post(url, json={"on": on}).json()["global"]["parallel"] == {"on": on, "problem": ""}
        assert shared.parallel(root) == (on, "") and c.get("/api/auto/state").json()["global"]["parallel"]["on"] is on
