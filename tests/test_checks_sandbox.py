"""T-122：[tests] 写了 sandbox = true 时，全量测试（checks.py）和体检（health.py）经沙箱运行。

codex 换成 tests/fake_codex.py（按收到的权限做自检，正式命令直接启动），绝不启动真实的 codex；沙箱里的测试命令是 fake_tests.py，
沙箱外的是 OUTSIDE，由第一个参数决定结果，每次运行在 out.jsonl 里记一行。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from nexus import db as nx, sandbox
from nexus.auto import checks, health
from nexus.auto.scheduler import Auto, load_settings
from nexus.chat import agents
from nexus.db import NexusError

from .conftest import git
from .test_auto import fake_clis, make, project, status, to_review, wait_until  # noqa: F401
from .test_checks import FAKE, REVIEW, TEST, edit_tests, enable_tests, paused, pids, real_test_process, result, runs, use  # noqa: F401
from .test_health import board, check, gone, quick, record, root, script  # noqa: F401
from .test_hub import alive
from .test_sandbox import FAKE as CODEX, env  # noqa: F401

OUTSIDE = '''import json, os, sys
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "out.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps({"cwd": os.getcwd(), "temp": os.environ.get("TEMP")}) + "\\n")
if sys.argv[1] == "fail":
    print("=== short test summary info ===\\nFAILED tests/test_hooks.py::test_junction - boom\\n1 failed, 1 passed, 4 skipped in 0.20s")
    sys.exit(1)
if sys.argv[1] == "crash":
    sys.exit(3)
print("2 passed, 5 skipped in 0.30s")
'''


class Fake:
    """假 codex 的设置和记录，以及沙箱外命令的记录。"""

    def __init__(self, folder: Path):
        folder.mkdir()
        self.settings, self.script = folder / "settings.json", folder / "outside.py"
        self.script.write_text(OUTSIDE, encoding="utf-8")
        self.set()

    def set(self, **settings) -> None:
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

    def _lines(self, name: str) -> list[dict]:
        path = self.settings.with_name(name)
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def formal(self) -> list[dict]:
        """经过沙箱运行的正式命令（不含自检）。"""
        return [c for c in self._lines("calls.jsonl") if Path(c["command"][-1]).name != "probe.py"]

    def outside(self) -> list[dict]:
        return self._lines("out.jsonl")

    def command(self, mode: str) -> list[str]:
        return [sys.executable, str(self.script), mode]


@pytest.fixture
def fake(project, tmp_path, env, monkeypatch, real_test_process) -> Fake:  # noqa: F811
    shutil.copytree(env, project / ".venv", symlinks=True)
    with open(project / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write("\n.venv/\n")
    made, locate = Fake(tmp_path / "fake"), agents.locate
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): (None, None) if name == "node" else locate(name, untrusted))
    monkeypatch.setattr(sandbox, "codex", lambda *untrusted: [sys.executable, str(CODEX), str(made.settings)])
    return made


def add(project: Path, *lines: str) -> None:  # noqa: F811
    """在 auto.toml 末尾的 [tests] 里再加几行并提交。"""
    with open(project / ".nexus" / "auto.toml", "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    git(project, "commit", "-q", "--no-verify", "-m", "tests sandbox", "--", ".nexus/auto.toml")


def boxed(project: Path, *mode: str, outside: list[str] | None = None, read: Path | None = None, **options) -> None:  # noqa: F811
    enable_tests(project, *mode, **options)
    add(project, "sandbox = true", *([f"read = {json.dumps([str(read)])}"] if read else []),
        *([f"outside = {json.dumps(outside)}"] if outside else []))


def finding(dbp, tid: int) -> str:
    return nx.task_detail(dbp, tid)["notes"][-1]["body"]


def nothing_left(nexus_data: Path) -> bool:
    return not any((nexus_data / "sandbox").iterdir())


# ---------- 沙箱里通过 ----------


def test_runs_in_sandbox_only(make, project, dbp, fake, tmp_path, nexus_data):  # noqa: F811
    (extra := tmp_path / "fixtures").mkdir()
    boxed(project, "pass", read=extra)
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None], paused(auto)
    [call] = fake.formal()
    assert call["command"] == [sys.executable, FAKE] and Path(call["cwd"]).resolve() == project.resolve() and len(runs(project)) == 1
    assert f"'{extra}'='read'" in " ".join(call["options"]) and Path(call["env"]["TEMP"]).is_relative_to(nexus_data.resolve() / "sandbox")
    r = result(auto)
    assert (r["state"], r["code"], r["passed"], r["failed"], r["reason"]) == ("pass", 0, 3, 0, "") and status(dbp, tid) == "approve"
    assert (r["command"], r["sandbox"], r["read"], r["outside"]) == ([sys.executable, FAKE], True, [str(extra)], [])
    [run] = r["runs"]
    assert (run["where"], run["command"], run["passed"], run["failed"], run["skipped"]) == ("inside", r["command"], 3, 0, 1)
    assert auto.board_status()["tests"] == {"T-001": {**r, "stale": False}}
    assert "全量测试（沙箱里）" in auto.read_log("T-001", "1-tests.log") and nothing_left(nexus_data)


def test_outside_runs_after_and_is_recorded_separately(make, project, dbp, fake):  # noqa: F811
    boxed(project, "pass", outside=(command := fake.command("pass")))
    auto = make()
    to_review(dbp, project)
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None], paused(auto)
    [inside], [outside] = fake.formal(), fake.outside()
    assert Path(outside["cwd"]).resolve() == project.resolve() and outside["temp"] != inside["env"]["TEMP"]
    r = result(auto)
    assert (r["state"], r["passed"], r["failed"], r["command"], r["outside"]) == ("pass", 5, 0, [sys.executable, FAKE], command)
    assert [(x["where"], x["command"], x["passed"], x["failed"], x["skipped"]) for x in r["runs"]] == [
        ("inside", [sys.executable, FAKE], 3, 0, 1), ("outside", command, 2, 0, 5)]
    assert r["seconds"] == pytest.approx(sum(x["seconds"] for x in r["runs"]), abs=0.11)


# ---------- 沙箱不可用：不运行，只暂停 ----------


@pytest.mark.parametrize("how,reason", [("missing", "找不到 codex"), ("refused", "沙箱没有启动"), ("leak", "自检没通过")])
def test_unavailable_sandbox_pauses_without_running(make, project, dbp, fake, monkeypatch, nexus_data, how, reason):  # noqa: F811
    boxed(project, "pass", outside=fake.command("pass"))
    if how == "missing":
        def missing(*untrusted):
            raise NexusError("找不到 codex 命令")
        monkeypatch.setattr(sandbox, "codex", missing)
    fake.set(**{"refused": {"refuse": {"probe": [1, "", "Error: boom"]}}, "leak": {"leak": ["read-db"]}}.get(how, {}))
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick(), auto.tick()] == [REVIEW, TEST, None]
    assert runs(project) == [] and fake.formal() == [] and fake.outside() == []  # 里外两条命令都没有运行
    assert paused(auto).startswith(checks.BLOCKED) and reason in paused(auto) and auto.enabled
    d = nx.task_detail(dbp, tid)
    assert d["task"]["status"] == "approve" and not [n for n in d["notes"] if n["kind"] == "finding"]
    assert result(auto)["state"] == "error" and checks.passed(dbp, auto.git, d["task"]) is None and nothing_left(nexus_data)


def test_blocked_task_continues_once_sandbox_works(make, project, dbp, fake):  # noqa: F811
    boxed(project, "pass")
    fake.set(leak=["connect"])
    auto = make()
    to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and paused(auto).startswith(checks.BLOCKED)
    fake.set()
    auto.resume("T-001")
    assert auto.tick() == TEST and paused(auto) == "" and result(auto)["state"] == "pass" and len(runs(project)) == 1


# ---------- 失败、没测成 ----------


def test_failure_in_sandbox_reworks_and_skips_outside(make, project, dbp, fake):  # noqa: F811
    boxed(project, "fail", outside=fake.command("pass"))
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "todo" and fake.outside() == []
    body = finding(dbp, tid)
    assert "这些测试在沙箱里运行" in body and "沙箱外" not in body and "通过 2 个，失败 2 个" in body and FAKE in body
    assert [x["where"] for x in result(auto)["runs"]] == ["inside"]


def test_failure_outside_reworks_and_says_so(make, project, dbp, fake):  # noqa: F811
    boxed(project, "pass", outside=fake.command("fail"))
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "todo"
    body, r = finding(dbp, tid), result(auto)
    assert "失败的是沙箱外的测试" in body and "FAILED tests/test_hooks.py::test_junction - boom" in body
    assert "通过 1 个，失败 1 个" in body and str(fake.script) in body and FAKE not in body  # 只写失败的那次
    assert (r["state"], r["passed"], r["failed"]) == ("fail", 4, 1) and [x["state"] for x in r["runs"]] == ["pass", "fail"]


def test_outside_not_measured_only_pauses(make, project, dbp, fake):  # noqa: F811
    boxed(project, "pass", outside=fake.command("crash"))
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "approve"
    assert paused(auto).startswith(checks.CRASH) and paused(auto).endswith("（沙箱外）")
    r = result(auto)
    assert (r["state"], r["passed"], [x["passed"] for x in r["runs"]]) == ("error", None, [3, None])  # 认不出数量就不写合计


def test_changed_workspace_is_never_run_outside(make, project, dbp, fake):  # noqa: F811
    """沙箱里的测试能写工作目录：改了评审过的内容，就不能再拿到沙箱外运行。"""
    boxed(project, "write app.py", "pass", outside=fake.command("pass"))
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "approve" and fake.outside() == []
    assert paused(auto).startswith(checks.VOID) and "app.py" in paused(auto) and "没有运行" in paused(auto)


def test_timeout_and_stop_in_sandbox(make, project, dbp, fake, nexus_data):  # noqa: F811
    boxed(project, "hang", outside=fake.command("pass"), timeout=4)
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and paused(auto).startswith(checks.TIMEOUT)
    assert "跑到一半" in auto.read_log("T-001", "1-tests.log")
    wait_until(lambda: not any(map(alive, pids(project))), "超时的进程树被结束")
    before = result(auto)
    (project / "pid.txt").unlink()
    auto.resume("T-001")
    worker = threading.Thread(target=auto.tick, daemon=True)
    worker.start()
    wait_until(lambda: len(pids(project)) == 2, "沙箱里的测试在运行")
    auto.stop()
    worker.join(30)
    assert not worker.is_alive() and result(auto) == before and paused(auto) == "" and status(dbp, tid) == "approve"  # 停下的不留结果
    wait_until(lambda: not any(map(alive, pids(project))), "没有残留进程")
    assert fake.outside() == [] and nothing_left(nexus_data)


# ---------- 配置变了，旧结果失效 ----------


@pytest.mark.parametrize("change", ["off", "read", "outside"])
def test_changed_sandbox_config_voids_old_result(make, project, dbp, fake, tmp_path, change):  # noqa: F811
    boxed(project, "pass")
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST]
    look = lambda: checks.passed(dbp, auto.git, nx.task_detail(dbp, tid)["task"])  # noqa: E731
    assert look()["state"] == "pass"
    if change == "off":
        edit_tests(project, "sandbox = true\n", "")
    else:
        add(project, f"{change} = {json.dumps([str(tmp_path)])}")
    assert look() is None


def test_turning_sandbox_on_voids_old_result(make, project, dbp, fake):  # noqa: F811
    enable_tests(project, "pass")
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST]
    task = nx.task_detail(dbp, tid)["task"]
    assert checks.passed(dbp, auto.git, task)
    add(project, "sandbox = false")  # 写了 false 和没写一样
    assert checks.passed(dbp, auto.git, task)
    edit_tests(project, "sandbox = false", "sandbox = true")
    assert checks.passed(dbp, auto.git, task) is None


# ---------- 没写 sandbox 的照旧 ----------


def test_without_sandbox_nothing_changes(make, project, dbp, monkeypatch):  # noqa: F811
    """命令、当前目录、环境（不另加变量）和结果的内容都和以前一样，完全不碰沙箱。"""
    enable_tests(project, "pass")
    auto, started, tree = make(), [], agents.Tree
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: pytest.fail("没写 sandbox 也用了沙箱"))
    monkeypatch.setattr(agents, "Tree", lambda argv, *rest: started.append((argv, *rest)) or tree(argv, *rest))
    to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST]
    assert [s for s in started if s[0][0] not in ("claude", "codex", "agy")] == [([sys.executable, FAKE], auto.project, subprocess.DEVNULL, False)]
    r = result(auto)
    assert set(r) == {"task", "manifest", "command", "state", "code", "passed", "failed", "seconds", "log", "reason", "at", "shots"}
    assert (r["state"], r["passed"], r["failed"]) == ("pass", 3, 0) and "全量测试：" in auto.read_log("T-001", "1-tests.log")


# ---------- 配置写错 ----------


GOOD = '[tests]\ncommand = ["pytest"]\n'


@pytest.mark.parametrize("text,item", [
    (GOOD + 'sandbox = "true"\n', "sandbox 必须"), (GOOD + "sandbox = 1\n", "sandbox 必须"),
    (GOOD + 'sandbox = true\nread = "D:/x"\n', "read 必须"), (GOOD + 'sandbox = true\nread = ["data"]\n', "read 必须"),
    (GOOD + "sandbox = true\nread = [1]\n", "read 必须"), (GOOD + "sandbox = true\noutside = []\n", "outside 必须"),
    (GOOD + 'sandbox = true\noutside = "pytest"\n', "outside 必须"), (GOOD + 'outside = ["pytest"]\n', "只有在 sandbox = true"),
    (GOOD + "sandbox = false\nread = []\n", "只有在 sandbox = true"), (GOOD + "sandbox = true\nnetwork = true\n", "多了：network。"),
    (GOOD + "sandbox = true\nreads = []\nnetwork = true\n", "多了：network、reads。"), ("[tests]\nsandbox = true\n", "command 必须")])
def test_bad_sandbox_config_names_the_item(project, dbp, nexus_data, text, item):  # noqa: F811
    with open(project / ".nexus" / "auto.toml", "a", encoding="utf-8") as f:
        f.write("\n" + text)
    git(project, "commit", "-q", "--no-verify", "-m", "bad", "--", ".nexus/auto.toml")
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        with pytest.raises(NexusError) as e:
            auto.enable(True)
        assert "[tests]" in str(e.value) and item in str(e.value) and not auto.enabled
    finally:
        auto.close()


def test_good_sandbox_config_is_read(project, tmp_path):  # noqa: F811
    boxed(project, "pass", outside=["x", "-y"], read=tmp_path)
    assert load_settings(project).tests == ((sys.executable, FAKE), 60, True, (str(tmp_path),), ("x", "-y"))


# ---------- 体检 ----------


def test_health_check_uses_sandbox(board, project, record, root, fake, nexus_data):  # noqa: F811
    script(project, record, "pass")
    add(project, "sandbox = true", f"outside = {json.dumps(fake.command('pass'))}")
    r = check(board())
    assert (r["state"], r["passed"], r["reason"], r["cleanup"]) == ("pass", 5, "", None), r
    assert [(x["where"], x["passed"], x["skipped"]) for x in r["runs"]] == [("inside", 3, 0), ("outside", 2, 5)]
    assert [Path(c["cwd"]) for c in (*fake.formal(), *fake.outside())] == [root / "_check"] * 2
    assert gone(root, project) and nothing_left(nexus_data)


def test_health_check_without_sandbox_does_not_run(board, project, record, root, fake):  # noqa: F811
    script(project, record, "pass")
    add(project, "sandbox = true", f"outside = {json.dumps(fake.command('pass'))}")
    fake.set(refuse={"probe": [1, "", "Error: boom"]})
    r = check(board())
    assert r["state"] == "error" and r["reason"].startswith(checks.BLOCKED) and "boom" in r["reason"]
    assert not record.exists() and fake.outside() == [] and gone(root, project)


def test_health_check_leftovers_block_outside(board, project, record, root, fake):  # noqa: F811
    script(project, record, "leave")
    add(project, "sandbox = true", f"outside = {json.dumps(fake.command('pass'))}")
    r = check(board())
    assert r["state"] == "error" and "left.txt" in r["reason"] and fake.outside() == [] and gone(root, project)


def test_health_result_without_sandbox_is_unchanged(board, project, record):  # noqa: F811
    script(project, record, "pass")
    assert set(check(board())) == set(health.BLANK)


@pytest.mark.parametrize("where", ["inside", "outside"])
def test_findings_with_hint_stay_within_limit(where):
    r = {"runs": [{"where": where, "command": ["x" * 900], "code": 1, "passed": 0, "failed": 50, "seconds": 1.0}]}
    text = checks._findings(r, "=== short test summary info ===\n" + "\n".join(f"FAILED a::{i} {'长' * 200}" for i in range(80)))
    assert len(text) <= nx.FINDING_MAX and checks.HINT[where] in text
