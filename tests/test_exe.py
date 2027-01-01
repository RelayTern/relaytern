"""T-092：git 只用 nexus.exe 解析出的绝对路径启动；项目、当前目录、安装目录里的假 git 都不会被运行。"""

import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import commit, config, exe, mcp_server, projects, push, setup, web, worktree
from nexus.chat import agents, routes
from nexus.chat.files import Data
from nexus.db import NexusError
from nexus.diff import ReviewGit
from nexus.gitops import Git
from nexus.tools import attach

from .conftest import board, run_tree

SOURCE = Path(exe.__file__).parent


@pytest.fixture(autouse=True)
def git_found_once() -> None:
    """这里测的就是查找本身：每次都真的查，不用 conftest.py 里同名的那个（T-116）。"""


def fake_git(folder: Path) -> Path:
    """一个假 git：内容不是有效的程序，真的被启动也只会报错。"""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / exe.GIT
    path.write_bytes(b"not a program")
    path.chmod(0o755)
    return path


def set_path(monkeypatch, *dirs) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, dirs)))


@pytest.fixture
def places(repo, tmp_path, monkeypatch) -> SimpleNamespace:
    """项目、项目子目录、当前目录、当前目录下的 rel/、安装目录里各有一个假 git；real 是真 git 所在的目录。
    started 记录所有真正启动过的程序。"""
    real = Path(exe.git(repo)).parent
    p = SimpleNamespace(project=repo, sub=repo / "tools", here=tmp_path / "here", install=tmp_path / "install",
                        data=tmp_path / "data", real=real, started=[])
    for d in (p.project, p.sub, p.here, p.here / "rel", p.install):
        fake_git(d)
    monkeypatch.chdir(p.here)
    monkeypatch.delenv(exe.NO_CWD, raising=False)  # 只验证第一道防线：Windows 默认会先搜当前目录
    monkeypatch.setattr(exe, "INSTALL", p.install)
    popen = subprocess.Popen

    class Spy(popen):
        def __init__(self, args, *rest, **kw):
            p.started.append(args[0] if isinstance(args, (list, tuple)) else args)
            super().__init__(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    return p


def run_push(p, monkeypatch):
    """只执行 _push 里真正推送的那一步：前置检查换成已通过的结果。没有这个远程，真 git 会报错。"""
    ready = dict(problems=[], target="t", visibility="private", remote="nowhere", remote_url="u", branch="b", upstream="b", ahead=1)
    monkeypatch.setattr(push, "_preview", lambda git: ready)
    monkeypatch.setattr(push, "_try", lambda git, *args: "u")
    push._push(Git(p.project), True, True, "t")


def run_prepare(p, monkeypatch):
    chat = SimpleNamespace(data=SimpleNamespace(general=p.data), project=p.project, home=p.install)
    routes.Chat._prepare(chat, "group")


ENTRIES = {  # 每个启动 git 的地方
    "gitops": lambda p, m: Git(p.project).head(),
    "diff": lambda p, m: ReviewGit(p.project)._run("status"),
    "commit": lambda p, m: commit._git(Git(p.project), ["add", "--", "app.py"], 30),
    "push": run_push,
    "projects": lambda p, m: projects._git(p.project, "status"),
    "chat": run_prepare,
    "attach": lambda p, m: attach.attach(p.project, 8766),
    "setup": lambda p, m: setup._blocked(Git(p.project), ["app.py"], []),
    "worktree": lambda p, m: worktree.create_check(Git(p.project)),
}


# ---------- 查找规则 ----------

def test_git_only_from_listed_dirs(places, monkeypatch):
    p = places
    set_path(monkeypatch, "", ".", " . ", "./", p.real)  # 空项和点号跳过，只选明确列出的目录
    assert Path(exe.git(p.project)) == p.real / exe.GIT
    set_path(monkeypatch, "", ".", " . ", "./")
    with pytest.raises(NexusError, match="找不到 git"):
        exe.git(p.project)
    for d, reason in ((p.project, f"位于 {p.project} 之下"), (p.sub, f"位于 {p.project} 之下"), (p.install, f"位于 {p.install} 之下"),
                      (p.here, "看板进程的当前目录"), ("rel", "相对路径")):
        set_path(monkeypatch, d, p.real)  # 排在真 git 前面：报错，不改用后面的
        with pytest.raises(NexusError, match=re.escape(reason)) as e:
            exe.git(p.project)
        assert "没有运行 git" in str(e.value), d
    assert not p.started


@pytest.mark.skipif(os.name != "nt", reason="批处理脚本只在 Windows 上有")
def test_git_batch_file_not_used(tmp_path, monkeypatch):
    for ext in ("cmd", "bat"):
        (tmp_path / f"git.{ext}").write_text("@echo off\n", encoding="utf-8")
    set_path(monkeypatch, tmp_path)
    with pytest.raises(NexusError, match="找不到 git"):
        exe.git()


# ---------- 每个启动 git 的地方 ----------

@pytest.mark.parametrize("entry", ENTRIES)
def test_fake_git_never_started(places, monkeypatch, entry):
    p = places
    for d in (p.project, p.sub, p.install, p.here, "rel"):
        set_path(monkeypatch, d, p.real)
        with pytest.raises(NexusError, match="没有运行 git"):
            ENTRIES[entry](p, monkeypatch)
    set_path(monkeypatch, "", ".")
    with pytest.raises(NexusError, match="找不到 git"):
        ENTRIES[entry](p, monkeypatch)
    assert not p.started


@pytest.mark.parametrize("entry", ENTRIES)
def test_real_git_started_by_absolute_path(places, monkeypatch, entry):
    p = places
    set_path(monkeypatch, "", ".", p.real)  # 当前目录和项目里都有假 git
    try:
        ENTRIES[entry](p, monkeypatch)
    except NexusError as e:
        assert entry == "push" and "nowhere" in str(e)  # 真 git 报告没有这个远程
    assert p.started and {Path(a) for a in p.started} == {p.real / exe.GIT}


# ---------- git 不在 PATH 时的提示 ----------

def test_board_without_git(repo, dbp, tmp_path, monkeypatch):
    cfg = config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    set_path(monkeypatch, tmp_path / "empty")
    with board(web.create_app(cfg)) as client:  # 接口里没处理的异常会直接抛出，测试失败
        client.post("/api/tasks", json={"title": "任务", "spec": "规格"})
        assert client.get("/api/state").status_code == 200
        status = client.get("/api/push/status").json()
        assert "找不到 git" in status["problem"] and "detached" not in status["problem"]
        for url in ("/api/push/preview", "/api/git/overview", "/api/security/overview", "/api/security/confirmed"):
            r = client.get(url)
            assert r.status_code == 200 and any("找不到 git" in x for x in r.json()["problems"]), (url, r.text)
        r = client.get("/api/tasks/1")  # 任务详情照常显示，只有交接包生成不了
        assert r.status_code == 200 and r.json()["task"]["title"] == "任务" and "找不到 git" in r.text
        r = client.get("/api/git/log")
        assert r.status_code == 400 and "找不到 git" in r.json()["error"]
        r =client.post("/api/push", json={"confirmed": True, "public_ok": True, "target": "x"})
        assert r.status_code == 400 and "找不到 git" in r.json()["error"] and "没有执行推送" in r.json()["error"]


def test_general_group_without_git(repo, tmp_path, monkeypatch):
    chat = routes.Chat(repo, Data(tmp_path / "data", repo, repo), home=repo)
    set_path(monkeypatch, tmp_path / "empty")
    try:
        with pytest.raises(NexusError, match="找不到 git"):
            chat.create("讨论", "general")
        assert not chat.data.groups()
    finally:
        chat.shutdown()


def test_attach_command_without_git(repo, tmp_path, monkeypatch, capsys):
    set_path(monkeypatch, tmp_path / "empty")
    with pytest.raises(SystemExit) as e:
        attach.main([str(repo)])
    assert e.value.code == 1 and "找不到 git" in capsys.readouterr().err
    assert not (repo / ".mcp.json").exists()


# ---------- 第二道防线 ----------

@pytest.mark.parametrize("main", [lambda: web.main([]), mcp_server.main], ids=["web", "mcp"])
def test_startup_disables_current_dir_search(monkeypatch, main):
    def stop(**kw):
        raise config.ConfigError("测试到此为止")

    monkeypatch.setenv(exe.NO_CWD, "")  # 先登记原值，测试结束时还原
    monkeypatch.setattr(config, "load", stop)
    with pytest.raises(SystemExit):
        main()
    assert os.environ[exe.NO_CWD] == "1"
    for chat in (True, False):  # 群聊和自动流转调起的 CLI
        env = {k.upper(): v for k, v in agents.child_env(chat).items()}
        assert env[exe.NO_CWD.upper()] == "1"


@pytest.mark.skipif(os.name != "nt", reason="错误模式只在 Windows 上有")
def test_prepare_children_keeps_mode_and_is_inherited():
    """在子进程里试，不改测试进程自己的错误模式：原来的位保留，再下一级的程序继承。"""
    show = "import ctypes, os; print(ctypes.windll.kernel32.GetErrorMode(), os.environ[%r])" % exe.NO_CWD
    code = ("import ctypes, subprocess, sys; ctypes.windll.kernel32.SetErrorMode(4); from nexus import exe; exe.prepare_children(); "
            f"subprocess.run([sys.executable, '-c', {show!r}], check=True)")
    p = run_tree([sys.executable, "-c", code], 30, cwd=SOURCE.parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p.returncode == 0 and p.stdout.split() == [str(4 | exe.NO_POPUP).encode(), b"1"], p.stderr.decode("utf-8", "replace")


STARTED = """
import ctypes, subprocess, sys
mode = ctypes.windll.kernel32.GetErrorMode
ctypes.windll.kernel32.SetErrorMode(0)
from nexus import config, mcp_server, web
def stop(**kw):
    print(mode())
    try:
        subprocess.run([sys.argv[1]])
    except OSError:
        print("error")
    raise config.ConfigError("测试到此为止")
config.load = stop
print(mode(), flush=True)
"""


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 会弹窗口")
@pytest.mark.parametrize("main", ["web.main([])", "mcp_server.main()"], ids=["web", "mcp"])
def test_startup_turns_popups_off(tmp_path, main):
    """从后台启动时错误模式是 0。启动以后已经关掉弹窗：调起内容无效的程序直接报错，不会弹窗口卡到超时。"""
    (broken := tmp_path / "broken.exe").write_bytes(b"not a program")
    p = run_tree([sys.executable, "-X", "utf8", "-c", STARTED + main, str(broken)], 30, cwd=SOURCE.parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p.returncode == 2 and p.stdout.split() == [b"0", str(exe.NO_POPUP).encode(), b"error"], p.stderr.decode("utf-8", "replace")


# ---------- 源码扫描 ----------

NAME = re.compile(r"(?:.*[\\/])?git(?:\.\w+)?", re.I | re.S)  # 整个字符串就是 git 程序名
COMMAND = re.compile(r"\s*git(?:\.\w+)?\s", re.I)  # 整条命令写成一个字符串
CALLS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "system", "popen", "split",
         "create_subprocess_exec", "create_subprocess_shell"}


def bare_git(source: str) -> list[int]:
    """直接用 git 这个名字启动程序的行号：任何等于 git / git.exe 的字符串，以及传给启动函数（或拆成参数）的 "git …" 命令。"""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and NAME.fullmatch(node.value):
            found.append(node.lineno)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in CALLS:
            for text in [*node.args[:1], getattr(node.func, "value", None)]:
                if isinstance(text, ast.JoinedStr) and text.values:
                    text = text.values[0]
                if isinstance(text, ast.Constant) and isinstance(text.value, str) and COMMAND.match(text.value):
                    found.append(node.lineno)
    return found


def test_scan_finds_bare_git():
    for bad in ('subprocess.run(["git", "status"])', 'Popen(("git.exe", "log"))', 'os.system("git status")', 'argv = ["GIT"]',
                'run(f"git add {x}", shell=True)', '"git status".split()', 'shlex.split("git status")', 'which("git")'):
        assert bare_git(bad) == [1], bad
    for good in ('subprocess.run([exe.git(p), "status"])', 'raise NexusError("git push 超时")', 'x = p / ".git"'):
        assert not bare_git(good), good


def test_no_bare_git_in_source():
    files = [f for f in SOURCE.rglob("*.py") if f != SOURCE / "exe.py"]
    assert len(files) > 30
    assert not {str(f.relative_to(SOURCE)): lines for f in files if (lines := bare_git(f.read_text(encoding="utf-8")))}
    assert "subprocess" not in (SOURCE / "exe.py").read_text(encoding="utf-8")  # 只负责查找，不启动程序
