"""T-123：python -P -m nexus.tools.sandbox_test，实现方在任务目录里经沙箱跑 pytest。

codex 换成 tests/fake_codex.py，主目录 .venv 里的 pytest 换成 PYTEST（按第一个参数决定结果），绝不启动真实的 codex。
调度器什么时候让 Claude 用它，见 test_auto_sandbox.py。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from nexus import db as nx, exe, sandbox, worktree
from nexus.chat import agents
from nexus.gitops import Git
from nexus.tools import sandbox_test
from nexus.tools.sandbox_test import CODES, MARK

from .conftest import ROOT, commit_all, git, init_repo
from .test_sandbox import FAKE, env  # noqa: F401

OUT, ERR = "通过 3 个\r\n".encode("gbk"), "警告：中文\n".encode()
PYTEST = f"""import json, os, sys, time
with open("ran.json", "w", encoding="utf-8") as f:
    json.dump({{"args": sys.argv[1:], "cwd": os.getcwd(), "python": sys.prefix, "tmpdir": os.environ.get("TMPDIR")}}, f)
sys.stdout.buffer.write({OUT!r})
sys.stderr.buffer.write({ERR!r})
sys.stdout.flush()
sys.stderr.flush()
if sys.argv[1] == "hang":
    time.sleep(120)
sys.exit(int(sys.argv[1]))
"""


class Box:
    """主目录 repo（.venv 里有假 pytest，已提交 sandbox = true）、登记过的任务目录 repo-wt/T-001、假 codex 的设置。"""

    def __init__(self, tmp: Path, venv: Path, data: Path):
        self.main, self.data = init_repo(tmp / "repo"), data
        shutil.copytree(venv, self.main / ".venv", symlinks=True)
        site = next(p for p in (self.main / ".venv").rglob("site-packages") if p.is_dir())
        (site / "pytest.py").write_text(PYTEST, encoding="utf-8")
        with open(self.main / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
            f.write("\n.venv/\nruntime/\n")
        git(self.main, "branch", "-M", "main")
        self.tests('sandbox = true')
        self.db = self.main / "runtime" / "nexus.db"
        nx.init_db(self.db)
        self.cwd = Path(self.task()["worktree"])
        self.settings = tmp / "fake" / "settings.json"
        self.settings.parent.mkdir()
        self.set()

    def tests(self, *lines: str) -> None:
        (self.main / ".nexus").mkdir(exist_ok=True)
        text = "\n".join(('[tests]', 'command = ["unused"]', *lines)) + "\n"
        (self.main / ".nexus" / "auto.toml").write_text(text, encoding="utf-8")
        commit_all(self.main, "tests")

    def task(self) -> dict:
        return worktree.create_task(self.db, Git(self.main), nx.create_task(self.db, "任务", "## 验收标准\n- 无"))

    def set(self, **settings) -> None:
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

    def ran(self) -> dict | None:
        path = self.cwd / "ran.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


@pytest.fixture
def box(tmp_path, env, nexus_data, monkeypatch) -> Box:  # noqa: F811
    made, locate = Box(tmp_path, env, nexus_data), agents.locate
    monkeypatch.setattr(sandbox, "codex", lambda *untrusted: [sys.executable, str(FAKE), str(made.settings)])
    monkeypatch.setattr(agents, "locate", lambda name, *a: (None, None) if name == "node" else locate(name, *a))
    monkeypatch.delenv("NEXUS_DB", raising=False)
    monkeypatch.chdir(made.cwd)
    return made


@pytest.fixture
def run(capsysbinary):
    """在当前目录运行一次，返回 (退出码, 标准输出, 标准错误)。"""
    def _run(*args: str) -> tuple[int, bytes, bytes]:
        code = sandbox_test.main(list(args))
        return code, *capsysbinary.readouterr()
    return _run


def refused(got: tuple[int, bytes, bytes], state: str) -> str:
    """测试没有运行：退出码和最后一行都和测试失败不同。返回最后一行。"""
    code, _, err = got
    last = err.decode("utf-8").rstrip().splitlines()[-1]
    assert code == CODES[state] and last.startswith(MARK) and "不是测试失败" in last and f"退出码 {code}" in last, got
    return last


# ---------- 正常运行 ----------


@pytest.mark.parametrize("code", [0, 1, 2, 5])
def test_output_and_exit_code_are_unchanged(box, run, monkeypatch, code):
    monkeypatch.setenv("TMPDIR", "agent-tmp")
    args = [str(code), "tests/test_a.py::test_x[中 文]", "-k", "a or b", "--project", "D:/other"]  # 全部交给 pytest，没有自己的参数
    assert run(*args) == (code, OUT, ERR)
    ran = box.ran()
    assert ran["args"] == args and Path(ran["cwd"]) == box.cwd and Path(ran["python"]).resolve() == (box.main / ".venv").resolve()
    assert ran["tmpdir"] is None and not any((box.data / "sandbox").iterdir())


def test_everything_else_comes_from_the_current_directory(box, run, tmp_path, monkeypatch):
    (extra := tmp_path / "fixtures").mkdir()
    box.tests("sandbox = true", "timeout_sec = 77", f"read = {json.dumps([str(extra)])}")
    seen = []
    monkeypatch.setattr(sandbox, "run", lambda *a: seen.append(a) or sandbox.Result(sandbox.DONE, 0))
    monkeypatch.chdir(second := Path(box.task()["worktree"]))
    python = box.main / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert run("-q") == (0, b"", b"")
    assert seen == [([str(python), "-m", "pytest", "-q"], second, box.main, box.data, box.db, 77, (extra,))]
    monkeypatch.delenv("NEXUS_DATA_DIR")  # 没设时和看板一样，取安装目录旁边的 NexusData
    monkeypatch.setattr(exe, "INSTALL", tmp_path / "nexus")
    assert run("-q")[0] == 0 and seen[1][3] == tmp_path / "NexusData"


# ---------- 不能在这里运行 ----------


@pytest.mark.parametrize("where", ["main", "subfolder", "unregistered", "check", "elsewhere", "other-wt"])
def test_only_registered_task_directories(box, run, tmp_path, monkeypatch, where):
    place = {"main": box.main, "subfolder": box.cwd / "tests", "unregistered": box.cwd.with_name("T-002"), "check": box.cwd.with_name("_check"),
             "elsewhere": tmp_path / "x" / "T-001", "other-wt": tmp_path / "x-wt" / "T-001"}[where]
    if where == "unregistered":  # 任务存在，但没有任务目录
        nx.create_task(box.db, "第二个", "无")
    place.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(place)
    monkeypatch.setattr(sandbox, "run", lambda *a: pytest.fail("不该运行"))
    assert "任务目录" in refused(run("0"), "refused") and refused(run("--rootdir", str(box.cwd)), "refused")
    assert box.ran() is None and not (place / "ran.json").exists()


def test_moved_task_directory_is_refused(box, run):
    git(box.cwd, "switch", "-q", "-c", "elsewhere")
    assert "不在任务分支" in refused(run("0"), "refused") and box.ran() is None


@pytest.mark.parametrize("lines", [(), ("sandbox = false",)])
def test_project_without_sandbox_is_refused(box, run, monkeypatch, lines):
    box.tests(*lines)
    monkeypatch.chdir(box.task()["worktree"])
    assert "sandbox = true" in refused(run("0"), "refused") and box.ran() is None


def test_unexpected_error_does_not_look_like_a_test_failure(box, run, monkeypatch):
    def broken(*a):
        raise RuntimeError("boom\nline 2")
    monkeypatch.setattr(sandbox, "run", broken)
    assert "RuntimeError: boom line 2" in refused(run("0"), "refused")


def test_command_line_outside_task_directory(tmp_path):
    """按提示词里的写法真的启动一次。"""
    r = subprocess.run([sys.executable, "-P", "-m", "nexus.tools.sandbox_test", "-q"], cwd=tmp_path, capture_output=True, timeout=60)
    assert r.stdout == b"" and "不是任务目录" in refused((r.returncode, r.stdout, r.stderr), "refused")


# ---------- 沙箱用不了、超时 ----------


@pytest.mark.parametrize("how,state,reason", [
    ("missing", sandbox.UNSTARTED, "找不到 codex"), ("refused", sandbox.UNSTARTED, "沙箱没有启动"), ("late", sandbox.UNSTARTED, "沙箱没有启动"),
    ("leak", sandbox.UNCHECKED, "自检没通过")])
def test_unavailable_sandbox_is_not_a_test_failure(box, run, monkeypatch, how, state, reason):
    if how == "missing":
        def missing(*untrusted):
            raise nx.NexusError("找不到 codex 命令")
        monkeypatch.setattr(sandbox, "codex", missing)
    told = [1, "", "Error: boom"]  # 沙箱没有启动时 codex 的退出码也是 1，和 pytest 的测试失败一样
    box.set(**{"refused": {"refuse": {"probe": told}}, "late": {"refuse": {"command": told}}, "leak": {"leak": ["read-db"]}}.get(how, {}))
    got = run("0")
    assert reason in refused(got, state) and OUT not in got[1] and box.ran() is None  # 没有改用没有沙箱的方式


def test_timeout_keeps_output(box, run, monkeypatch):
    box.tests("sandbox = true", "timeout_sec = 5")
    monkeypatch.chdir(box.task()["worktree"])
    got = run("hang")
    assert "超过 5 秒" in refused(got, "timeout") and got[1] == OUT and got[2].startswith(ERR)


def test_codes_do_not_collide_with_pytest(box, run, monkeypatch):
    assert not set(CODES.values()) & {*map(int, pytest.ExitCode)} and len(set(CODES.values())) == 4
    monkeypatch.setattr(sandbox, "run", lambda *a: sandbox.Result(sandbox.DONE, 0xC0000005))  # Windows 上进程崩溃：换成等价的有符号数
    assert run("0")[0] == 0xC0000005 - (1 << 32)


def test_code_budget():
    """行数预算见 CONFIRMED.md「沙箱隔离」：nexus/tools/sandbox_test.py 不超过 80 行，单独计算。"""
    assert len((ROOT / "nexus" / "tools" / "sandbox_test.py").read_text(encoding="utf-8").splitlines()) <= 80
