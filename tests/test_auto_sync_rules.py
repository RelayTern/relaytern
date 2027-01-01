"""T-113：「同步规则」和自动流转：同时发生时只有一方成功，同步以后照常接着自动返工、评审、第一次实现。

三家 CLI 是假的（沿用 test_auto_task_dir.py），仓库和任务目录都在 tmp_path 里。tick() 同步执行一次调度。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nexus import commit, sync, worktree
from nexus import db as nx
from nexus.auto import starter
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import git
from .test_auto import calls, fake_clis, make, project, status  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_auto_sync import advance
from .test_auto_task_dir import FIRST, begin, on_main  # noqa: F401
from .test_checks import REVIEW, REWORK, real_test_process  # noqa: F401
from .test_sync import write

RULES = {".nexus/CONFIRMED.md": "新的裁定\n", "AGENTS.md": "新的协议\n"}


def go(auto) -> dict:
    """和看板按钮一样：先经过 auto.hold。"""
    return sync.rules(auto.db, auto.git, 1, lambda take: auto.hold(1, take))


def sync_commit(auto) -> str:
    return worktree.record(auto.db, 1)["sync_commit"]


def fine(auto) -> None:
    st = auto.status()
    assert st["enabled"] and st["halt"] == "" and st["tasks"].get("T-001", {"paused": ""})["paused"] == ""


def test_every_step_goes_on_after_sync(begin, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    """第一次实现之前、待评审、打回以后各同步一次：同步不改变下一步该做什么，也不会因为规则变了而停下。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto, path = begin()
    seen = []
    for step in (FIRST, REVIEW, REWORK):
        to = advance(project, {k: f"{v}{step}\n" for k, v in RULES.items()})
        assert go(auto)["done"] and sync_commit(auto) == to
        assert (path / "AGENTS.md").read_text(encoding="utf-8").endswith(f"{step}\n")
        assert auto.tick() == step
        fine(auto)
        seen.append(status(dbp, 1))
    assert seen == ["review", "todo", "review"] and "claude 返工" in (path / "app.py").read_text(encoding="utf-8")
    assert [c["name"] for c in calls(tmp_path)] == ["claude", "codex", "claude"]


def test_same_rules_change_without_sync_point_would_halt(begin, project, dbp):  # noqa: F811
    """对照：只把 main 合进任务目录、不更新同步点，会被当成 agent 改了规则而整体停下；同步规则以后就不会。"""
    auto, path = begin()
    advance(project, RULES)
    git(path, "merge", "-q", "--ff-only", "main")
    assert auto.tick() is None and "AGENTS.md（已提交）" in auto.status()["halt"]
    assert go(auto)["done"]
    auto.enable(True)
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    fine(auto)


def test_tick_during_sync_does_not_start(begin, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    """同步做到一半（合并前、合并后还没更新同步点）调度器正好检查：不调起、不停下、不暂停；同步完就接着做。"""
    auto, _ = begin()
    to = advance(project, RULES)
    seen, real_git, real_synced = [], commit._git, nx.rules_synced
    monkeypatch.setattr(commit, "_git", lambda *a: (seen.append(auto.tick()), real_git(*a))[1])
    monkeypatch.setattr(nx, "rules_synced", lambda *a: (seen.append(auto.tick()), real_synced(*a))[1])
    assert go(auto)["done"] and seen == [None, None] and calls(tmp_path) == [] and sync_commit(auto) == to
    fine(auto)
    assert auto.status()["runs"] == 0 and auto.tick() == FIRST and status(dbp, 1) == "review"


def test_sync_during_review_wait_does_not_start_reviewer(begin, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    auto, _ = begin()
    assert auto.tick() == FIRST
    advance(project, RULES)
    seen, real = [], commit._git
    monkeypatch.setattr(commit, "_git", lambda *a: (seen.append(auto.tick()), real(*a))[1])
    assert go(auto)["done"] and seen == [None] and len(calls(tmp_path)) == 1
    assert auto.tick() == REVIEW and status(dbp, 1) == "approve"
    fine(auto)


@pytest.mark.parametrize("where", ["选好以后", "登记调用以后", "CLI 运行期间"])
def test_sync_while_starting_is_refused(begin, project, dbp, monkeypatch, where):  # noqa: F811
    auto, path = begin()
    old = sync_commit(auto)
    advance(project, RULES)
    errors = []

    def attempt() -> None:
        with pytest.raises(NexusError) as e:
            go(auto)
        errors.append(str(e.value))

    name = {"选好以后": "_needs_dir", "登记调用以后": "_update", "CLI 运行期间": "_invoke"}[where]
    real = getattr(auto, name)

    def then(*args, **kw):
        if auto.starting and not errors:  # _job 里也会调用 _needs_dir，那时还没有选定
            attempt()
        return real(*args, **kw)

    monkeypatch.setattr(auto, name, then)
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    [error] = errors
    assert "正要调起 T-001" in error and sync_commit(auto) == old and not nx.syncing(dbp, 1) and not (path / "AGENTS.md").exists()
    fine(auto)
    assert auto.starting is None and go(auto)["done"]  # 调用结束以后就可以了


def test_sync_finished_between_choosing_and_starting(begin, project, dbp, monkeypatch):  # noqa: F811
    """选好任务以后、占位之前同步完了：用的是新的同步点，运行以后不会误报 HEAD 变了。"""
    auto, path = begin()
    to, real = advance(project, RULES), auto._job
    monkeypatch.setattr(auto, "_job", lambda *a: (real(*a), go(auto))[0])
    assert auto.tick() == FIRST and sync_commit(auto) == to and status(dbp, 1) == "review"
    fine(auto)


def test_check_that_overlaps_sync_does_not_halt(begin, project, monkeypatch):  # noqa: F811
    """受保护路径检查读完同步点以后，同步才做完：看到的规则改动是合并带来的，不整体停下。"""
    auto, _ = begin()
    advance(project, RULES)
    real, done = Git.head, []

    def then(self):
        if self.sync and not done:
            done.append(1)
            assert go(auto)["done"]
        return real(self)

    monkeypatch.setattr(Git, "head", then)
    assert auto._guard(auto.settings, None, auto._tasks()[0]) is None
    fine(auto)
    assert auto._guard(auto.settings, None, auto._tasks()[0]) == sync_commit(auto)


def test_interrupted_sync_holds_only_that_task(begin, project, dbp):  # noqa: F811
    """上次断了、还没接着做完的任务不调起，也不挡别的任务。"""
    auto, _ = begin()
    new(auto, title="第二个")
    nx.hold_sync(dbp, 1)
    assert auto.tick() == "claude first T-002" and status(dbp, 1) == "todo"
    fine(auto)


def test_first_run_still_uses_first_prompt(begin, project, dbp):  # noqa: F811
    auto, path = begin()
    write(project, {"AGENTS.md": "x\n"})
    git(project, "add", "AGENTS.md")
    git(project, "commit", "-q", "--no-verify", "-m", "规则")
    go(auto)
    t = auto._tasks()[0]
    assert (t["first"], t["rework"]) == (0, None) and starter.agent(t, starter.read(auto)) == "claude"
    assert isinstance(path, Path)
