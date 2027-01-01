"""T-112：同步目标分支以后，自动流转重新测试、重新评审，再由人合并。

三家 CLI 和测试命令都是假的（沿用 test_auto_task_dir.py），仓库和任务目录都在 tmp_path 里。tick() 同步执行一次调度；
人点的按钮走看板接口。看板自己的 Auto 拿不到锁，不参与调度。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nexus import config, sync, web, worktree
from nexus import db as nx
from nexus.auto import checks, restart, scheduler
from nexus.gitops import Git

from .conftest import board, git
from .test_auto import calls, configure, fake_clis, make, project, status, wait_until  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_auto_task_dir import FIRST, begin, on_main  # noqa: F401
from .test_checks import REVIEW, REWORK, TEST, enable_tests, paused, real_test_process, result, runs, use  # noqa: F401
from .test_quota import quota_out  # noqa: F401
from .test_restart import crash
from .test_sync import LINES, final, first, write

MSG = "feat: 自动开工测试 (T-001)"


@pytest.fixture
def client(project, dbp, nexus_data):  # noqa: F811
    """在 Auto 建好以后才打开看板，锁总是在测试自己的 Auto 手里。"""
    opened = []

    def _open():
        opened.append(board(web.create_app(config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8765))))
        return opened[-1].__enter__()

    yield _open
    for c in opened:
        c.__exit__(None, None, None)


def advance(main: Path, files: dict) -> str:
    """目标分支多一个提交，只含这几个文件（看板自己生成的 .nexus/chat.toml 不带进去）。"""
    write(main, files)
    git(main, "add", "-f", "--", *files)
    git(main, "commit", "-q", "--no-verify", "-m", "main 上的新提交", "--", *files)
    return git(main, "rev-parse", "HEAD").strip()


def press(c, action: str, **body):
    return c.post(f"/api/tasks/1/{action}", json={"message": MSG, **body})


def refused(r, word: str) -> None:
    assert r.status_code == 400 and word in r.json()["error"], r.text


def rounds(auto) -> int:
    return auto.status()["tasks"]["T-001"]["rounds"]


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.fixture
def shared_file(project):  # noqa: F811
    """任务开始之前主分支上就有的文件，两边可以各改一头。"""
    advance(project, {"shared.txt": "".join(LINES)})


def to_same_file(auto, path: Path, project: Path, *ticks: str) -> None:  # noqa: F811
    """任务和目标分支改了同一个文件（没有文字冲突），已经评审通过。"""
    assert auto.tick() == FIRST
    write(path, first("shared.txt"))
    assert [auto.tick() for _ in ticks] == list(ticks)
    advance(project, {**final("shared.txt"), "later.txt": "main 新加的\n"})


# ---------- 完整走两遍 ----------


def test_other_file_sync_test_merge(begin, project, dbp, client):  # noqa: F811
    auto, path = begin("pass")
    c = client()
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, TEST]
    to = advance(project, {"later.txt": "main 新加的\n"})
    refused(press(c, "commit"), "请先「同步」")
    assert auto.tick() is None and len(runs(path)) == 1
    out = press(c, "sync").json()
    assert (out["result"], out["done"]) == (sync.TEST, True)
    refused(press(c, "commit"), "还没有全量测试通过的结果")
    assert auto.tick() == TEST and auto.tick() is None and len(runs(path)) == 2  # 只重测一次，不重新评审
    assert result(auto)["state"] == "pass" and auto.board_status()["tests"]["T-001"]["stale"] is False

    newest = advance(project, {"even-later.txt": "x\n"})  # 测试通过以后、合并之前目标分支又前进：再同步、再测一次
    assert newest != to
    refused(press(c, "commit"), "请先「同步」")
    assert git(project, "rev-parse", "main").strip() == newest and status(dbp, 1) == "approve"
    assert press(c, "sync").json()["done"]
    refused(press(c, "commit"), "还没有全量测试通过的结果")
    assert auto.tick() == TEST and len(runs(path)) == 3
    r = press(c, "commit")
    assert r.status_code == 200 and r.json()["clean"]["status"] == "已清理", r.text
    assert status(dbp, 1) == "done" and git(project, "rev-parse", "main^").strip() == newest
    assert text(project / "later.txt") == "main 新加的\n" and "claude 返工" in text(project / "app.py")
    assert auto.enabled and auto.status()["halt"] == "" and rounds(auto) == 1


def test_same_file_sync_review_test_merge(shared_file, begin, project, dbp, tmp_path, client):  # noqa: F811
    auto, path = begin("pass")
    c = client()
    to_same_file(auto, path, project, REVIEW, TEST)
    out = press(c, "sync").json()
    assert (out["result"], out["both"], out["task"]["status"]) == (sync.REVIEW, ["shared.txt"], "review")
    packet = nx.task_detail(dbp, 1, Git(project))["packet"]  # 评审方看到的只有本任务的改动
    assert "+任务改的" in packet and "later.txt" not in packet and "main 改的" not in packet and "main 新加的" not in packet
    was = auto.status()["runs"]
    assert auto.tick() == REVIEW and status(dbp, 1) == "approve"  # 由另一家评审
    assert (rounds(auto), auto.status()["runs"]) == (1, was + 1)  # 不计轮数，计每日次数
    assert "重新评审" in calls(tmp_path)[-1]["prompt"] and "重新评审" not in calls(tmp_path)[1]["prompt"]
    refused(press(c, "commit"), "没有对应这份清单的自动测试通过结果")
    assert auto.tick() == TEST and auto.tick() is None and len(runs(path)) == 2
    r = press(c, "commit")
    assert r.status_code == 200, r.text
    both = text(project / "shared.txt")
    assert both.startswith("任务改的\n") and both.endswith("main 改的\n") and text(project / "later.txt") == "main 新加的\n"
    assert status(dbp, 1) == "done" and auto.enabled and auto.status()["halt"] == ""


def test_no_test_starts_while_syncing(begin, project, dbp, client, monkeypatch):  # noqa: F811
    """同步做到一半（已经合并、还没更新任务）时调度器正好检查：不开始测试，不会把同步当成 agent 动了提交而整体停下。"""
    auto, path = begin("pass")
    c = client()
    assert [auto.tick(), auto.tick()] == [FIRST, REVIEW]  # 还没测过
    advance(project, {"later.txt": "x\n"})
    real, seen = nx.synced, []
    monkeypatch.setattr(nx, "synced", lambda *a: (seen.append(auto.tick()), real(*a))[1])
    assert press(c, "sync", tests_confirmed=True).json()["done"] and seen == [None] and runs(path) == []
    assert auto.tick() == TEST and auto.enabled and auto.status()["halt"] == ""


# ---------- 只改 .nexus/、[tests] 变了 ----------


def test_nexus_only_is_not_tested_again_but_changed_command_is(begin, project, dbp, client):  # noqa: F811
    """先只改 .nexus/ 里别的文件：不重测。然后 [tests] 变了：要重跑，而且跑的是新的命令——开关没有重新打开过，它记着的还是旧的。"""
    auto, path = begin("pass")
    c = client()
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, TEST]
    advance(project, {".nexus/tasks/T-099.md": "别的任务\n"})
    assert press(c, "sync").json()["result"] == sync.KEEP
    assert auto.tick() is None and len(runs(path)) == 1 and auto.board_status()["tests"]["T-001"]["stale"] is False
    checks.start(auto, 1)  # 「运行全量测试」按钮仍然可以重测
    wait_until(lambda: not auto.running, "测试没有结束")
    assert len(runs(path)) == 2 and result(auto)["state"] == "pass"
    assert c.get("/api/tasks/1/commit-preview").json()["confirm_tests"] is False  # 这时就可以合并（合并本身见 test_sync_board.py）

    toml = text(project / ".nexus" / "auto.toml")
    old = f"command = {json.dumps(list(auto.settings.tests[0]))}"
    assert old in toml
    advance(project, {".nexus/auto.toml": toml.replace(old, old[:-1] + ', "--new"]')})
    assert press(c, "sync").json()["result"] == sync.TEST
    refused(press(c, "commit"), "还没有全量测试通过的结果")
    assert auto.tick() == TEST and [r["args"] for r in runs(path)] == [[], [], ["--new"]]
    assert press(c, "commit").status_code == 200 and status(dbp, 1) == "done"
    assert (project / ".nexus" / "tasks" / "T-099.md").exists() and "claude 返工" in text(project / "app.py")


# ---------- 重测没通过 ----------


def test_failed_retest_goes_back_to_rework(begin, project, dbp, client):  # noqa: F811
    auto, path = begin("pass")
    c = client()
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, TEST]
    advance(project, {"later.txt": "x\n"})
    press(c, "sync")
    use(path, "fail")
    assert auto.tick() == TEST and status(dbp, 1) == "todo"
    use(path, "pass")
    write(path, {"extra.txt": "返工加的\n"})
    assert [auto.tick() for _ in range(2)] == [None, None]  # 任务目录里有来历不明的改动：照旧不启动
    (path / "extra.txt").unlink()
    assert [auto.tick(), auto.tick(), rounds(auto), auto.tick()] == [REWORK, REVIEW, 2, TEST]  # 返工以后的评审照常计轮数
    assert press(c, "commit").status_code == 200 and (project / "later.txt").exists()


# ---------- 轮数 ----------


def test_review_goes_on_after_max_rounds(shared_file, begin, project, dbp, client, monkeypatch):  # noqa: F811
    """已经到了轮数上限，同步引起的重新评审照样进行，之前因为上限暂停过也一样；因为别的原因暂停的不行。"""
    configure(project, max_rounds=1)
    git(project, "commit", "-q", "--no-verify", "-m", "configure", "--", ".nexus/auto.toml")
    auto, path = begin()
    to_same_file(auto, path, project, REVIEW)
    assert rounds(auto) == auto.settings.max_rounds == 1
    assert press(client(), "sync", tests_confirmed=True).json()["task"]["status"] == "review"
    task, *chosen = auto._job(auto._tasks(), auto.settings)  # 没有暂停：选的就是它，不会因为轮数到了而暂停
    assert (task["id"], chosen, paused(auto)) == (1, ["review", "codex"], "")
    auto._pause("T-001", "别的原因")
    assert auto.tick() is None and paused(auto) == "别的原因" and status(dbp, 1) == "review"
    auto._pause("T-001", f"{scheduler.LIMIT}，等你决定（上限 1 轮）")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    assert auto.tick() == REVIEW and status(dbp, 1) == "todo" and (rounds(auto), paused(auto)) == (1, "")
    assert auto.tick() is None and paused(auto).startswith(scheduler.LIMIT)  # 打回以后的返工照常受上限约束


def test_rework_after_resync_review_counts(shared_file, begin, project, dbp, client, monkeypatch):  # noqa: F811
    configure(project, max_rounds=2)  # 上限写小一点，少跑一轮返工和评审（T-116）
    git(project, "commit", "-q", "--no-verify", "-m", "configure", "--", ".nexus/auto.toml")
    auto, path = begin()
    to_same_file(auto, path, project, REVIEW)
    press(client(), "sync", tests_confirmed=True)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    assert [auto.tick(), rounds(auto), auto.tick(), auto.tick(), rounds(auto), auto.tick()] == [REVIEW, 1, REWORK, REVIEW, 2, None]
    assert paused(auto).startswith(scheduler.LIMIT)


def test_daily_limit_still_applies(shared_file, begin, project, dbp, client):  # noqa: F811
    configure(project, daily_runs=2)
    git(project, "commit", "-q", "--no-verify", "-m", "configure", "--", ".nexus/auto.toml")
    auto, path = begin()
    to_same_file(auto, path, project, REVIEW)
    press(client(), "sync", tests_confirmed=True)
    assert auto.tick() is None and status(dbp, 1) == "review" and auto.status()["runs"] == 2


def test_quota_does_not_refund_uncounted_round(shared_file, quota_out, make, project, dbp, client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    auto = make()
    path = Path(worktree.create_task(dbp, Git(project), new(auto, "codex"))["worktree"])
    assert auto.tick() == "codex first T-001"
    write(path, first("shared.txt"))
    assert auto.tick() == "claude review T-001" and rounds(auto) == 1
    advance(project, final("shared.txt"))
    press(client(), "sync", tests_confirmed=True)
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "quota")
    assert auto.tick() == "claude review T-001" and auto.state["quota"] == {"T-001": 1}
    assert rounds(auto) == 1 and status(dbp, 1) == "review" and auto.enabled


def test_interruption_does_not_refund_uncounted_round(shared_file, begin, make, project, dbp, client):  # noqa: F811
    auto, path = begin()
    to_same_file(auto, path, project, REVIEW)
    press(client(), "sync", tests_confirmed=True)
    with auto.cond:
        run = restart.record(auto, auto._tasks()[0], "review", "codex")
    assert run["round"] == 1  # 日志和提示词里的轮次也不往上加
    nx.claim(dbp, Git(project), "codex", 1)
    crash(auto)
    again = make()
    assert again.board_status()["interrupted"] == "T-001"
    restart.recover(again, "T-001")
    assert status(dbp, 1) == "review" and rounds(again) == 1 and again.tick() == REVIEW and rounds(again) == 1
