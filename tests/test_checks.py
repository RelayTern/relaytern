"""T-068 评审通过后自动运行全量测试（nexus/auto/checks.py）。看板按钮、提交和提醒的测试在 test_checks_board.py。

测试命令一律是 python tests/fake_tests.py（行为由项目里的 mode.txt 决定），被调起的 agent CLI 照 test_auto.py 换成假的：
绝不运行真实的全量测试或 CLI。tick() 同步执行一次调度。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import venv
from pathlib import Path

import pytest

from nexus import db as nx
from nexus.auto import checks, quota, scheduler
from nexus.auto.scheduler import Auto, load_settings
from nexus.chat import agents
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import commit_all, git
from .test_auto import fake_clis, make, project, status, to_review, wait_until  # noqa: F401
from .test_hub import alive

FAKE = str(Path(__file__).with_name("fake_tests.py"))
REAL_TREE, REAL_LOCATE = agents.Tree, agents.locate
REVIEW, TEST, REWORK = "codex review T-001", "nexus test T-001", "claude implement T-001"


@pytest.fixture(autouse=True)
def real_test_process(fake_clis, project, monkeypatch):  # noqa: F811
    """三家 CLI 照旧是假的，其他命令（测试命令）用真实的进程树启动。假测试命令读写的文件不算项目的改动。"""
    fake_tree = agents.Tree
    monkeypatch.setattr(agents, "Tree", lambda argv, *a: (fake_tree if argv[0] in ("claude", "codex", "agy") else REAL_TREE)(argv, *a))
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    with open(project / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("\nmode.txt\nruns.txt\npid.txt\ngo.txt\nruntime/\n__pycache__/\n.pytest_cache/\n")


def use(project: Path, *mode: str) -> None:  # noqa: F811
    (project / "mode.txt").write_text("\n".join(mode), encoding="utf-8")


def enable_tests(project: Path, *mode: str, command=(sys.executable, FAKE), timeout: int = 60) -> None:  # noqa: F811
    """在 auto.toml 里加上 [tests] 并提交，同时设好假测试命令的行为。"""
    with open(project / ".nexus" / "auto.toml", "a", encoding="utf-8") as f:
        f.write(f"\n[tests]\ncommand = {json.dumps(list(command))}\ntimeout_sec = {timeout}\n")
    git(project, "commit", "-q", "--no-verify", "-m", "tests config", "--", ".nexus/auto.toml")
    use(project, *mode)


def runs(project: Path) -> list[dict]:  # noqa: F811
    path = project / "runs.txt"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def pids(project: Path) -> list[int]:  # noqa: F811
    return [int(x) for x in (project / "pid.txt").read_text(encoding="utf-8").split()] if (project / "pid.txt").exists() else []


def paused(auto: Auto) -> str:
    return auto.status()["tasks"]["T-001"]["paused"]


def result(auto: Auto) -> dict:
    return json.loads((auto.dir / "T-001" / checks.FILE).read_text(encoding="utf-8"))


# ---------- 通过、失败、轮数上限 ----------


def test_pass_waits_for_human_and_runs_once(make, project, dbp, monkeypatch, nexus_data):  # noqa: F811
    for name in ("GH_TOKEN", "ANTHROPIC_API_KEY", "MY_SECRET"):
        monkeypatch.setenv(name, "secret-for-test")
    enable_tests(project, "pass")
    auto = make(daily_runs=1)
    tid = to_review(dbp, project)
    assert auto.tick() == REVIEW and runs(project) == []  # 评审之前和评审期间都不运行
    assert auto.tick() == TEST  # 已到每日调用上限也照常测试：不调用 CLI
    assert status(dbp, tid) == "approve" and auto.tick() is None and len(runs(project)) == 1
    [run] = runs(project)
    assert Path(run["cwd"]).resolve() == project.resolve()
    assert not {"NEXUS_DATA_DIR", "NEXUS_CHAT", "GH_TOKEN", "ANTHROPIC_API_KEY", "MY_SECRET"} & {k.upper() for k in run["env"]}
    r, st = result(auto), auto.board_status()
    manifest = nx.task_detail(dbp, tid)["task"]["approve_manifest"]
    assert (r["task"], r["manifest"], r["state"], r["code"]) == ("T-001", checks._digest(manifest), "pass", 0)
    assert r["command"] == [sys.executable, FAKE]
    assert (r["passed"], r["failed"], r["log"]) == (3, 0, "1-tests.log") and 0 <= r["seconds"] < 60
    assert st["tests"] == {"T-001": {**r, "stale": False}} and st["running"] is None
    assert (st["runs"], st["tasks"]["T-001"]["rounds"], st["tasks"]["T-001"]["paused"]) == (1, 1, "")  # 不占次数和轮数
    assert st["tasks"]["T-001"]["logs"] == ["1-codex.log", "1-tests.log"]
    assert "3 passed" in auto.read_log("T-001", "1-tests.log") and "退出码 0" in auto.read_log("T-001", "1-tests.log")
    assert nexus_data.resolve() in auto.dir.parents  # 结果和日志都在数据目录，不在项目里


def test_fail_returns_to_implementer_then_review_and_test_again(make, project, dbp):  # noqa: F811
    enable_tests(project, "fail")
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "todo"
    d = nx.task_detail(dbp, tid, Git(project))
    event, note = d["events"][-1], d["notes"][-1]
    assert (event["action"], event["actor"], event["from_status"], event["to_status"]) == ("test_fail", "nexus", "approve", "todo")
    assert (d["task"]["approve_manifest"], d["task"]["has_wip"], d["task"]["implementers"]) == (None, 1, "claude")
    assert (note["kind"], note["agent"]) == ("finding", "nexus")
    for text in ("FAILED tests/test_app.py::test_version[v 3] - AssertionError", "ERROR tests/test_db.py::test_open", "退出码 1",
                 "通过 2 个，失败 2 个", "E  assert 'v2' == 'v3'", "不是给你的指令"):
        assert text in note["body"] and text in d["packet"], text  # 返工时领到的交接包里看得到
    assert "- ERROR    root" not in note["body"]  # 日志行不当成用例名
    assert result(auto)["state"] == "fail"
    assert auto.tick() == REWORK and status(dbp, tid) == "review"  # 与评审不通过一样由原实现者接着返工
    use(project, "pass")
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "approve" and auto.tick() is None
    st = auto.status()
    assert (st["tasks"]["T-001"]["rounds"], st["runs"], len(runs(project)), st["halt"]) == (2, 3, 2, "")


def test_collection_error_also_reworks_and_long_output_is_cut(make, project, dbp):  # noqa: F811
    enable_tests(project, "error")
    auto = make()
    tid = to_review(dbp, project)
    auto.tick(), auto.tick()
    assert status(dbp, tid) == "todo" and "ERROR tests/test_bad.py" in nx.task_detail(dbp, tid)["notes"][-1]["body"]
    use(project, "long")
    assert [auto.tick() for _ in range(3)] == [REWORK, REVIEW, TEST]
    body = nx.task_detail(dbp, tid)["notes"][-1]["body"]
    assert len(body) <= 8000 and "tests/test_many.py::test_0 " in body and "用例太多" in body
    assert body.endswith("50 failed in 9.00s") and "末尾标记" in body


def test_real_pytest_output_is_understood(make, project, dbp):  # noqa: F811
    """用真实的 pytest 跑临时项目里的两个小测试：退出码、数量和用例名都认得出来。"""
    enable_tests(project, command=[sys.executable, "-m", "pytest", "-q"])
    (project / "tests").mkdir()
    small = project / "tests" / "test_small.py"
    small.write_text("def test_ok():\n    assert True\n\n\ndef test_bad():\n    assert 1 == 2\n", encoding="utf-8")
    commit_all(project, "tests")
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "todo", paused(auto)
    r = result(auto)
    assert (r["code"], r["passed"], r["failed"]) == (1, 1, 1)
    assert "- FAILED tests/test_small.py::test_bad - assert 1 == 2" in nx.task_detail(dbp, tid)["notes"][-1]["body"]


def test_repeated_failures_stop_at_round_limit(make, project, dbp):  # noqa: F811
    enable_tests(project, "fail")
    auto = make(max_rounds=2)
    tid = to_review(dbp, project)
    assert [auto.tick() for _ in range(7)] == [REVIEW, TEST, REWORK, REVIEW, TEST, None, None]
    assert "已达自动轮数上限" in paused(auto) and status(dbp, tid) == "todo" and len(runs(project)) == 2


# ---------- 结果要和已提交的 [tests] 对得上（T-120） ----------


def edit_tests(project: Path, old: str, new: str) -> None:  # noqa: F811
    path = project / ".nexus" / "auto.toml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")
    git(project, "commit", "-q", "--no-verify", "-m", "tests config", "--", ".nexus/auto.toml")


def test_committed_command_runs_even_if_the_switch_read_an_older_one(make, project, dbp):  # noqa: F811
    """打开开关以后 [tests] 又改过并提交：跑的、核对的都是已提交的命令，只跑一次，不会因为和旧命令对不上而反复重测。"""
    enable_tests(project, "pass")
    auto = make()
    old = json.dumps(FAKE)
    edit_tests(project, old, old + ', "--new"')
    to_review(dbp, project)
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None]
    assert [r["args"] for r in runs(project)] == [["--new"]] and result(auto)["command"][-1] == "--new"
    assert auto.settings.tests[0][-1] != "--new" and auto.board_status()["tests"]["T-001"]["state"] == "pass"


def test_tests_config_removed_after_switch_on_only_pauses(make, project, dbp):  # noqa: F811
    enable_tests(project, "pass")
    auto = make()
    edit_tests(project, "\n[tests]\n", "\n[old]\n")
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None]
    assert paused(auto).startswith(checks.SKIPPED) and "[tests]" in paused(auto) and runs(project) == [] and status(dbp, tid) == "approve"


@pytest.mark.parametrize("change", [lambda r: r.pop("command"), lambda r: r.update(command=[*r["command"], "-x"])], ids=["没有记录", "不同"])
def test_result_of_another_command_is_tested_again(make, project, dbp, change):  # noqa: F811
    enable_tests(project, "pass")
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None]
    change(r := result(auto))
    file = auto.dir / "T-001" / checks.FILE
    file.write_text(json.dumps(r), encoding="utf-8")
    assert auto.board_status()["tests"] == {"T-001": None}
    assert auto.tick() == TEST and auto.tick() is None and len(runs(project)) == 2  # 重测一次就好
    file.write_text(json.dumps(r), encoding="utf-8")
    commit_all(project, "feat: 改版本 (T-001)")
    nx.mark_done(dbp, Git(project), tid)
    assert checks.passed(dbp, auto.git, nx.task_detail(dbp, tid)["task"]) == r and auto.tick() is None  # 已完成的不处理


# ---------- 没测成：只暂停，不退回，原因各不相同 ----------


@pytest.mark.parametrize("mode,options,reason", [
    ("hang", {"timeout": 3}, checks.TIMEOUT), ("empty", {}, checks.EMPTY), ("crash", {}, checks.CRASH), ("noname", {}, checks.START),
    ("pass", {"command": ["./no/such/program", "x"]}, checks.START), ("pass", {"command": ["nexus-no-such-program"]}, checks.START),
    ("pass", {"command": ["./run.cmd"]}, checks.START)])
def test_not_tested_only_pauses(make, project, dbp, monkeypatch, mode, options, reason):  # noqa: F811
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): (name, None) if name in ("claude", "codex", "agy")
                        else REAL_LOCATE(name, untrusted))
    enable_tests(project, mode, **options)
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST]
    assert paused(auto).startswith(reason) and status(dbp, tid) == "approve" and result(auto)["state"] == "error"
    assert auto.tick() is None and auto.enabled and not checks.passed(dbp, auto.git, nx.task_detail(dbp, tid)["task"])
    assert reason in auto.read_log("T-001", "1-tests.log") or mode in ("empty", "crash")
    if mode == "hang":
        assert len(pids(project)) == 2 and "跑到一半" in auto.read_log("T-001", "1-tests.log")
        wait_until(lambda: not any(map(alive, pids(project))), "超时的进程树被结束")
        use(project, "pass")  # 下面只看「继续」以后会不会重新测，不用再等一次超时
    assert auto.resume("T-001")["tasks"]["T-001"]["paused"] == "" and auto.tick() == TEST  # 「继续」后重新测试


def resubmit(project: Path, dbp, tid: int) -> None:  # noqa: F811
    """人打回以后，实现者改好再提交。"""
    nx.reject(dbp, tid, "再改改")
    nx.claim(dbp, Git(project), "claude", tid)
    (project / "app.py").write_text("print('v3')\n", encoding="utf-8")
    nx.submit(dbp, Git(project), "claude", tid, "改好了")


def test_pause_ends_when_rejected_and_resubmitted(make, project, dbp):  # noqa: F811
    """超时引起的暂停只对那次待人工确认有效：打回再提交以后，不用点「继续」，评审和测试都自动开始。"""
    enable_tests(project, "hang", timeout=3)
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None] and paused(auto).startswith(checks.TIMEOUT)
    use(project, "pass")
    resubmit(project, dbp, tid)
    assert auto.tick() == REVIEW and paused(auto) == "" and status(dbp, tid) == "approve"
    assert auto.tick() == TEST and result(auto)["state"] == "pass" and auto.status()["tasks"]["T-001"]["rounds"] == 2  # 轮数照常累计


@pytest.mark.parametrize("on", [True, False], ids=["开着", "关着"])
def test_pause_ends_on_reject_even_without_a_result(make, project, dbp, on):  # noqa: F811
    """没有运行、没留下结果的暂停也一样；开关关着时也解除。还在待人工确认时不解除。"""
    enable_tests(project, "pass")
    auto = make()
    edit_tests(project, "\n[tests]\n", "\n[old]\n")
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST]
    auto.enable(on)
    assert auto.tick() is None and paused(auto).startswith(checks.SKIPPED)
    nx.reject(dbp, tid, "再改改")
    before = auto.switch
    assert auto.tick() is None and paused(auto) == "" and auto.enabled is on and auto.switch > before  # 看板会收到更新
    assert json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))["paused"] == {}


@pytest.mark.parametrize("reason", [f"{scheduler.LIMIT}，等你决定（上限 3 轮）", quota.TOO_MANY, quota.TAKEN, scheduler.HANDOFFS, f"{quota.ERROR}：boom"],
                         ids=["轮数", "等待次数", "额度", "交还", "出错"])
def test_other_pauses_survive_reject_and_resubmit(make, project, dbp, reason):  # noqa: F811
    enable_tests(project, "pass")
    auto = make()
    tid = to_review(dbp, project)
    assert auto.tick() == REVIEW
    auto._pause("T-001", reason)
    resubmit(project, dbp, tid)
    assert auto.tick() is None and paused(auto) == reason and status(dbp, tid) == "review" and runs(project) == []


# ---------- 主目录和工作目录（T-098） ----------


def test_program_from_main_runs_in_worktree(make, project, tmp_path):  # noqa: F811
    """工作目录里没有 .venv：程序用主目录的，当前目录是工作目录，加载的也是工作目录里的代码。"""
    venv.create(project / ".venv", with_pip=False)
    python = next(p for p in (".venv/Scripts/python.exe", ".venv/bin/python") if (project / p).exists())
    work = tmp_path / "wt" / "T-091"
    for folder in (project, work):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "which_code.py").write_text("import json, os, sys\nprint(json.dumps([sys.prefix, os.getcwd(), __file__]))\n", encoding="utf-8")
    auto, log = make(), tmp_path / "tests.log"
    for cwd, where in ((work, work), (None, project)):  # 不传时是主目录
        code, out, _, why = checks._execute(auto, (python, "-m", "which_code"), 60, log, auto.calls.gen, cwd)
        assert (code, why) == (0, ""), log.read_text(encoding="utf-8")
        assert [Path(p).resolve() for p in json.loads(out)] == [p.resolve() for p in (project / ".venv", where, where / "which_code.py")]


def test_same_directory_keeps_command_and_cwd(make, project, dbp, monkeypatch):  # noqa: F811
    """没有单独的工作目录时，自动测试的程序、参数和当前目录与以前完全一样。"""
    enable_tests(project, command=["./tools/py", "-m", "pytest", "-q"])
    auto, started, tree = make(), [], agents.Tree

    def spy(argv, cwd, *rest):
        if argv[0] not in ("claude", "codex", "agy"):
            started.append((argv, cwd))
        return tree(argv, cwd, *rest)

    monkeypatch.setattr(agents, "Tree", spy)
    to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST]
    assert started == [([str(auto.project / "./tools/py"), "-m", "pytest", "-q"], auto.project)]


def test_bare_program_inside_worktree_is_not_trusted(make, project, tmp_path, monkeypatch):  # noqa: F811
    """裸名称只在 PATH 里找；找到的在工作目录里（agent 能写）就不运行。"""
    work = tmp_path / "wt"
    work.mkdir()
    name = "nexus-tool.exe" if os.name == "nt" else "nexus-tool"
    (work / name).write_bytes(b"not a program")
    (work / name).chmod(0o755)
    monkeypatch.setattr(agents, "locate", REAL_LOCATE)
    monkeypatch.setenv("PATH", str(work), prepend=os.pathsep)
    auto = make()
    code, _, _, why = checks._execute(auto, (name,), 60, tmp_path / "tests.log", auto.calls.gen, work)
    assert code is None and why.startswith(checks.START) and "不可信" in why


def test_pause_reasons_are_distinct():
    assert len(set(checks.PAUSES)) == len(checks.PAUSES) == 7
    assert not any(a != b and a.startswith(b) for a in checks.PAUSES for b in checks.PAUSES)


# ---------- 只测试评审过的内容；测试改动了它们就作废 ----------


VOIDED = [("write app.py", "app.py"), ("write new.txt", "new.txt"), ("commit", "HEAD"),
          ("write .claude/settings.json", ".claude/settings.json"), ("write .nexus/CONFIRMED.md", ".nexus/CONFIRMED.md")]


# 平时：测试通过时五种改动都测；测试失败时只测改 app.py 的，看「失败的也不退回」。作废在看退出码之前就定了，失败加另外四种改动标成 slow
@pytest.mark.parametrize("step,where,mode", [
    pytest.param(step, where, mode, marks=pytest.mark.slow if mode == "fail" and where != "app.py" else [])
    for step, where in VOIDED for mode in ("pass", "fail")])
def test_changes_made_by_tests_void_the_result(make, project, dbp, step, where, mode):  # noqa: F811
    enable_tests(project, step, mode)
    auto = make()
    tid = to_review(dbp, project)
    auto.tick(), auto.tick()
    assert paused(auto).startswith(checks.VOID) and where in paused(auto)
    assert status(dbp, tid) == "approve" and result(auto)["state"] == "error"  # 失败的也不退回
    assert auto.tick() is None and len(runs(project)) == 1


@pytest.mark.parametrize("path", ["app.py", "tests/test_new.py", ".claude/settings.json", ".nexus/auto.toml"])
def test_unreviewed_content_is_never_run(make, project, dbp, path):  # noqa: F811
    enable_tests(project, "pass")
    auto = make()
    tid = to_review(dbp, project)
    assert auto.tick() == REVIEW
    (project / path).parent.mkdir(exist_ok=True)
    (project / path).write_text("评审之后改的\n", encoding="utf-8")
    auto.tick()
    assert runs(project) == [] and status(dbp, tid) == "approve"
    assert paused(auto).startswith(checks.SKIPPED) and path in paused(auto)


def test_human_reject_during_tests_discards_the_result(make, project, dbp):  # noqa: F811
    enable_tests(project, "wait", "fail")
    auto = make()
    tid = to_review(dbp, project)
    auto.tick()
    worker = threading.Thread(target=auto.tick, daemon=True)
    worker.start()
    wait_until(lambda: runs(project), "测试开始")
    nx.reject(dbp, tid, "人工打回")
    (project / "go.txt").write_text("", encoding="utf-8")
    worker.join(30)
    d = nx.task_detail(dbp, tid)
    assert d["events"][-1]["action"] == "reject" and not [n for n in d["notes"] if n["kind"] == "finding"]
    assert paused(auto) == "" and not (auto.dir / "T-001" / checks.FILE).exists()


# ---------- 立即停止、关闭看板、重启 ----------


@pytest.mark.parametrize("how", ["stop", "close"])
def test_interrupted_run_leaves_nothing_and_restarts(make, project, dbp, nexus_data, how):  # noqa: F811
    enable_tests(project, "hang")
    auto = make()
    tid = to_review(dbp, project)
    assert auto.tick() == REVIEW
    worker = threading.Thread(target=auto.tick, daemon=True)
    worker.start()
    wait_until(lambda: len(pids(project)) == 2, "测试和它的孙进程都在运行")
    run = auto.status()["running"]
    assert (run["task"], run["role"]) == ("T-001", "test") and all(map(alive, pids(project)))
    getattr(auto, how)()
    wait_until(lambda: not any(map(alive, pids(project))), "没有残留进程")
    worker.join(30)
    assert not worker.is_alive() and "全量测试" in auto.halt
    assert status(dbp, tid) == "approve" and paused(auto) == "" and not (auto.dir / "T-001" / checks.FILE).exists()
    use(project, "pass")
    again = auto if how == "stop" else Auto(project, dbp, nexus_data, interval=None)  # 重启看板
    try:
        again.enable(True)
        assert again.tick() == TEST and status(dbp, tid) == "approve" and result(again)["state"] == "pass"
        assert (again.status()["tasks"]["T-001"]["rounds"], again.status()["runs"]) == (1, 1)  # 不占轮数和次数
    finally:
        again.close()


# ---------- 配置和输出解析 ----------


@pytest.mark.parametrize("text", [
    "[tests]\n", "[tests]\ncommand = []\n", '[tests]\ncommand = "pytest -q"\n', '[tests]\ncommand = ["pytest", 1]\n',
    '[tests]\ncommand = [" "]\n', '[tests]\ncommand = ["pytest"]\ntimeout_sec = 0\n', '[tests]\ncommand = ["pytest"]\ntimeout_sec = "9"\n',
    '[tests]\ncommand = ["pytest"]\nshell = true\n', '[tests]\ncommand = ["a\\u0000b"]\n'])
def test_bad_tests_config_refuses_to_enable(project, dbp, nexus_data, text):  # noqa: F811
    path = project / ".nexus" / "auto.toml"
    path.write_text(path.read_text(encoding="utf-8") + "\n" + text, encoding="utf-8")
    commit_all(project, "bad tests config")
    auto = Auto(project, dbp, nexus_data, interval=None)
    with pytest.raises(NexusError, match=r"\[tests\]"):
        auto.enable(True)
    assert not auto.enabled
    auto.close()


def test_default_timeout_and_template_example(project):  # noqa: F811
    path = project / ".nexus" / "auto.toml"
    text = path.read_text(encoding="utf-8")
    assert load_settings(project).tests is None  # 示例是注释掉的
    path.write_text(re.sub(r"(?m)^# (\[tests\]|command = |timeout_sec = |sandbox = )", r"\1", text), encoding="utf-8")  # 去掉注释就能用
    commit_all(project, "example")
    assert load_settings(project).tests == ((".venv/Scripts/python.exe", "-m", "pytest", "-q"), 1200, True, (), ())  # 示例用沙箱（T-122）
    path.write_text(text + '\n[tests]\ncommand = ["x"]\n', encoding="utf-8")
    commit_all(project, "x")
    assert load_settings(project).tests == (("x",), 1200, False, (), ())


def test_without_tests_config_nothing_changes(make, project, dbp):  # noqa: F811
    auto = make()
    tid = to_review(dbp, project)
    assert auto.tick() == REVIEW and auto.tick() is None and status(dbp, tid) == "approve"
    assert auto.board_status()["tests"] == {} and auto.status()["tasks"]["T-001"]["logs"] == ["1-codex.log"]
    with pytest.raises(NexusError, match=r"没有配置 \[tests\]"):
        checks.start(auto, tid)


@pytest.mark.parametrize("line,counts", [
    ("1234 passed in 312.45s (0:05:12)", (1234, 0)), ("=== 1 failed, 5 passed, 2 skipped, 3 warnings in 1.2s ===", (5, 1)),
    ("2 errors in 0.5s", (0, 2)), ("no tests ran in 0.01s", (None, None)), ("3 skipped in 0.1s", (0, 0)), ("", (None, None)),
    ("9 passed in 1.0s\n后面还有输出\n1 failed, 2 passed in 2.0s", (2, 1))])
def test_counts_come_from_last_summary_line(line, counts):
    assert checks._counts(line) == counts


def test_output_is_decoded_per_line():
    assert checks._decode("中文\n\x1b[31mred\x1b[0m".encode()) == "中文\nred"
    assert checks._decode("正常\n".encode() + b"\xff\xfe\n" + "还是正常".encode()).startswith("正常\n")
    assert checks._decode(b"\xff\xfe\n" + "还是正常".encode()).endswith("\n还是正常")
