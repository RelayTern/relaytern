"""T-102 项目体检（nexus/auto/health.py）。仓库、体检目录（<仓库>-wt/_check）和数据目录都在 pytest 的临时目录里。

[tests] 的命令是提交在临时项目里的 run_check.py（行为见 SCRIPT），或者真实的 pytest 跑一两个小测试；agent CLI 照 test_auto.py 换成假的。
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import sys
import threading
import venv
from contextlib import suppress
from pathlib import Path

import pytest

from nexus import commit, db as nx, mcp_server
from nexus.auto import checks, health
from nexus.auto.scheduler import OTHER, Auto
from nexus.db import NexusError

from .conftest import ROOT, commit_all, git
from .test_auto import app_client, calls, fake_clis, make, project, status, to_review, wait_until  # noqa: F401
from .test_checks import real_test_process  # noqa: F401
from .test_hub import alive
from .test_worktree import Busy, state, windows

START, CLEAN, LOG = "/api/auto/check", "/api/auto/check/clean", "/api/auto/check/log"
SCRIPT = '''"""python run_check.py <记录文件> <行为>：记下在哪运行、加载了什么，再按行为结束。wait 等 <记录文件>.go 出现再通过；hang 和 wait 最多等 120 秒。"""
import json, os, subprocess, sys, time
from pathlib import Path
record, mode = Path(sys.argv[1]), sys.argv[2]
kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"]) if mode == "hang" else None
if mode == "leave":
    Path("left.txt").write_text("x", encoding="utf-8")
    Path("ignored.log").write_text("x", encoding="utf-8")
info = {"cwd": os.getcwd(), "file": __file__, "prefix": sys.prefix, "app": Path("app.py").read_text(encoding="utf-8"),
        "pids": [os.getpid()] + ([kid.pid] if kid else [])}
(tmp := record.with_suffix(".tmp")).write_text(json.dumps(info), encoding="utf-8")
os.replace(tmp, record)
deadline = time.monotonic() + 120
while mode == "hang" or mode == "wait" and not record.with_suffix(".go").exists():
    if time.monotonic() > deadline:
        sys.exit("等了 120 秒还没有结束")
    time.sleep(0.05)
if mode == "fail":
    print("=== short test summary info ===\\nFAILED tests/test_app.py::test_version - boom\\n1 failed, 2 passed in 0.40s")
    sys.exit(1)
print("3 passed in 0.10s")
'''


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(health, "PAUSE", 0.05)


@pytest.fixture
def record(tmp_path) -> Path:
    return tmp_path / "record.json"


@pytest.fixture
def root(project) -> Path:  # noqa: F811
    return project.with_name(project.name + "-wt")


def configure(project: Path, *command, timeout: int = 60) -> None:  # noqa: F811
    """提交 run_check.py 和 [tests]。"""
    (project / "run_check.py").write_text(SCRIPT, encoding="utf-8")
    with open(project / ".nexus" / "auto.toml", "a", encoding="utf-8") as f:
        f.write(f"\n[tests]\ncommand = {json.dumps([str(c) for c in command])}\ntimeout_sec = {timeout}\n")
    commit_all(project, "tests config")


def script(project: Path, record: Path, mode: str, **kw) -> None:  # noqa: F811
    configure(project, sys.executable, "run_check.py", record, mode, **kw)


@pytest.fixture
def board(project, dbp, nexus_data):  # noqa: F811
    """建一个 Auto，相当于启动一次看板；开关关着。"""
    made = []

    def _board() -> Auto:
        made.append(Auto(project, dbp, nexus_data, interval=None))
        return made[-1]

    yield _board
    for auto in made:
        auto.close()


def finish(auto: Auto) -> dict:
    wait_until(lambda: not auto.running, "体检结束")
    return health.view(auto)["result"]


def check(auto: Auto) -> dict:
    health.start(auto)
    return finish(auto)


def started(record: Path) -> dict:
    """测试命令记下的内容。Windows 上文件刚换好名字时可能还被占用，读它会报 PermissionError：等到读得了为止，过了期限照样失败。"""
    text = []

    def read() -> bool:
        with suppress(FileNotFoundError, PermissionError):
            text.append(record.read_text(encoding="utf-8"))
        return bool(text)

    wait_until(read, "测试命令运行起来")
    return json.loads(text[0])


def gone(root: Path, project: Path) -> bool:  # noqa: F811
    """体检目录、标记文件和 git 登记都没有留下。"""
    return not (root.exists() and any(root.iterdir())) and git(project, "worktree", "list", "--porcelain").count("worktree ") == 1


# ---------- 六种结束方式 ----------


def test_pass_uses_committed_version_and_leaves_main_untouched(board, project, dbp, record, root):  # noqa: F811
    script(project, record, "pass")
    committed = (project / "app.py").read_text(encoding="utf-8")
    (project / "app.py").write_text("print('没提交')\n", encoding="utf-8")
    (project / "staged.txt").write_text("暂存的", encoding="utf-8")
    git(project, "add", "staged.txt")
    (project / "new.txt").write_text("未跟踪的", encoding="utf-8")
    (project / "ignored.log").write_text("被忽略的", encoding="utf-8")
    toml = project / ".nexus" / "auto.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace('"pass"]', '"fail"]'), encoding="utf-8")  # 没提交的规则不采用
    tid = nx.create_task(dbp, "任务", "规格")
    auto = board()
    before, task = state(project), nx.task_detail(dbp, tid)
    assert health.view(auto) == {"running": False, "stale": False, "result": None}
    r = check(auto)
    assert (r["state"], r["passed"], r["failed"], r["reason"], r["cleanup"]) == ("pass", 3, 0, "", None)
    assert r["commit"] == git(project, "rev-parse", "HEAD").strip() and 0 <= r["seconds"] < 60 and r["at"]
    assert (r["names"], r["ignored"], r["leftover"]) == ([], [], [])  # 通过时不列主目录里被忽略的内容
    ran = started(record)
    assert Path(ran["cwd"]) == root / "_check" and ran["app"] == committed
    assert state(project) == before and gone(root, project)
    assert json.loads((auto.dir / "check.json").read_text(encoding="utf-8")) == r and "3 passed" in (auto.dir / "check.log").read_text(encoding="utf-8")
    st = auto.board_status()
    assert (st["runs"], st["global"]["runs"], st["tasks"], st["halt"], st["enabled"], st["running"]) == (0, 0, {}, "", False, None)
    assert st["check"]["result"] == r and nx.task_detail(dbp, tid) == task
    git(project, "commit", "-q", "--no-verify", "-m", "next", "--", "app.py")
    assert health.view(auto) == {"running": False, "stale": True, "result": r}  # HEAD 变了：旧版本的结果


def test_failure_lists_failed_cases(board, project, record, root):  # noqa: F811
    script(project, record, "fail")
    r = check(board())
    assert (r["state"], r["code"], r["passed"], r["failed"]) == ("fail", 1, 2, 1)
    assert r["names"] == ["FAILED tests/test_app.py::test_version - boom"] and gone(root, project)


def test_dependency_on_ignored_file_fails_and_is_named(board, project, root):  # noqa: F811
    """真实的 pytest：测试读一个被忽略的文件，主目录里能过，体检不通过，并列出它的名字；内容一个字都不出现。"""
    (project / ".gitignore").write_text("local.cfg\n.env*\ncache/\ndata/*\n__pycache__/\nsub/deep.log\n", encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_cfg.py").write_text("def test_cfg():\n    assert open('local.cfg', 'rb').read()\n", encoding="utf-8")
    (project / "sub").mkdir()
    (project / "sub" / "kept.txt").write_text("x", encoding="utf-8")
    configure(project, sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    for name in ("local.cfg", ".env", ".env.local", "cache/a.bin", "data/b.bin", "sub/deep.log"):
        (project / name).parent.mkdir(exist_ok=True)
        (project / name).write_text("SECRET-内容", encoding="utf-8")
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=project, check=True, capture_output=True, timeout=60)
    auto = board()
    r = check(auto)
    assert (r["state"], r["passed"], r["failed"]) == ("fail", 0, 1), r
    assert len(r["names"]) == 1 and r["names"][0].startswith("FAILED tests/test_cfg.py::test_cfg")
    assert {".env", ".env.local", "cache/", "local.cfg"} <= set(r["ignored"]) and not any("deep.log" in x for x in r["ignored"])
    assert "SECRET" not in json.dumps(auto.board_status(), ensure_ascii=False) and gone(root, project)


def test_timeout_kills_tree_and_cleans(board, project, record, root):  # noqa: F811
    script(project, record, "hang", timeout=3)
    r = check(board())
    assert r["state"] == "error" and r["reason"].startswith(checks.TIMEOUT) and r["cleanup"] is None and gone(root, project)
    wait_until(lambda: not any(map(alive, started(record)["pids"])), "超时的进程树被结束")


@pytest.mark.parametrize("program", ["./no/such/program", "./run.cmd"])
def test_program_that_cannot_start(board, project, root, program):  # noqa: F811
    configure(project, program, "x")
    r = check(board())
    assert r["state"] == "error" and r["reason"].startswith(checks.START) and r["code"] is None and gone(root, project)


@pytest.mark.parametrize("how", ["stop", "close"])
def test_stopped_check_is_killed_and_cleaned(board, project, record, root, how):  # noqa: F811
    script(project, record, "hang")
    auto = board()
    health.start(auto)
    pids = started(record)["pids"]
    assert all(map(alive, pids)) and health.view(auto)["running"] and (root / "_check").exists()
    getattr(auto, how)()
    assert "结束了体检" in auto.halt and not auto.enabled
    if how == "close":  # 正常退出：清理完才放开项目锁
        assert not auto.running
        auto = board()
    r = finish(auto)
    assert (r["state"], r["reason"], r["code"], r["cleanup"]) == ("stopped", health.HALTED, None, None) and gone(root, project)
    wait_until(lambda: not any(map(alive, pids)), "没有残留进程")


def test_stop_before_tests_start(board, project, record, root, monkeypatch):  # noqa: F811
    """还在建体检目录时点了立即停止：测试不会启动，目录照样清理。"""
    from nexus import worktree
    script(project, record, "pass")
    auto, create = board(), worktree.create_check
    monkeypatch.setattr(worktree, "create_check", lambda g: (create(g), auto.stop())[0])
    r = check(auto)
    assert r["state"] == "stopped" and not record.exists() and gone(root, project)


CRASH = """import os, sys, time
from pathlib import Path
from nexus.auto import health
from nexus.auto.scheduler import Auto
project, dbp, data, record = map(Path, sys.argv[1:])
auto = Auto(project, dbp, data, interval=None)
health.start(auto)
while not record.exists():
    time.sleep(0.05)
os._exit(9)
"""


def test_board_crash_is_visible_and_can_be_cleaned_after_restart(board, project, dbp, nexus_data, record, root):  # noqa: F811
    script(project, record, "wait")
    before = state(project)
    p = subprocess.run([sys.executable, "-c", CRASH, project, dbp, nexus_data, record], cwd=ROOT, capture_output=True, timeout=60)
    assert p.returncode == 9, p.stderr.decode("utf-8", "replace")
    record.with_suffix(".go").write_text("", encoding="utf-8")  # 非 Windows 上测试进程还在：让它自己结束
    wait_until(lambda: not any(map(alive, started(record)["pids"])), "测试进程结束")
    auto = board()  # 看板重启
    st = auto.board_status()["check"]
    assert not st["running"] and (st["result"]["state"], st["result"]["reason"]) == ("stopped", health.CRASHED)
    assert st["result"]["cleanup"]["path"] == str(root / "_check") and "中途关闭" in st["result"]["cleanup"]["reason"]
    with pytest.raises(NexusError, match="重试清理"):
        health.start(auto)
    assert (root / "_check").exists()  # 不自动清理
    r = health.clean(auto)["result"]
    assert (r["state"], r["reason"], r["cleanup"]) == ("stopped", health.CRASHED, None) and gone(root, project) and state(project) == before
    assert check(auto)["state"] == "pass"  # 清掉以后可以再次体检


# ---------- 加载谁的代码、用谁的程序 ----------


def test_code_from_check_dir_program_from_main_venv(board, project, record, root):  # noqa: F811
    venv.create(project / ".venv", with_pip=False)
    python = next(p for p in (".venv/Scripts/python.exe", ".venv/bin/python") if (project / p).exists())
    (project / ".gitignore").write_text(".venv/\n__pycache__/\n", encoding="utf-8")
    configure(project, python, "-m", "run_check", record, "pass")
    auto = board()
    assert check(auto)["state"] == "pass", (auto.dir / "check.log").read_text(encoding="utf-8")
    ran = started(record)
    assert Path(ran["prefix"]).resolve() == (project / ".venv").resolve()
    assert Path(ran["file"]) == root / "_check" / "run_check.py" and Path(ran["cwd"]) == root / "_check"


# ---------- 运行位 ----------


def test_no_task_is_started_during_check(make, project, dbp, record, tmp_path, monkeypatch):  # noqa: F811
    script(project, record, "wait")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    tid = to_review(dbp, project)
    health.start(auto)
    started(record)
    assert auto.tick() is None and calls(tmp_path) == [] and status(dbp, tid) == "review"
    assert checks.run(auto, auto._tasks()[0], auto.settings) is None  # 全量测试也不能同时运行
    for again in (lambda: health.start(auto), lambda: health.clean(auto), lambda: auto.enable(True)):
        with pytest.raises(NexusError, match="正在运行"):
            again()
    record.with_suffix(".go").write_text("", encoding="utf-8")
    assert finish(auto)["state"] == "pass" and auto.enabled and auto.status()["runs"] == 0
    assert auto.tick() == "codex review T-001"  # 体检结束后照常接着做


@pytest.mark.parametrize("busy", ["agent", "tests"])
def test_check_refused_while_something_runs(make, project, dbp, record, root, monkeypatch, busy):  # noqa: F811
    script(project, record, "wait")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang" if busy == "agent" else "pass")
    auto = make()
    to_review(dbp, project)
    if busy == "tests":
        auto.tick()
    worker = threading.Thread(target=auto.tick, daemon=True)
    worker.start()
    wait_until(lambda: auto.running, "运行起来")
    assert auto.running["role"] == ("review" if busy == "agent" else "test")
    with pytest.raises(NexusError, match="正在运行"):
        health.start(auto)
    assert not root.exists() and not (auto.dir / "check.json").exists()
    auto.stop()
    worker.join(30)


# ---------- 不能开始 ----------


def test_refused_without_tests_commit_or_ownership(board, project, dbp, nexus_data, record, root, tmp_path):  # noqa: F811
    auto = board()
    with open(project / ".nexus" / "auto.toml", "a", encoding="utf-8") as f:
        f.write('\n[tests]\ncommand = ["x"]\n')  # 只在工作区里，还没提交
    with pytest.raises(NexusError, match=r"没有配置 \[tests\]"):
        health.start(auto)
    git(project, "checkout", "-q", "--", ".nexus/auto.toml")
    script(project, record, "pass")
    other = board()  # 同一个项目的另一个看板实例
    for call in (health.start, health.clean):
        with pytest.raises(NexusError, match=OTHER):
            call(other)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-q")
    empty = Auto(fresh, dbp, nexus_data, interval=None)
    with pytest.raises(NexusError, match="至少一个 commit"):
        health.start(empty)
    empty.close()
    assert not root.exists() and not record.exists() and not (tmp_path / "fresh-wt").exists() and auto.running is None


def test_endpoints_need_origin_of_this_board(project, record, root, request):  # noqa: F811
    script(project, record, "pass")
    app, c = request.getfixturevalue("app_client")
    auto = app.state.auto
    for origin in ("", "http://evil.example"):
        for path in (START, CLEAN):
            assert c.post(path, headers={"Origin": origin}).status_code == 403
    assert auto.running is None and not root.exists() and not (auto.dir / "check.json").exists()
    assert c.get(LOG).status_code == 400
    assert c.post(START).json()["running"]["task"] == "体检"
    finish(auto)
    st = c.get("/api/auto/state").json()["check"]
    assert st["result"]["state"] == "pass" and not st["running"] and not st["stale"]
    log = c.get(LOG)
    assert "3 passed" in log.text and log.headers["X-Content-Type-Options"] == "nosniff" and log.headers["content-type"].startswith("text/plain")
    assert c.post(CLEAN).json() == st  # 没有要清理的：什么也不做


def test_agents_have_no_entry():
    source = inspect.getsource(mcp_server)
    assert "health" not in source and "体检" not in source


# ---------- 待清理 ----------


@windows
def test_busy_check_dir_is_pending_until_cleaned(board, project, record, root):  # noqa: F811
    script(project, record, "wait")
    before, auto = state(project), board()
    health.start(auto)
    started(record)
    with Busy(root / "_check" / "app.py"):
        record.with_suffix(".go").write_text("", encoding="utf-8")
        r = finish(auto)
        assert r["state"] == "pass" and r["cleanup"]["path"] == str(root / "_check") and "被占用" in r["cleanup"]["reason"]
        auto.close()
        auto = board()  # 看板重启后仍然看得到
        assert health.view(auto)["result"] == r
        with pytest.raises(NexusError, match="还没有清掉"):
            health.start(auto)
        assert health.clean(auto)["result"]["cleanup"]["path"] == str(root / "_check")
    assert health.clean(auto)["result"] == {**r, "cleanup": None}
    assert gone(root, project) and state(project) == before


def test_foreign_dir_is_never_deleted(board, project, record, root):  # noqa: F811
    script(project, record, "pass")
    (root / "_check").mkdir(parents=True)
    (root / "_check" / "mine.txt").write_text("我的", encoding="utf-8")
    auto = board()
    r = check(auto)
    assert r["state"] == "error" and "已经存在" in r["reason"] and r["cleanup"]["path"] == str(root / "_check") and not record.exists()
    assert "请人工检查" in health.clean(auto)["result"]["cleanup"]["reason"]
    assert (root / "_check" / "mine.txt").read_text(encoding="utf-8") == "我的"
    shutil.rmtree(root / "_check")  # 人自己移走以后再点一次
    assert health.clean(auto)["result"]["cleanup"] is None and check(auto)["state"] == "pass"


def test_commit_in_progress_leaves_nothing_behind(board, project, record, root):  # noqa: F811
    script(project, record, "pass")
    auto = board()
    with commit._lock:
        r = check(auto)
    assert r["state"] == "error" and "正在进行" in r["reason"] and r["cleanup"] is None and gone(root, project)
    assert check(auto)["state"] == "pass"


def test_unreadable_result_is_explained_and_rewritten(board, project, record):  # noqa: F811
    script(project, record, "pass")
    auto = board()
    for text in ("{broken", "[]", '{"state": "?"}'):
        (auto.dir / "check.json").write_text(text, encoding="utf-8")
        r = health.view(auto)["result"]
        assert r["state"] == "error" and "读不了或内容异常" in r["reason"]
    assert check(auto)["state"] == "pass"


# ---------- 测试留下的文件 ----------


def test_leftover_files_are_listed(board, project, record, root):  # noqa: F811
    script(project, record, "leave")
    r = check(board())
    assert (r["state"], r["leftover"], r["cleanup"]) == ("pass", ["未跟踪 left.txt"], None) and gone(root, project)


def test_long_lists_are_cut():
    items = health._list(lambda: [str(i) for i in range(200)])
    assert len(items) == health.LIST_MAX + 1 and "共 200 项" in items[-1]
