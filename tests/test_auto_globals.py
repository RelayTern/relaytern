"""H3 全局额度（nexus/auto/globals.py）：两个项目（两个项目目录、两个任务库）的自动流转共用同一个数据目录。

沿用 test_auto.py 的假 CLI（claude / codex / agy 换成 python fake_auto_cli.py），测试绝不会启动真实的 CLI。
tick() 同步执行一次调度；假 CLI 启动时复制当时的环境，所以每次 tick 之前把 FAKE_AUTO_DB 设成这个项目的任务库。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from nexus import db as nx
from nexus.auto import globals as shared, quota
from nexus.auto.scheduler import Auto

from .conftest import commit_all, copied, first_line
from .test_auto import ROOT, WAIT, auto_repo, calls, configure, fake_clis, to_review, wait_until  # noqa: F401
from .test_quota import out


def later(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat(timespec="seconds")


def saved(root: Path, name: str):
    return json.loads((root / name).read_text(encoding="utf-8"))


@pytest.fixture
def make(tmp_path, nexus_data):
    """建一个打开了开关的项目（目录名就是项目名，各有自己的任务库），都用同一个数据目录 nexus_data。"""
    made: list[Auto] = []

    def _make(name: str, **values) -> Auto:
        repo = copied(tmp_path / name, auto_repo)
        if values:
            configure(repo, **values)
            commit_all(repo, "configure")
        dbp = tmp_path / f"{name}-db" / "nexus.db"
        nx.init_db(dbp)
        auto = Auto(repo, dbp, nexus_data, interval=None)
        auto.enable(True)
        made.append(auto)
        return auto

    yield _make
    for auto in made:
        auto.close()


def tick(auto: Auto, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_DB", str(auto.db))
    return auto.tick()


def review(auto: Auto, implementer: str = "claude") -> int:
    return to_review(auto.db, auto.project, implementer)


def in_background(auto: Auto, monkeypatch, tmp_path) -> threading.Event:
    """在后台线程里让 auto 调起一次，等假 CLI 真正启动（这时 agent 锁已经拿到）。"""
    monkeypatch.setenv("FAKE_AUTO_DB", str(auto.db))
    count = lambda: sum(Path(c["cwd"]).name == auto.project.name for c in calls(tmp_path))  # noqa: E731
    done, before = threading.Event(), count()
    threading.Thread(target=lambda: (auto.tick(), done.set()), daemon=True).start()
    wait_until(lambda: count() > before, f"{auto.project.name} 调起 CLI")
    return done


# ---------- agent 锁：同一个 agent 同时只在一个项目工作 ----------


def test_busy_agent_is_not_launched_twice_and_other_project_picks_next_reviewer(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    a, b = make("alpha"), make("beta")
    review(a), review(b, "agy")
    done = in_background(a, monkeypatch, tmp_path)
    [info] = shared.busy(nexus_data, "codex")
    assert (info["project"], info["task"], info["role"]) == ("alpha", "T-001", "review")
    assert shared.try_hold(nexus_data, "codex", {"project": "beta", "key": "beta"}) is None  # 拿不到：默认同一个 agent 不会被第二个项目调起
    assert b.status()["global"]["agents"] == {"claude": [], "codex": [info], "agy": []}  # 别的项目也看得到它在哪工作
    assert tick(b, monkeypatch) == "claude review T-001" and nx.task_detail(b.db, 1)["task"]["status"] == "approve"
    assert [(c["name"], Path(c["cwd"]).name) for c in calls(tmp_path)] == [("codex", "alpha"), ("claude", "beta")]
    a.stop()
    assert done.wait(WAIT) and shared.busy(nexus_data, "codex") == []  # CLI 结束后释放
    assert shared.busy(nexus_data, "claude") == []


def test_only_candidate_busy_waits_without_pausing_then_runs(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    a, b = make("alpha"), make("beta", reviewer_order=["codex"])
    review(a), review(b)
    done = in_background(a, monkeypatch, tmp_path)
    for _ in range(2):
        assert tick(b, monkeypatch) is None
    st = b.status()
    assert st["enabled"] and not st["tasks"].get("T-001", {}).get("paused") and len(calls(tmp_path)) == 1  # 不暂停，只等待
    w = st["waiting"]["T-001"]
    assert (w["agent"], [(h["project"], h["task"]) for h in w["held"]]) == ("codex", [("alpha", "T-001")])
    assert st["runs"] == 0 and st["global"]["runs"] == 1  # 没调起就不计数
    a.stop()
    assert done.wait(WAIT)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert tick(b, monkeypatch) == "codex review T-001" and b.status()["waiting"] == {}


def test_agent_lock_released_when_holder_process_exits(nexus_data):
    info, beta = {"project": "示例项目", "key": "a", "task": "T-003", "role": "review", "since": "2026-12-17T08:00:00+00:00"}, {"project": "beta", "key": "b"}
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); from nexus.auto import globals as g; "
            "f = g.try_hold(sys.argv[2], 'codex', json.loads(sys.stdin.readline())); print('held' if f else 'busy', flush=True); "
            "sys.stdin.read()")
    holder = subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(nexus_data)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, encoding="utf-8")
    try:
        holder.stdin.write(json.dumps(info) + "\n")  # 只用 ASCII 传过去：子进程 stdin 的编码随系统
        holder.stdin.flush()
        assert first_line(holder).strip() == "held"
        assert shared.busy(nexus_data, "codex") == [info]
        assert shared.try_hold(nexus_data, "codex", beta) is None
    finally:
        holder.communicate("", timeout=WAIT)
    wait_until(lambda: shared.busy(nexus_data, "codex") == [], "持锁进程退出后由系统释放")
    assert saved(nexus_data, "agents/codex.json") == info  # .json 留着旧内容，但锁没人占着就不相信它
    f = shared.try_hold(nexus_data, "codex", beta)
    assert f is not None and saved(nexus_data, "agents/codex.json") == beta
    f.close()


def test_status_does_not_create_agent_lock_files(make, nexus_data):
    a = make("alpha")
    assert a.status()["global"]["agents"] == {"claude": [], "codex": [], "agy": []}
    assert not (nexus_data / "agents").exists()


# ---------- 全局每日计数和上限 ----------


def test_global_limit_stops_both_projects_and_project_limit_still_applies(make, nexus_data, tmp_path, monkeypatch):
    (nexus_data / "limits.toml").write_text("daily_runs_total = 3\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    a, b = make("alpha"), make("beta", daily_runs=1)
    review(a), review(b)
    assert tick(b, monkeypatch) == "codex review T-001"
    assert tick(b, monkeypatch) is None  # beta 自己的上限 1 次先到（全局还剩 2 次）
    assert tick(a, monkeypatch) == "codex review T-001" and tick(a, monkeypatch) == "claude implement T-001"
    assert tick(a, monkeypatch) is None  # 全局 3 次到了；alpha 自己的上限（12）还没到
    assert shared.busy(nexus_data, "codex") == []  # 到了上限不启动：agent 锁已释放
    g = a.status()["global"]
    assert (g["runs"], g["limit"], g["project_runs"], g["problem"]) == (3, 3, 2, "") and b.status()["global"]["project_runs"] == 1
    assert saved(nexus_data, "auto-global.json") == {"day": date.today().isoformat(), "runs": 3, "by_project": {"alpha": 2, "beta": 1}}
    path = b.dir / "state.json"  # beta 自己的计数换到第二天：全局上限仍然挡住它
    path.write_text(json.dumps({**saved(b.dir, "state.json"), "day": (date.today() - timedelta(days=1)).isoformat()}), encoding="utf-8")
    assert tick(b, monkeypatch) is None and len(calls(tmp_path)) == 3
    assert not any(t["paused"] for auto in (a, b) for t in auto.status()["tasks"].values())  # 到了上限只是不调起，不暂停任务


def test_global_count_starts_from_zero_on_a_new_day(make, nexus_data, tmp_path, monkeypatch):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    (nexus_data / "auto-global.json").write_text(json.dumps({"day": yesterday, "runs": 50, "by_project": {"alpha": 50}}), encoding="utf-8")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    a = make("alpha")
    review(a)
    assert a.status()["global"]["runs"] == 0
    assert tick(a, monkeypatch) == "codex review T-001"
    assert saved(nexus_data, "auto-global.json") == {"day": date.today().isoformat(), "runs": 1, "by_project": {"alpha": 1}}


@pytest.mark.parametrize("content", ["daily_runs_total = ", "daily_runs_total = 0", "daily_runs_total = 1001",
                                     'daily_runs_total = "10"', "daily_runs_total = 2.5", "other = 1"])
def test_limits_file_missing_means_50_and_bad_file_blocks_with_reason(make, nexus_data, tmp_path, monkeypatch, content):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    a = make("alpha")
    review(a)
    g = a.status()["global"]
    assert (g["limit"], g["problem"], g["file"]) == (50, "", str(nexus_data.resolve() / "limits.toml"))  # 没有文件按 50
    (nexus_data / "limits.toml").write_text(content + "\n", encoding="utf-8")
    assert tick(a, monkeypatch) is None and calls(tmp_path) == []
    st = a.status()
    assert st["global"]["limit"] is None and "limits.toml" in st["global"]["problem"] and "不调起" in st["global"]["problem"]
    assert st["enabled"] and not st["tasks"].get("T-001", {}).get("paused")  # 不静默放行，也不暂停任务
    assert not (nexus_data / "auto-global.json").exists() and shared.busy(nexus_data, "codex") == []
    (nexus_data / "limits.toml").write_text("daily_runs_total = 1\n", encoding="utf-8")  # 每次调起前都重新读
    assert tick(a, monkeypatch) == "codex review T-001"


def test_bad_global_counter_blocks_with_reason(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    a = make("alpha")
    review(a)
    (nexus_data / "auto-global.json").write_text("不是 JSON", encoding="utf-8")
    assert tick(a, monkeypatch) is None and calls(tmp_path) == []
    assert "全局计数文件" in a.status()["global"]["problem"] and a.status()["global"]["runs"] is None


# ---------- 全局限流 ----------


def test_limit_marked_in_one_project_applies_to_all_until_cleared(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    a, b = make("alpha", reviewer_order=["codex"]), make("beta", reviewer_order=["codex"])
    review(a), review(b)
    until = later(hours=2)
    nx.set_agent_limit(a.db, "codex", until, "人设的")
    assert saved(nexus_data, "agent-limits.json") == {"codex": {"until": until, "memo": "人设的", "project": "alpha"}}
    assert nx.active_limit_until(b.db, "codex") == until
    for _ in range(2):  # 别的项目标记的（人设的也一样）：beta 跳过 codex，只等待、不暂停
        assert tick(b, monkeypatch) is None
    st = b.status()
    assert st["enabled"] and not st["tasks"].get("T-001", {}).get("paused") and calls(tmp_path) == []
    for auto in (a, b):  # 页面据此写明在等什么（T-144）
        shown = auto.board_status()
        assert shown["candidates"] == {"T-001": ["codex"]} and shown["limited"] == {"codex": {"until": until, "auto": False, "origin": "（来自 alpha）"}}
    assert tick(a, monkeypatch) is None  # 标记它的项目自己：人设的限流照旧暂停，原因写明来自哪个项目
    assert f"codex 被标记限流至 {until}（来自 alpha）" in a.status()["tasks"]["T-001"]["paused"]
    nx.set_agent_limit(a.db, "codex", None, None)  # 清空时全局一起清空
    assert saved(nexus_data, "agent-limits.json") == {} and nx.active_limit_until(b.db, "codex") is None
    assert tick(b, monkeypatch) == "codex review T-001"  # 清空后下一次检查直接恢复，不用人点继续
    nx.set_agent_limit(a.db, "codex", later(seconds=-5), "已过期")  # 过期的忽略
    assert nx.active_limit_until(b.db, "codex") is None and nx.active_limit_until(a.db, "codex") is None
    a.resume("T-001")
    assert tick(a, monkeypatch) == "codex review T-001"


def test_limit_expiry_from_other_project_resumes_without_human(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    a, b = make("alpha"), make("beta", reviewer_order=["codex"])
    review(b)
    data = {"codex": {"until": later(hours=1), "memo": "人设的", "project": "alpha"}}
    (nexus_data / "agent-limits.json").write_text(json.dumps(data), encoding="utf-8")
    assert tick(b, monkeypatch) is None and not b.status()["tasks"].get("T-001", {}).get("paused")
    data["codex"]["until"] = later(seconds=-5)  # 到期（文件里还留着）：下一次检查自动继续
    (nexus_data / "agent-limits.json").write_text(json.dumps(data), encoding="utf-8")
    assert tick(b, monkeypatch) == "codex review T-001"


def test_lock_timeouts_do_not_count_as_no_limit(make, nexus_data, tmp_path, monkeypatch):
    """全局限流锁、全局计数锁等不到时：不当作没有限流（任务只等待、不暂停），看板显示读不到的原因。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    monkeypatch.setattr(shared, "WAIT", 0.2)
    a = make("alpha", reviewer_order=["codex"])
    review(a)
    held = [shared._lock(nexus_data / "agent-limits.lock"), shared._lock(nexus_data / "auto-global.lock")]
    try:
        assert all(held) and nx.active_limit_until(a.db, "codex") and quota.waiting(a.db, ["codex"])
        assert tick(a, monkeypatch) is None and calls(tmp_path) == []
        st = a.status()
        assert not st["tasks"].get("T-001", {}).get("paused") and st["global"]["runs"] is None
        assert "暂时读不到全局计数" in st["global"]["problem"]
    finally:
        for f in held:
            f and f.close()
    assert a.status()["global"]["problem"] == "" and tick(a, monkeypatch) == "codex review T-001"


def test_summary_does_not_wait_for_global_count_lock(nexus_data):
    """看板取状态不等全局计数锁（调用方可能持有调度器的锁）：另一个句柄占着锁时立即返回读不到的提示；take() 仍照常等锁。"""
    nexus_data.mkdir(parents=True, exist_ok=True)
    held = shared._lock(nexus_data / "auto-global.lock")
    try:
        assert held and shared.WAIT >= 1
        start = time.monotonic()
        s = shared.summary(nexus_data, "alpha", ["codex"])
        assert time.monotonic() - start < 0.5
        assert s["runs"] is None and s["project_runs"] is None and "暂时读不到全局计数" in s["problem"]
    finally:
        held.close()
    s = shared.summary(nexus_data, "alpha", ["codex"])
    assert (s["runs"], s["problem"], s["project_runs"]) == (0, "", 0)


def test_later_of_project_and_global_limit_wins(make, nexus_data, tmp_path):
    a, b = make("alpha"), make("beta")
    far, near = later(hours=3), later(hours=1)
    nx.set_agent_limit(b.db, "codex", far, None)
    nx.set_agent_limit(a.db, "codex", near, None)  # 全局变成 alpha 标的较早时间，beta 任务库里仍是较晚的
    assert nx.active_limit_until(b.db, "codex") == far and nx.active_limit_until(a.db, "codex") == near
    other = tmp_path / "other-db" / "nexus.db"  # 没有看板登记的任务库（如 MCP 服务单独打开的）：不读写全局限流
    nx.init_db(other)
    nx.set_agent_limit(other, "claude", far, None)
    assert "claude" not in saved(nexus_data, "agent-limits.json") and nx.active_limit_until(other, "codex") is None


def test_quota_mark_goes_global_and_other_project_waits(make, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_QUOTA", out())
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    a, b = make("alpha"), make("beta", reviewer_order=["claude"])
    review(a), review(b, "codex")
    assert tick(a, monkeypatch) == "codex review T-001" and tick(a, monkeypatch) == "claude implement T-001"
    mark = saved(nexus_data, "agent-limits.json")["claude"]
    assert (mark["memo"], mark["project"], mark["until"]) == (quota.MEMO, "alpha", nx.active_limit_until(a.db, "claude"))
    assert quota.active(b.db) == {} and quota.waiting(b.db, ["claude"])  # beta 自己的任务库里没有标记，也能看到全局的
    for _ in range(2):
        assert tick(b, monkeypatch) is None
    st = b.status()
    assert st["enabled"] and not st["tasks"].get("T-001", {}).get("paused") and len(calls(tmp_path)) == 2  # 等待，不暂停
    for auto in (a, b):  # 页面写「额度用完，预计 … 恢复」（T-144）：返工的 alpha 和等评审的 beta 都在等 claude
        shown = auto.board_status()
        assert shown["candidates"] == {"T-001": ["claude"]} and shown["limited"]["claude"] == {"until": mark["until"], "auto": True, "origin": "（来自 alpha）"}


def test_board_lists_who_could_take_each_task(make, monkeypatch):
    """要自动接着做的任务和能做它的几家（T-144）：和调度器选人用同一份名单，去掉实现方；人做的、开关关着的也照实列。只读，不改任何状态。"""
    a = make("alpha", reviewer_order=["claude", "codex", "agy"])
    assert a.board_status()["candidates"] == {} == a.board_status()["limited"]
    review(a)
    nx.create_task(a.db, "人安排的", "## 验收标准\n- 无")
    before = a.status()
    assert a.board_status()["candidates"] == {"T-001": ["codex"]} and a.status() == before
    a.enable(False)
    st = a.board_status()
    assert not st["enabled"] and st["candidates"] == {"T-001": ["codex"]}
    a.enable(True)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    assert tick(a, monkeypatch) == "codex review T-001"
    assert a.board_status()["candidates"] == {"T-001": ["claude"]}  # 返工只能是原来的实现方
