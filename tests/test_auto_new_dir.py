"""T-108：启用任务目录后，自动开工的新任务由调度器先建任务目录再调起；Claude 在任务目录里做实现时追加固定的 --allowedTools。

三家 CLI 和测试命令都是假的（沿用 test_auto.py、test_checks.py），仓库和任务目录都在 tmp_path 里。tick() 同步执行一次调度。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from nexus import commit, db as nx, flow, merge, worktree
from nexus.auto import scheduler, starter
from nexus.gitops import Git

from .conftest import commit_all, git
from .test_auto import FIXED, calls, draft_command, fake_clis, make, project, review_args, status  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_checks import FAKE, REVIEW, REWORK, TEST, enable_tests, paused, real_test_process, result, runs, use  # noqa: F401
from .test_prepare import ON, put_flow
from .test_worktree import state

FIRST, MCP = "claude first T-001", FIXED


@pytest.fixture(autouse=True)
def on_main(first_md, project, monkeypatch):  # noqa: F811
    """主目录在 main 分支上，假 CLI 知道主目录在哪。"""
    git(project, "branch", "-M", "main")
    monkeypatch.setenv("NEXUS_PROJECT", str(project))


@pytest.fixture
def path(project) -> Path:  # noqa: F811
    """T-001 的任务目录应该在的位置。"""
    return project.with_name("repo-wt") / "T-001"


@pytest.fixture
def auto(make, project):  # noqa: F811
    """启用了任务目录、打开了开关的 Auto，还没有任务。"""
    put_flow(project, ON)
    return make()


def untouched(auto, tmp_path, dbp) -> None:
    """没有调起 CLI，没有占轮数和每日次数，任务没有变。"""
    st = auto.status()
    assert calls(tmp_path) == [] and st["runs"] == 0 and st["running"] is None and status(dbp, 1) == "todo"
    assert st["tasks"].get("T-001", {"rounds": 0})["rounds"] == 0


# ---------- 完整流程 ----------


def test_from_auto_start_to_merge_without_preparing(make, project, path, dbp, tmp_path):  # noqa: F811
    put_flow(project, ON)
    enable_tests(project, command=(sys.executable, FAKE))
    auto = make()
    new(auto)
    before, base = state(project), git(project, "rev-parse", "main").strip()
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    row = worktree.record(dbp, 1)
    assert (row["worktree"], row["branch"], row["sync_commit"]) == (str(path), "task/T-001", base)
    use(path, "pass")
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None] and result(auto)["state"] == "pass"
    assert {Path(c["cwd"]).resolve() for c in calls(tmp_path)} == {path.resolve()} and len(runs(path)) == 1
    assert {k: state(project)[k] for k in ("status", "files", "head")} == {k: before[k] for k in ("status", "files", "head")}

    out = merge.commit_done(dbp, Git(project), 1, "feat: 任务", False)
    assert out["clean"]["status"] == "已清理" and status(dbp, 1) == "done"
    new_commits = git(project, "rev-list", "--parents", f"{base}..main").splitlines()
    assert sorted(new_commits) == sorted([f"{out['merge']} {base} {out['commit']}", f"{out['commit']} {base}"])  # 一个合并提交，一个任务提交
    assert "claude 返工" in (project / "app.py").read_text(encoding="utf-8") and git(project, "status", "--porcelain") == ""
    assert not path.exists() and git(project, "branch", "--list", "task/*") == "" and worktree.record(dbp, 1) is None
    assert git(project, "worktree", "list", "--porcelain").count("worktree ") == 1 and auto.enabled


def test_dirty_main_does_not_hold_new_task(auto, project, path, dbp):  # noqa: F811
    """主目录里没提交的改动，包括受保护路径的，都不挡开工，也原样保留。"""
    new(auto)
    (project / "app.py").write_text("人改到一半\n", encoding="utf-8")
    (project / "mine.txt").write_text("人新建的\n", encoding="utf-8")
    (project / "AGENTS.md").write_text("人在改规则\n", encoding="utf-8")
    before = state(project)
    st = auto.board_status()
    assert not st.get("dirty") and "start_error" not in st  # 看板不提示去清理主目录
    assert [auto.tick(), auto.tick()] == [FIRST, REVIEW] and status(dbp, 1) == "approve"
    assert {k: state(project)[k] for k in ("status", "files", "head")} == {k: before[k] for k in ("status", "files", "head")}
    assert (path / "app.py").read_text(encoding="utf-8") == "print('claude 返工')\n" and not (path / "mine.txt").exists()
    assert auto.enabled and auto.status()["halt"] == ""


# ---------- 建不成：只暂停这个任务 ----------


def taken_branch(project):  # noqa: F811
    git(project, "branch", "task/T-001")
    return "分支 task/T-001 已经存在", lambda: git(project, "branch", "-D", "task/T-001")


def elsewhere(project):  # noqa: F811
    git(project, "checkout", "-q", "-b", "other")
    return "不在目标分支 main 上", lambda: git(project, "checkout", "-q", "main")


def half_done(project):  # noqa: F811
    """检出到一半失败。"""
    (project / ".gitattributes").write_text("*.py filter=broken\n", encoding="utf-8")
    commit_all(project, "attrs")
    git(project, "config", "filter.broken.smudge", "exit 1")
    git(project, "config", "filter.broken.required", "true")
    return "没有建成", lambda: git(project, "config", "--remove-section", "filter.broken")


def bad_flow(project):  # noqa: F811
    put_flow(project, "[flow\n")
    return "不是合格的 TOML", lambda: put_flow(project, ON)


@pytest.mark.parametrize("how", [taken_branch, elsewhere, half_done, bad_flow], ids=lambda f: f.__name__)
def test_failure_pauses_only_this_task(auto, project, path, dbp, tmp_path, how):  # noqa: F811
    new(auto)
    why, undo = how(project)
    before = state(project)
    assert auto.tick() is None
    untouched(auto, tmp_path, dbp)
    assert paused(auto).startswith(f"{starter.NO_DIR}：") and why in paused(auto) and auto.enabled and auto.status()["halt"] == ""
    assert state(project) == before and worktree.record(dbp, 1) is None and not path.exists()
    assert auto.tick() is None and calls(tmp_path) == []  # 暂停着，不反复重试
    undo()
    auto.resume(1)
    assert auto.tick() == FIRST and path.is_dir()


def test_failure_does_not_hold_other_tasks(auto, project, path, dbp):  # noqa: F811
    new(auto), new(auto, title="第二个")
    taken_branch(project)
    assert [auto.tick(), auto.tick()] == [None, "claude first T-002"]
    assert (status(dbp, 1), status(dbp, 2)) == ("todo", "review") and path.with_name("T-002").is_dir() and not path.exists()


def test_blocked_by_human_while_creating_is_not_paused(auto, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    new(auto)
    real = flow.target_commit

    def late(repo, target):
        if isinstance(repo, worktree.Repo) and status(dbp, 1) == "todo":
            nx.block(dbp, Git(project), 1)
        return real(repo, target)

    monkeypatch.setattr(flow, "target_commit", late)
    assert auto.tick() is None and status(dbp, 1) == "blocked" and calls(tmp_path) == []
    assert auto.status()["tasks"] == {} and worktree.record(dbp, 1) is None and auto.enabled


def test_busy_lock_is_retried_without_pause(auto, path, dbp, tmp_path):
    new(auto)
    with commit._lock:
        assert [auto.tick(), auto.tick()] == [None, None]
        untouched(auto, tmp_path, dbp)
        assert auto.status()["tasks"] == {} and auto.enabled and not path.parent.exists()
    assert auto.tick() == FIRST and path.is_dir()


# ---------- 开关代次 ----------


@pytest.mark.parametrize("how", ["stop", "off"])
def test_stopped_while_creating_keeps_dir_for_next_time(auto, path, dbp, tmp_path, monkeypatch, how):
    new(auto)
    real, made = worktree.Repo.write, []

    def write(repo, *args):  # git worktree add 运行期间人点了按钮
        made.append(args[:2])
        auto.stop() if how == "stop" else auto.enable(False)
        return real(repo, *args)

    monkeypatch.setattr(worktree.Repo, "write", write)
    assert auto.tick() is None and made == [("worktree", "add")]
    untouched(auto, tmp_path, dbp)
    row = worktree.record(dbp, 1)
    assert path.is_dir() and row and not auto.enabled and auto.status()["tasks"] == {}
    auto.enable(True)
    assert auto.tick() == FIRST and len(made) == 1 and worktree.record(dbp, 1) == row  # 直接用，不重建
    assert Path(calls(tmp_path)[0]["cwd"]).resolve() == path.resolve()


def test_stale_decision_creates_nothing(auto, path, dbp, tmp_path):
    new(auto)
    [task], switch = auto._tasks(), auto.switch
    auto.enable(False)
    auto.enable(True)
    assert auto._launch(task, starter.ROLE, "claude", auto.settings, switch) is None
    untouched(auto, tmp_path, dbp)
    assert not path.parent.exists() and worktree.record(dbp, 1) is None


# ---------- 不新建的任务 ----------


def test_started_first_implementation_stays_in_main(make, project, path, dbp, tmp_path):  # noqa: F811
    """启用前领取过又交还的自动开工任务，仍在主目录做。"""
    auto = make()
    new(auto)
    nx.claim(dbp, Git(project), "claude", 1)
    nx.handoff(dbp, Git(project), "claude", 1, "换个时间")
    put_flow(project, ON)
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    [call] = calls(tmp_path)
    assert Path(call["cwd"]).resolve() == project.resolve() and call["args"] == [*draft_command("claude", "implement")[1:], *MCP]
    assert worktree.record(dbp, 1) is None and not path.parent.exists()


def test_prepared_by_human_is_used_as_is(auto, project, path, dbp, monkeypatch):  # noqa: F811
    new(auto)
    row = worktree.prepare(dbp, Git(project), 1)
    monkeypatch.setattr(starter, "prepare", lambda *a: pytest.fail("不该再建"))
    assert auto.tick() == FIRST and worktree.record(dbp, 1) == row and row["worktree"] == str(path)


# ---------- Claude 的 --allowedTools ----------


def allowed(project: Path) -> list[str]:  # noqa: F811
    folder = [".venv", "Scripts", "python.exe"] if os.name == "nt" else [".venv", "bin", "python"]
    python = str(project.resolve().joinpath(*folder))
    return ["--allowedTools", f"Bash({python.replace(os.sep, '/')} -m pytest:*)", f"PowerShell({python} -m pytest:*)"]


def test_claude_implementing_in_task_dir_may_run_pytest(auto, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    """第一次实现和返工都追加，逐字核对；Codex 评审不追加。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    new(auto)
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, REWORK]
    first, review, rework = calls(tmp_path)
    assert first["args"] == rework["args"] == [*draft_command("claude", "implement")[1:], *MCP, *allowed(project)]
    assert review["args"] == draft_command("codex", "review")[1:]
    commands = [rule.partition("(")[2].removesuffix(":*)") for rule in allowed(project)[1:]]
    assert all(c in x["prompt"] for c in commands for x in (first, rework))  # 提示词里写的就是允许的写法
    assert "不用批准" not in review["prompt"]


def test_codex_implementer_and_claude_reviewer_get_nothing_extra(auto, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    new(auto, "codex")
    assert [auto.tick(), auto.tick()] == ["codex first T-001", "claude review T-001"]
    first, review = calls(tmp_path)
    assert first["args"] == draft_command("codex", "implement")[1:]
    assert review["args"] == [*review_args(), *MCP]
    assert "不用批准" not in first["prompt"] + review["prompt"]


def test_not_enabled_gets_nothing_extra(make, project, path, dbp, tmp_path):  # noqa: F811
    auto = make()
    new(auto)
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    [call] = calls(tmp_path)
    assert call["args"] == [*draft_command("claude", "implement")[1:], *MCP] and Path(call["cwd"]).resolve() == project.resolve()
    assert worktree.record(dbp, 1) is None and not path.parent.exists()


@pytest.mark.parametrize("folder", [".v env", ".venv(1)", ".venv,x"])
def test_path_needing_quotes_gets_no_rule(auto, tmp_path, monkeypatch, folder):
    """路径要加引号时和规则对不上，还可能被拆成别的规则：不追加，照常调起。"""
    monkeypatch.setattr(scheduler, "PYTHON", f"{folder}/python.exe")
    new(auto)
    assert auto.tick() == FIRST
    assert calls(tmp_path)[0]["args"] == [*draft_command("claude", "implement")[1:], *MCP]
