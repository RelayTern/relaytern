"""T-105：有任务目录的任务，自动流转（调起 CLI、全量测试、收截图）都在它的任务目录里进行。

三家 CLI 是 fake_auto_cli.py，测试命令是 fake_tests.py（沿用 test_auto.py、test_checks.py），仓库和任务目录都在 tmp_path 里。
假 CLI 从环境变量 NEXUS_PROJECT 知道主目录（真实 CLI 由 MCP 配置写明）。tick() 同步执行一次调度。
"""

from __future__ import annotations

import json
import sys
import threading
import venv
from pathlib import Path

import pytest

from nexus import db as nx, merge, worktree
from nexus.auto import checks, restart, scheduler
from nexus.gitops import Git

from .conftest import git
from .fake_tests import png
from .test_auto import calls, fake_clis, make, project, status, wait_until  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_checks import FAKE, REVIEW, REWORK, TEST, enable_tests, paused, real_test_process, result, runs, use  # noqa: F401
from .test_quota import quota_out, restore  # noqa: F401
from .test_restart import crash
from .test_worktree import state

FIRST, NOTE = "claude first T-001", "工作目录里没有 .venv"
PYTHON = next(p for p in (".venv/Scripts/python.exe", ".venv/bin/python") if ("Scripts" in p) == (sys.platform == "win32"))


@pytest.fixture(autouse=True)
def on_main(first_md, project, monkeypatch):  # noqa: F811
    """主目录在 main 分支上，假 CLI 知道主目录在哪。"""
    git(project, "branch", "-M", "main")
    monkeypatch.setenv("NEXUS_PROJECT", str(project))


@pytest.fixture
def begin(make, project, dbp):  # noqa: F811
    """建一个由 claude 自动开工的任务和它的任务目录，返回 (Auto, 任务目录)。tests：先配置 [tests]，假测试命令的行为写在任务目录里。"""
    def _begin(*tests: str, command=(sys.executable, FAKE)):
        if tests:
            enable_tests(project, command=command)
        auto = make()
        path = Path(worktree.create_task(dbp, Git(project), new(auto))["worktree"])
        if tests:
            use(path, *tests)
        return auto, path

    return _begin


def seen(auto) -> list[dict]:
    path = auto.dir / "T-001" / checks.MAIN
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save(path: Path, rel: str, text: str = "改了\n") -> None:
    """在任务目录里写一个文件并提交进任务分支。"""
    (path / rel).write_text(text, encoding="utf-8")
    git(path, "add", "-f", "--", rel)
    git(path, "commit", "-q", "--no-verify", "-m", "进任务分支", "--", rel)


def background(auto) -> threading.Thread:
    worker = threading.Thread(target=auto.tick, daemon=True)
    worker.start()
    return worker


# ---------- 完整流程 ----------


def test_whole_flow_runs_in_task_dir(begin, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto, path = begin("pass")
    before = state(project)
    assert [auto.tick(), auto.tick()] == [FIRST, REVIEW] and status(dbp, 1) == "todo"
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert [auto.tick(), auto.tick(), auto.tick(), auto.tick()] == [REWORK, REVIEW, TEST, None]
    assert status(dbp, 1) == "approve" and result(auto)["state"] == "pass" and auto.status()["halt"] == ""

    made = calls(tmp_path)
    assert [c["name"] for c in made] == ["claude", "codex", "claude", "codex"]
    assert {Path(c["cwd"]).resolve() for c in made} == {path.resolve()} == {Path(r["cwd"]).resolve() for r in runs(path)}
    for c in made:  # 由代码接在模板后面，写明目录、分支和主目录里的 python
        head, _, tail = c["prompt"].partition("以下由 Nexus 按这个任务的实际情况补充")
        assert head.strip() and NOTE in tail and "只在工作目录里读写" in tail
        assert all(str(x) in tail for x in (path, "task/T-001", auto.project / PYTHON))
    assert "claude 返工" in (path / "app.py").read_text(encoding="utf-8")
    assert state(project) == before and runs(project) == [] and seen(auto) == []  # 主目录什么都没动
    st = auto.board_status()
    assert st["tests"]["T-001"]["stale"] is False
    assert st["dirs"] == {"T-001": {"path": str(path), "branch": "task/T-001", "wait": "", "main": []}}


def test_task_without_dir_stays_in_main_directory(make, project, dbp, tmp_path):  # noqa: F811
    auto = make()
    new(auto)
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    [call] = calls(tmp_path)
    assert Path(call["cwd"]).resolve() == project.resolve() and NOTE not in call["prompt"]
    assert auto.board_status()["dirs"] == {} and seen(auto) == []


# ---------- 运行期间主目录有变化：不停，只记下 ----------


def test_human_may_edit_and_commit_in_main_while_running(begin, project, dbp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "human+submit")
    auto, path = begin("wait", "pass")
    old = git(project, "rev-parse", "HEAD")[:12]
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    [first] = seen(auto)
    assert (first["agent"], first["role"], first["round"]) == ("claude", "first", 1)
    assert first["changes"] == [f"HEAD（refs/heads/main {old} → refs/heads/main {git(project, 'rev-parse', 'HEAD')[:12]}）",
                                "app.py（已提交）", "mine.txt"]
    assert auto.tick() == REVIEW and len(seen(auto)) == 1  # 评审期间主目录没有再变：本来就有的改动不算

    worker = background(auto)
    wait_until(lambda: runs(path), "测试没有开始")
    (project / "mine.txt").write_text("人又改了一次，更长\n", encoding="utf-8")
    (project / "AGENTS.md").write_text("人在改规则\n", encoding="utf-8")  # 主目录里没提交的规则改动也不影响
    (path / "go.txt").write_text("", encoding="utf-8")
    worker.join(30)
    assert result(auto)["state"] == "pass" and status(dbp, 1) == "approve"
    st = auto.board_status()
    assert st["enabled"] and st["halt"] == "" and paused(auto) == ""
    assert [(m["agent"], m["role"], m["changes"]) for m in st["dirs"]["T-001"]["main"][1:]] == [("nexus", "test", ["AGENTS.md", "mine.txt"])]


def test_failure_to_look_at_main_is_noted_and_does_not_stop(begin, dbp, monkeypatch):
    auto, _ = begin()
    monkeypatch.setattr(worktree, "look", lambda *a: (_ for _ in ()).throw(nx.NexusError("git 出错")))
    assert auto.tick() == FIRST and status(dbp, 1) == "review" and auto.status()["halt"] == ""
    assert seen(auto)[0]["changes"] == ["没有查成：git 出错"]


def test_main_record_is_bounded(begin, project):  # noqa: F811
    auto, path = begin()
    job = {"task": "T-001", "agent": "claude", "role": "first", "round": 1}
    old = [{**job, "changes": [f"old{i}.txt"]} for i in range(checks.KEEP)]  # 已经记满：再记一次就挤掉最早的
    file = auto.dir / "T-001" / checks.MAIN
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(old), encoding="utf-8")
    with checks.watched(auto, Git(path), job, ()):
        for n in range(checks.PATHS_MAX + 5):
            (project / f"f{n}.txt").write_text("x", encoding="utf-8")
    *kept, last = seen(auto)
    assert (checks.KEEP, checks.PATHS_MAX) == (20, 50) and kept == old[1:]  # 数字与 SPEC 第 14 节一致
    assert len(last["changes"]) == checks.PATHS_MAX + 1 and last["changes"][-1] == f"……共 {checks.PATHS_MAX + 5} 项"


# ---------- 任务目录里动了不许动的：整体停下 ----------


@pytest.mark.parametrize("mode,words", [
    ("write:AGENTS.md+submit", ["AGENTS.md"]), ("touch+submit", [".claude/settings.json"]),
    ("save:AGENTS.md+noop", ["AGENTS.md（已提交）", "agent 不能提交"]), ("commit+noop", ["HEAD", "agent 不能提交"]),
    ("write:claude.md+submit", ["claude.md"]), ("save:agents.MD+noop", ["agents.MD（已提交）"]),
    ("write:Templates/Auto/x.md+submit", ["x.md"]), ("switch+noop", ["git 检查失败", "分支"])])
def test_forbidden_change_during_call_halts(begin, project, tmp_path, monkeypatch, mode, words):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", mode)
    auto, path = begin()
    before = state(project)
    assert auto.tick() == FIRST
    st = auto.status()
    assert st["enabled"] is False and st["halt"].startswith(f"检测到 T-001 的任务目录 {path} ") and paused(auto) == ""
    assert all(w in st["halt"] for w in words), st["halt"]
    assert auto.tick() is None and len(calls(tmp_path)) == 1
    after = state(project)
    assert (after["files"], after["status"], after["head"]) == (before["files"], before["status"], before["head"])


@pytest.mark.parametrize("how", ["edit", "ignored", "commit", "commit case", "commit then hide", "commit rules", "switch", "gone"])
def test_forbidden_change_between_calls_halts_before_starting(begin, project, dbp, tmp_path, how):  # noqa: F811
    """提交进任务分支的也查得出来：这时工作区和 HEAD 一致，只有和同步点比才看得到。"""
    auto, path = begin()
    if how == "edit":
        (path / ".claude" / "settings.json").write_text("改了", encoding="utf-8")
        word = ".claude/settings.json"
    elif how == "ignored":
        (path / ".gitignore").write_text("ignored.log\nCLAUDE.local.md\n", encoding="utf-8")
        (path / "CLAUDE.local.md").write_text("看不见", encoding="utf-8")
        word = "CLAUDE.local.md"
    elif how == "commit":
        save(path, ".claude/settings.json")
        word = ".claude/settings.json（已提交）"
    elif how == "commit case":
        save(path, "Gemini.md")
        word = "Gemini.md（已提交）"
    elif how == "commit then hide":  # 提交之后工作区还原成同步点的样子
        save(path, ".claude/settings.json")
        (path / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
        word = ".claude/settings.json（已提交）"
    elif how == "commit rules":
        save(path, ".nexus/auto.toml", "[auto]\nmax_rounds = 9\n")
        word = ".nexus/auto.toml（已提交）"
    elif how == "switch":
        git(path, "switch", "-q", "-c", "elsewhere")
        word = "git 检查失败"
    else:
        path.rename(path.with_name("moved"))
        word = "git 检查失败"
    assert auto.tick() is None and calls(tmp_path) == [] and status(dbp, 1) == "todo"
    st = auto.status()
    assert st["enabled"] is False and "T-001 的任务目录" in st["halt"] and word in st["halt"] and st["runs"] == 0
    auto.enable(True)  # 没有还原：打开后再次停下；规则仍是主目录提交过的那份
    assert auto.settings.max_rounds == 3 and auto.tick() is None and not auto.enabled


def test_restored_task_dir_continues(begin, dbp):
    auto, path = begin()
    (path / "AGENTS.md").write_text("改了", encoding="utf-8")
    assert auto.tick() is None and not auto.enabled
    (path / "AGENTS.md").unlink()
    auto.enable(True)
    assert auto.tick() == FIRST and status(dbp, 1) == "review"


@pytest.mark.parametrize("step,word", [
    ("write AGENTS.md", "AGENTS.md"), ("commit", "agent 不能提交"),
    # 大小写不同也认得出，平时由上面 test_forbidden_change_during_call_halts 的 write:claude.md 测（同一个 protected_changes）
    pytest.param("write claude.md", "claude.md", marks=pytest.mark.slow)])
def test_forbidden_change_during_tests_halts(begin, dbp, step, word):
    auto, path = begin(step, "pass")
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, TEST]
    st = auto.status()
    assert not st["enabled"] and "T-001 的任务目录" in st["halt"] and word in st["halt"] and paused(auto) == ""
    assert result(auto)["state"] == "error" and status(dbp, 1) == "approve"
    if step != "commit":  # 还原后打开开关就重新测
        (path / step.split(" ")[1]).unlink()
        use(path, "pass")
        auto.enable(True)
        assert auto.tick() == TEST and result(auto)["state"] == "pass"


def test_ordinary_change_during_tests_only_pauses(begin):
    auto, _ = begin("write other.py", "pass")
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, TEST]
    assert auto.enabled and paused(auto).startswith(checks.VOID) and "other.py" in paused(auto)


# ---------- 提交并合并（T-106）----------


def test_result_stays_valid_after_commit(begin, project, dbp):  # noqa: F811
    """提交本身不改变内容：合并没做成时，已经通过的测试继续有效，不重跑，看板的按钮也不禁用。"""
    auto, path = begin("pass")
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, TEST]
    (project / "mine.txt").write_text("主目录里没提交的", encoding="utf-8")
    with pytest.raises(nx.NexusError, match="mine.txt"):
        merge.commit_done(dbp, Git(project), 1, "说明", False)  # 有测试结果，不用人确认
    st = auto.board_status()
    assert git(path, "status", "--porcelain") == "" and st["tests"]["T-001"]["stale"] is False
    assert auto.tick() is None and len(runs(path)) == 1 and auto.enabled and paused(auto) == ""
    p = merge.preview(dbp, Git(project), 1)
    assert p["committed"] is True and p["problems"] == [] and p["tests"]["state"] == "pass"
    checks.start(auto, 1)  # 人想再测一次也可以
    wait_until(lambda: not auto.running, "测试没有结束")
    assert result(auto)["state"] == "pass" and len(runs(path)) == 2 and auto.enabled
    (project / "mine.txt").unlink()
    assert merge.commit_done(dbp, Git(project), 1, "说明", False)["clean"]["status"] == "已清理"
    assert status(dbp, 1) == "done" and auto.board_status()["dirs"] == {} and auto.tick() is None


# ---------- 测试程序是主目录的，代码是任务目录的 ----------


def test_tests_use_main_venv_and_task_dir_code(begin, project, dbp):  # noqa: F811
    with open(project / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write(".venv/\n")
    venv.create(project / ".venv", with_pip=False)
    code = "import json, os, sys\nprint(json.dumps(['{}', sys.prefix, os.getcwd(), __file__]))\n"
    (project / "which_code.py").write_text(code.format("主目录"), encoding="utf-8")
    git(project, "add", "which_code.py")
    git(project, "commit", "-q", "--no-verify", "-m", "which")
    auto, path = begin("pass", command=(PYTHON, "-m", "which_code"))
    assert auto.tick() == FIRST
    (path / "which_code.py").write_text(code.format("任务目录"), encoding="utf-8")
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and result(auto)["state"] == "pass"
    log = auto.read_log("T-001", "1-tests.log")
    label, *where = json.loads(next(line for line in log.splitlines() if line.startswith("[")))
    assert label == "任务目录"
    assert [Path(p).resolve() for p in where] == [p.resolve() for p in (project / ".venv", path, path / "which_code.py")]


# ---------- 额度用完、立即停止、看板中断：改动留在任务目录 ----------


def left_over(dbp, project, path) -> None:  # noqa: F811
    task = nx.task_detail(dbp, 1)["task"]
    assert (task["status"], task["owner"], task["has_wip"]) == ("todo", None, 1)
    assert "做到一半" in (path / "app.py").read_text(encoding="utf-8") and git(project, "status", "--porcelain") == ""


def resumed(auto, dbp, path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == FIRST and status(dbp, 1) == "review" and "返工" in (path / "app.py").read_text(encoding="utf-8")


def test_quota_release_keeps_changes_in_task_dir(quota_out, begin, project, dbp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto, path = begin()
    assert auto.tick() == FIRST
    left_over(dbp, project, path)
    assert auto.enabled and auto.tick() is None
    restore(dbp)
    resumed(auto, dbp, path, monkeypatch)


def test_quota_with_wrong_branch_halts_without_release(quota_out, begin, dbp, monkeypatch):  # noqa: F811
    """领取之后才切走分支，又正好用完额度：不能退回主目录判断，也不释放。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto, path = begin()
    real = auto._invoke

    def then_switch(*args, **kw):
        out = real(*args, **kw)
        git(path, "switch", "-q", "-c", "elsewhere")
        return out

    monkeypatch.setattr(auto, "_invoke", then_switch)
    assert auto.tick() == FIRST
    assert status(dbp, 1) == "doing" and not auto.enabled and "T-001 的任务目录" in auto.status()["halt"]


def test_stop_keeps_changes_in_task_dir(begin, project, dbp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+hang")
    auto, path = begin()
    worker = background(auto)
    wait_until(lambda: "做到一半" in (path / "app.py").read_text(encoding="utf-8"), "没有做到一半")
    auto.stop()
    worker.join(30)
    assert not worker.is_alive() and status(dbp, 1) == "doing" and "已立即停止" in auto.status()["halt"]
    restart.recover(auto, "T-001")  # 人点「释放并继续」
    left_over(dbp, project, path)
    resumed(auto, dbp, path, monkeypatch)


def test_interrupted_board_recovers_from_task_dir(begin, make, project, dbp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+noop")
    auto, path = begin()
    assert auto.tick() == FIRST and status(dbp, 1) == "doing"
    crash(auto)
    again = make()
    assert again.board_status()["interrupted"] == "T-001"
    restart.recover(again, "T-001")
    left_over(dbp, project, path)
    resumed(again, dbp, path, monkeypatch)


# ---------- 选任务 ----------


def test_dirty_main_blocks_only_tasks_without_dir(make, project, dbp):  # noqa: F811
    auto = make()
    new(auto), new(auto, title="第二个")
    worktree.create_task(dbp, Git(project), 2)
    (project / "app.py").write_text("人改到一半\n", encoding="utf-8")
    assert auto.tick() == "claude first T-002" and status(dbp, 1) == "todo"
    assert auto.tick() == "codex review T-002" and auto.tick() is None  # 等人确认时不做别的：一次只做一个
    assert status(dbp, 2) == "approve" and auto.enabled


def test_dirty_task_dir_blocks_only_that_task(begin, dbp):
    auto, path = begin()
    new(auto, title="主目录里做的")
    (path / "app.py").write_text("不知道谁改的\n", encoding="utf-8")
    wait = auto.board_status()["dirs"]["T-001"]["wait"]
    assert "任务目录里有不属于这个任务的未提交改动" in wait
    assert auto.tick() == "claude first T-002" and status(dbp, 1) == "todo"


def test_nothing_startable_still_checks_every_dir(begin, project, tmp_path):  # noqa: F811
    """主目录和任务目录都有改动，哪个任务都不能启动：受保护路径的改动照样查出来。"""
    auto, path = begin()
    new(auto, title="主目录里做的")
    (project / "app.py").write_text("人改到一半\n", encoding="utf-8")
    (path / "CLAUDE.md").write_text("改了\n", encoding="utf-8")
    assert auto.tick() is None and calls(tmp_path) == []
    assert "T-001 的任务目录" in auto.status()["halt"] and "CLAUDE.md" in auto.status()["halt"]


# ---------- 截图、规则 ----------


def test_shots_from_task_dir_survive_a_rerun_then_human_commits_other_content(begin, project):  # noqa: F811
    """截图从任务目录收，再测一次没有新截图时留着上次的。最后人自己提交了和评审通过的不一致的内容：已经没法测，
    不用「结果已作废」挡住完成按钮，由人确认「仍然完成」。"""
    shot = "workbench-2560.png"
    auto, path = begin(f"shot {shot} 新", "pass")
    old = project / "runtime" / "shots" / shot
    old.parent.mkdir(parents=True)
    old.write_bytes(png("主目录里的"))
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, TEST]
    kept = auto.dir / "T-001" / "shots" / shot
    assert result(auto)["shots"] == {"files": [shot], "note": ""} and kept.read_bytes() == png("新")
    (auto.dir / "T-001" / checks.FILE).unlink()  # 再测一次，这次没有新截图
    use(path, "pass")
    assert auto.tick() == TEST and kept.read_bytes() == png("新")
    assert result(auto)["shots"]["files"] == [shot] and "上一轮" in result(auto)["shots"]["note"]

    assert auto.board_status()["tests"]["T-001"]["stale"] is False
    save(path, "app.py", "没提交时只是改了\n")
    assert auto.board_status()["tests"] == {}
    (path / "stray.txt").write_text("x", encoding="utf-8")  # 还有没提交的改动：照旧是作废
    assert auto.board_status()["tests"]["T-001"]["stale"] is True


def test_guard_still_works_for_main_directory(begin, project):  # noqa: F811
    auto, _ = begin()
    (project / "AGENTS.md").write_text("改了\n", encoding="utf-8")
    assert auto._guard(auto.settings) is None
    assert auto.status()["halt"].startswith("检测到受保护路径相对 HEAD 有改动：AGENTS.md。")
    assert scheduler.protected_changes(Git(project), ("AGENTS.md",)) == ["AGENTS.md"]
