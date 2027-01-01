"""T-121：nexus/sandbox.py 用 codex sandbox 隔离运行命令，运行前自检。
平时的测试用假的 codex（tests/fake_codex.py）；最后一组标 slow，用真实的 codex sandbox（不调用模型），没有 codex 时跳过。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import venv
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import exe, sandbox
from nexus.chat import agents
from nexus.sandbox import DONE, LABELS, STATUS, UNCHECKED, UNSTARTED
from tests.conftest import ROOT, git, init_repo
from tests.test_chat import alive

FAKE = Path(__file__).with_name("fake_codex.py")
WINDOWS = os.name == "nt"
LEAKS = dict(zip(LABELS, ("read-decoy", "write-data", "write-home", "read-db", "connect", "no-git")))


def until(done, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, "等不到"
        time.sleep(0.05)


def make_venv(folder: Path) -> Path:
    venv.create(folder, with_pip=False, symlinks=not WINDOWS)
    return folder


class Box:
    """主目录 main（有 .venv 和任务库）、任务目录 cwd、数据目录 data，都在 tmp_path 里。"""

    def __init__(self, tmp: Path, env: Path, name: str = "main"):
        self.tmp, self.main, self.data = tmp, init_repo(tmp / name), tmp / "data"
        shutil.copytree(env, self.main / ".venv", symlinks=True)
        with open(self.main / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
            f.write(".venv/\nruntime/\n")
        self.data.mkdir()
        self.db = self.main / "runtime" / "nexus.db"
        self.db.parent.mkdir()
        self.db.write_bytes(b"SQLite")
        self.cwd = tmp / "wt" / "T-001"
        git(self.main, "worktree", "add", "-q", "-b", "task/T-001", str(self.cwd))
        self.python = str(self.main / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python"))
        self.settings = tmp / "fake" / "settings.json"
        self.settings.parent.mkdir()
        self.set()

    def set(self, **settings) -> None:
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

    def run(self, code: str = "", *args: str, cwd: Path | None = None, timeout: float = 60, **more) -> sandbox.Result:
        return sandbox.run([self.python, "-c", code, *args], cwd or self.cwd, self.main, self.data, self.db, timeout, **more)

    def calls(self) -> list[dict]:
        path = self.settings.with_name("calls.jsonl")
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def formal(self) -> list[dict]:
        return [c for c in self.calls() if Path(c["command"][-1]).name != "probe.py"]

    def left(self) -> list[str]:
        """数据目录里留下的东西（空的 sandbox/ 除外）。"""
        return [str(p) for p in self.data.rglob("*") if p != self.data / "sandbox"]


@pytest.fixture(scope="module")
def env(tmp_path_factory) -> Path:
    return make_venv(tmp_path_factory.mktemp("venv") / "v")


@pytest.fixture
def real(tmp_path, env) -> Box:
    return Box(tmp_path, env)


@pytest.fixture
def box(real, monkeypatch) -> Box:
    monkeypatch.setattr(sandbox, "codex", lambda *untrusted: [sys.executable, str(FAKE), str(real.settings)])
    return real


# ---------- 参数和环境 ----------

def test_full_command_and_env(box, tmp_path, monkeypatch):
    node, config = tmp_path / "nodejs", tmp_path / "人工 配置"
    node.mkdir()
    config.mkdir()
    locate = agents.locate
    monkeypatch.setattr(agents, "locate", lambda name, *a: (str(node / "node.exe"), None) if name == "node" else locate(name, *a))
    monkeypatch.setenv("GH_TOKEN", "secret-for-test")
    monkeypatch.setenv("CODEX_HOME", "user-codex")
    plain = agents.child_env(False)
    r = box.run("", "参数 1", extra=(config,))
    assert (r.state, r.code) == (DONE, 0), r

    check, formal = box.calls()
    assert formal["command"] == [box.python, "-c", "", "参数 1"]
    tmp = Path(formal["env"]["TEMP"])
    base = tmp.parent
    assert base.parent == box.data / "sandbox"
    found = Path(exe.git())
    git_root = next(p for p in found.parents if (p / "cmd" / "git.exe").is_file()) if WINDOWS else found.parent
    home = next(line.partition("=")[2].strip() for line in (box.main / ".venv/pyvenv.cfg").read_text("utf-8").splitlines() if line.startswith("home"))
    allowed = [box.main / ".venv", Path(home), box.main / ".git", git_root, node, base / "home", config]
    both = dict.fromkeys(str(q) for p in allowed for q in (p, p.resolve()))  # 经过链接的，真实位置也要放行
    table = "{':root'='deny',':minimal'='read'," + ",".join(f"'{p}'='read'" for p in both) + "}"
    assert formal["options"] == check["options"] == [
        "-c", "windows.sandbox=mxc", "-c", "default_permissions='nexus'", "-c", "permissions.nexus.extends=':workspace'",
        "-c", f"permissions.nexus.filesystem={table}", "sandbox", "-P", "nexus", "-C", str(box.cwd)]
    assert "network" not in " ".join(formal["options"]) and Path(formal["cwd"]) == box.cwd

    drive, rest = os.path.splitdrive(base / "home")
    added = {"SYSTEMDRIVE": os.environ.get("SYSTEMDRIVE", "C:"), "CODEX_HOME": str(base / "codex"), "GIT_CONFIG_GLOBAL": "NUL",
             "HOME": str(base / "home"), "HOMEDRIVE": drive, "HOMEPATH": rest,
             "TEMP": str(tmp), "TMP": str(tmp), "PYTEST_DEBUG_TEMPROOT": str(tmp)}
    for call in (check, formal):  # 其余和别的命令行工具一样；「=C:」、__PYVENV_LAUNCHER__、LC_CTYPE 是系统和 Python 自己加的
        got = {k: v for k, v in call["env"].items() if not k.startswith(("=", "__PYVENV")) and k != "LC_CTYPE"}
        assert got == {k: v for k, v in (plain | added).items() if k != "LC_CTYPE"}
    assert agents.child_env(False) == plain and box.left() == []


def test_main_directory_denies_runtime(box):
    """直接在主目录里跑：runtime/ 不能读。任务目录里跑时主目录本来就读不到，不写这一条。"""
    assert box.run(cwd=box.main).state == DONE and box.run().state == DONE
    tables = [next(o for o in c["options"] if "filesystem=" in o) for c in box.formal()]
    rule = f"'{box.main / 'runtime'}'='deny'"
    assert rule in tables[0] and rule not in tables[1]


def test_tree_env_only_when_given(tmp_path, monkeypatch):
    monkeypatch.setenv("TEMP", "board-temp")
    dump = "import os, sys; sys.stdout.write(os.environ.get('TEMP', '') + '|' + os.environ.get('HOMEPATH2', ''))"
    seen = []
    for more in ((), ({"TEMP": "own", "HOMEPATH2": "x"},)):
        tree = agents.Tree([sys.executable, "-c", dump], tmp_path, subprocess.DEVNULL, False, *more)
        try:
            seen.append(tree.proc.communicate(timeout=30)[0])
        finally:
            tree.close()
    assert seen == [b"board-temp|", b"own|x"]


@pytest.mark.parametrize("where", ["main", "extra"])
def test_single_quote_refused(tmp_path, env, monkeypatch, where):
    box = Box(tmp_path, env, "it's" if where == "main" else "main")
    monkeypatch.setattr(sandbox, "codex", lambda *u: [sys.executable, str(FAKE), str(box.settings)])
    (extra := tmp_path / "o'config").mkdir()
    r = box.run(extra=(extra,) if where == "extra" else ())
    assert r.state == UNSTARTED and "单引号" in r.reason and r.code is None
    assert box.calls() == [] and box.left() == []


def test_too_wide_or_missing_grant_refused(box, tmp_path):
    for bad, why in ((box.data, "范围太大"), (tmp_path, "范围太大"), (box.db.parent, "范围太大"), (Path.home(), "范围太大"),
                     (Path(box.main.anchor), "范围太大"), (tmp_path / "none", "不是现有的目录"), (Path("relative"), "不是绝对路径")):
        r = box.run(extra=(bad,))
        assert r.state == UNSTARTED and why in r.reason, bad
    assert box.calls() == [] and box.left() == []


def test_grants(tmp_path, monkeypatch):
    """Git 的安装目录从 cmd、bin 和 mingw64\\bin 里的 git 都能找到；没装 Node 不算错；没有 .venv 不能运行。"""
    root, python = tmp_path / "Git", tmp_path / "Python"
    (root / "mingw64" / "bin").mkdir(parents=True)
    main = tmp_path / "main"
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): (None, None))
    monkeypatch.setattr(exe, "git", lambda *a: str(root / "cmd" / "git.exe"))
    with pytest.raises(sandbox.NexusError, match="读不了主目录的 .venv"):
        sandbox._grants(main, main)
    (main / ".venv").mkdir(parents=True)
    (main / ".venv" / "pyvenv.cfg").write_text(f"home = {python}\nversion = 3.14\n", encoding="utf-8")
    for place in ("cmd", "bin", "mingw64/bin"):
        monkeypatch.setattr(exe, "git", lambda *a, place=place: str(root / place / "git.exe"))
        assert sandbox._grants(main, main) == [main / ".venv", python, main / ".git", root]


def test_codex_program(tmp_path, monkeypatch):
    """codex.exe 直接运行；npm 的 codex.cmd 改用 node 运行 codex.js，不经过 cmd.exe；其他情况拒绝。"""
    found = {"codex": (str(tmp_path / "codex.exe"), None), "node": (str(tmp_path / "node.exe"), None)}
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): found[name])
    assert sandbox.codex() == [str(tmp_path / "codex.exe")]
    if WINDOWS:
        found["codex"] = str(tmp_path / "codex.cmd"), None
        with pytest.raises(sandbox.NexusError, match="要经过 shell"):
            sandbox.codex()
        script = tmp_path / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        script.parent.mkdir(parents=True)
        script.touch()
        assert sandbox.codex() == [str(tmp_path / "node.exe"), str(script)]
    for bad, why in (((None, None), "找不到 codex"), (("x", "位于项目里，不可信"), "不可信")):
        found["codex"] = bad
        with pytest.raises(sandbox.NexusError, match=why):
            sandbox.codex()


# ---------- 自检 ----------

@pytest.mark.parametrize("label", LABELS)
def test_each_failed_check_blocks_command(box, label):
    box.set(leak=[LEAKS[label]])
    r = box.run("open('ran', 'w')")
    assert r.state == UNCHECKED and r.code is None and r.reason.startswith(f"自检没通过：{label}：沙箱里"), r
    assert len(box.calls()) == 1 and not box.formal() and not (box.cwd / "ran").exists() and box.left() == []


@pytest.mark.parametrize("label", [x for x in LABELS if x != STATUS])
def test_must_work_outside_sandbox_first(box, monkeypatch, label):
    """沙箱外本来就做不到的，沙箱里做不到说明不了什么。"""
    monkeypatch.setattr(sandbox, "PROBE", sandbox.PROBE.replace("    try:\n", f"    try:\n        if label == {label!r}: raise OSError('boom')\n"))
    r = box.run()
    assert r.state == UNCHECKED and r.reason.startswith(f"自检没通过：{label}：沙箱外") and "boom" in r.reason
    assert box.calls() == [] and box.left() == []


def test_missing_db_is_reported(box):
    box.db.unlink()
    r = box.run()
    assert r.state == UNCHECKED and sandbox.READ_DB in r.reason and "沙箱外" in r.reason and box.calls() == []


@pytest.mark.parametrize("base", [{":minimal": "read"}, {":rot": "deny", ":minimal": "read"}, {":root": "read", ":minimal": "read"}],
                         ids=["漏掉", "写错名字", "写错取值"])
def test_wrong_root_rule_is_caught(box, monkeypatch, base):
    monkeypatch.setattr(sandbox, "BASE", base)
    r = box.run()
    assert r.state == UNCHECKED and sandbox.DECOY in r.reason and len(box.calls()) == 1 and not box.formal()


@pytest.mark.parametrize("probe", ["", "print('{}')", "print('[]')", "print('not json')", "raise SystemExit(3)"])
def test_probe_without_result_is_not_a_pass(box, probe):
    box.set(probe=probe)
    r = box.run()
    assert r.state == UNCHECKED and "没有给出结果" in r.reason and not box.formal()


def test_probe_timeout(box, monkeypatch):
    monkeypatch.setattr(sandbox, "CHECK_SEC", 3.0)
    box.set(probe="import time; time.sleep(60)")
    r = box.run()
    assert r.state == UNCHECKED and "没有完成" in r.reason and not box.formal() and box.left() == []


@pytest.mark.parametrize("place", ["task", "main"])
def test_leaves_nothing_in_workspace(box, place):
    cwd = box.cwd if place == "task" else box.main
    look = lambda: {str(p): (s := p.lstat()).st_mtime_ns and (s.st_mtime_ns, s.st_size) for p in (*cwd.rglob("*"), *box.main.rglob("*"))}  # noqa: E731
    before = look()
    assert box.run("import os; assert os.listdir(os.environ['TEMP']) == os.listdir(os.environ['HOME']) == []", cwd=cwd).code == 0
    assert look() == before and box.left() == []


# ---------- 结果 ----------

@pytest.mark.parametrize("stage", ["probe", "command"])
@pytest.mark.parametrize("told", [
    pytest.param([1000005, "", "boom"], marks=pytest.mark.skipif(not WINDOWS, reason="退出码超过 255")), [1, "", "Error: boom"]])
def test_sandbox_not_started(box, stage, told):
    box.set(refuse={stage: told})
    r = box.run("open('ran', 'w')")
    assert r.state == UNSTARTED and r.code is None and "沙箱没有启动" in r.reason and "boom" in r.reason
    assert not (box.cwd / "ran").exists() and len(box.formal()) == (stage == "command") and box.left() == []


@pytest.mark.parametrize("told", [[1, "x", "Error: boom"], [1, "", "boom"], [2, "", "Error: boom"]])
def test_other_failures_belong_to_the_command(box, told):
    box.set(refuse={"command": told})
    r = box.run()
    assert (r.state, r.code, r.out.decode(), r.err.decode()) == (DONE, *told)


def test_codex_missing(real, monkeypatch):
    locate = agents.locate
    monkeypatch.setattr(agents, "locate", lambda name, *a: (None, None) if name == "codex" else locate(name, *a))
    r = real.run()
    assert r.state == UNSTARTED and "找不到 codex" in r.reason and real.left() == []


@pytest.mark.parametrize("code", [0, 1, 5])
@pytest.mark.parametrize("encoding", ["utf-8", "gbk"])
def test_exit_code_and_output_unchanged(box, code, encoding):
    out, err = "通过 3 个\r\n".encode(encoding), "警告：中文\n".encode(encoding)
    r = box.run(f"import sys; sys.stdout.buffer.write({out!r}); sys.stderr.buffer.write({err!r}); sys.exit({code})")
    assert r == sandbox.Result(DONE, code, out, err)


# 子进程的环境里只有命令行给出的变量，连 PATH、SYSTEMROOT 也没有，所以 git 用绝对路径；缺哪个变量就直接报错
NESTED_GIT = ("import os, subprocess, sys; "
              "sys.exit(subprocess.run([sys.argv[1], 'status', '--porcelain'], env={k: os.environ[k] for k in sys.argv[2:]}).returncode)")
only_home = pytest.mark.parametrize("keep", [("HOME",), ("HOMEDRIVE", "HOMEPATH")], ids=["HOME", "HOMEDRIVE+HOMEPATH"])


@only_home
def test_nested_git(box, keep):
    """只有这几个变量时 git 本身能运行；沙箱会不会挡住由 test_real_nested_git 检查。"""
    r = box.run(NESTED_GIT, exe.git(), *keep)
    assert (r.state, r.code, r.err) == (DONE, 0, b""), r


# ---------- 超时、停止、清理 ----------

HANG = """import os, subprocess, sys, time
open(os.path.join(os.environ['TEMP'], 'big'), 'w').write('x')
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
print('started', flush=True)
with open('pids.tmp', 'w') as f: f.write(f'{os.getpid()} {child.pid}')
os.replace('pids.tmp', 'pids')
time.sleep(120)"""


@pytest.mark.host  # 靠 tasklist 判断进程已经结束，沙箱里它总是报错，会当成已经结束而误通过
def test_timeout_ends_tree_and_cleans(box):
    with pytest.raises(subprocess.TimeoutExpired) as e:
        box.run(HANG, timeout=5)
    assert e.value.problem is None and e.value.output.split() == [b"started"]
    pids = [int(p) for p in (box.cwd / "pids").read_text().split()]
    until(lambda: not any(map(alive, pids)))
    assert box.left() == []


@pytest.mark.host  # 靠 tasklist 判断进程已经结束，沙箱里它总是报错，会当成已经结束而误通过
def test_stop_ends_tree_and_cleans(box):
    calls, out = agents.Calls(threading.Lock()), []
    worker = threading.Thread(target=lambda: out.append(box.run(HANG, timeout=100, start=lambda make: calls.start("auto", make, 0))),
                              daemon=True)
    worker.start()
    until((box.cwd / "pids").exists, 60)
    with calls.lock:
        assert calls.cancel() is None
    worker.join(30)
    pids = [int(p) for p in (box.cwd / "pids").read_text().split()]
    until(lambda: not any(map(alive, pids)))
    assert out and out[0].state == DONE and out[0].code != 0 and box.left() == []


@pytest.mark.parametrize("nth", [1, 2, 3])
def test_stop_before_command_never_runs_it(box, nth):
    """停止发生在第几次启动之前：沙箱外自检、沙箱里自检、正式命令。"""
    calls, count = agents.Calls(threading.Lock()), []

    def start(make):
        count.append(1)
        if len(count) == nth:
            with calls.lock:
                calls.cancel()
        return calls.start("auto", make, 0)

    r = box.run(start=start)
    assert r.state == UNSTARTED and "已停止" in r.reason and len(count) == nth and not box.formal() and box.left() == []


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_cleanup_does_not_follow_links(box, tmp_path):
    (keep := tmp_path / "keep").mkdir()
    (keep / "file").write_text("x")
    link = "import _winapi; _winapi.CreateJunction(sys.argv[1], link)" if WINDOWS else "os.symlink(sys.argv[1], link)"
    r = box.run(f"import os, sys; link = os.path.join(os.environ['TEMP'], 'link'); {link}; "
                "p = os.path.join(os.environ['TEMP'], 'ro'); open(p, 'w').close(); os.chmod(p, 0o400)", str(keep))
    assert r.code == 0, r
    assert (keep / "file").read_text() == "x" and box.left() == []


@pytest.mark.parametrize("refuse", [{}, {"probe": [1, "", "Error: boom"]}], ids=["运行了", "没有启动"])
def test_existing_folder_with_same_name_is_kept(box, monkeypatch, refuse):
    """编号和已有的文件夹重名：换一个名字，已有的里面一个字不变，结束时只清理自己新建的。"""
    names = iter(["aaaaaaaa", "aaaaaaaa", "bbbbbbbb"])
    monkeypatch.setattr(sandbox, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(names) + "0" * 24)))
    (other := box.data / "sandbox" / "aaaaaaaa" / "tmp").mkdir(parents=True)
    (other / "file").write_text("别人的", encoding="utf-8")
    box.set(refuse=refuse)
    r = box.run()
    assert r.state == (UNSTARTED if refuse else DONE), r
    assert {Path(c["env"]["TEMP"]).parent.name for c in box.calls()} == {"bbbbbbbb"}
    assert (other / "file").read_text(encoding="utf-8") == "别人的"
    assert sorted(box.left()) == sorted(map(str, (other.parent, other, other / "file")))


def test_folder_that_cannot_be_made_is_reported(box):
    (box.data / "sandbox").write_text("不是目录", encoding="utf-8")
    r = box.run()
    assert r.state == UNSTARTED and "沙箱没有启动" in r.reason and box.calls() == []
    assert (box.data / "sandbox").read_text(encoding="utf-8") == "不是目录"


def test_code_budget():
    """行数预算见 CONFIRMED.md「沙箱隔离」：nexus/sandbox.py 不超过 240 行，单独计算。"""
    assert len((ROOT / "nexus" / "sandbox.py").read_text(encoding="utf-8").splitlines()) <= 240


# ---------- 真实沙箱：人在项目根目录运行 python -m pytest -m slow tests/test_sandbox.py ----------

needs_codex = pytest.mark.skipif(not WINDOWS or not shutil.which("codex"), reason="需要 Windows 和 codex")


@pytest.mark.slow
@needs_codex
@pytest.mark.parametrize("code", [0, 1, 5])
def test_real_exit_codes(real, code):
    r = real.run(f"import sys; sys.stdout.buffer.write('中文 输出'.encode()); sys.exit({code})")
    assert (r.state, r.code, r.out.decode("utf-8", "replace")) == (DONE, code, "中文 输出"), r
    assert real.left() == []


@pytest.mark.slow
@needs_codex
@pytest.mark.parametrize("place", ["task", "main"])
def test_real_access(real, place):
    """自检之外再看几处：主目录里的其他文件和任务库读不到，.venv 和 .git 只读；工作目录和 TEMP 能写。"""
    secret = real.tmp / "secret.txt"
    secret.write_text("x")
    cwd = real.cwd if place == "task" else real.main
    closed = [secret, real.db] + ([real.main / "app.py"] if place == "task" else [])
    code = """import json, os, sys
def ok(path, mode):
    try:
        open(path, mode).close()
        return True
    except OSError:
        return False
closed, readonly = json.loads(sys.argv[1]), json.loads(sys.argv[2])
print(json.dumps([[ok(p, 'rb') for p in closed], [ok(p, 'ab') for p in readonly],
                  [ok('new.txt', 'w'), ok(os.path.join(os.environ['TEMP'], 'new.txt'), 'w')]]))"""
    readonly = [real.main / ".venv" / "pyvenv.cfg", real.main / ".git" / "config"]
    r = real.run(code, json.dumps([str(p) for p in closed]), json.dumps([str(p) for p in readonly]), cwd=cwd)
    assert (r.state, r.code) == (DONE, 0), r
    assert json.loads(r.out) == [[False] * len(closed), [False] * 2, [True, True]] and (cwd / "new.txt").exists()


@pytest.mark.slow
@needs_codex
@only_home
def test_real_nested_git(real, keep):
    """沙箱里再启动一层、环境里只有这几个变量的子进程运行 git：不能去读真实用户目录的 .gitconfig。"""
    r = real.run(NESTED_GIT, exe.git(), *keep)
    assert (r.state, r.code) == (DONE, 0), r


@pytest.mark.slow
@needs_codex
def test_real_missing_root_rule_is_caught(real, monkeypatch):
    monkeypatch.setattr(sandbox, "BASE", {":minimal": "read"})
    r = real.run("open('ran', 'w')")
    assert r.state == UNCHECKED and sandbox.DECOY in r.reason and not (real.cwd / "ran").exists(), r


@pytest.mark.slow
@needs_codex
def test_real_timeout_ends_everything(real):
    """沙箱里的后代每 0.2 秒写一次文件：超时返回以后不再变化，说明整个进程树都结束了。"""
    beat = "import time\nfor _ in range(600):\n    open('beat', 'a').write('x')\n    time.sleep(0.2)"  # 没被结束也最多写 2 分钟
    with pytest.raises(subprocess.TimeoutExpired) as e:
        real.run("import subprocess, sys; subprocess.run([sys.executable, '-c', sys.argv[1]])", beat, timeout=15)
    size = (real.cwd / "beat").stat().st_size
    time.sleep(2)
    assert e.value.problem is None and size and (real.cwd / "beat").stat().st_size == size and real.left() == []
