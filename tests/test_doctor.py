"""T-126：环境检查 nexus/doctor.py。git 和三家 CLI 全部用 tests/fake_doctor_cli.py 代替，真实地启动进程。"""

import ast
import errno
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import doctor, exe
from nexus.chat import agents
from nexus.doctor import BAD, OK, UNKNOWN
from nexus.tools import launch

FAKE = Path(__file__).with_name("fake_doctor_cli.py")
EMAIL, TOKEN, ORG = "someone@example.com", "sk-ant-T126secretsecretsecret", "Example Org"
CLAUDE_HELP = "Usage: claude auth [options] [command]\n\nCommands:\n  login [options]   Sign in\n  status [options]  Show authentication status\n"
CODEX_HELP = "Manage login\n\nUsage: codex login [OPTIONS] [COMMAND]\n\nCommands:\n  status  Show login status\n  help    Print this message\n"
AGY_HELP = "Usage: agy [options] [command]\n\nCommands:\n  models   List models\n  update   Update agy\n\nOptions:\n  --add-dir <dir>  Add a directory\n"
AGY_HELP_AUTH = "Usage:\n  agy [command]\n\nAvailable Commands:\n  auth     Manage authentication\n  models   List models\n"  # 假设以后的版本有了
AGY_AUTH_HELP = "Usage:\n  agy auth [command]\n\nAvailable Commands:\n  login    Sign in\n  status   Show login status\n"
CLAUDE = lambda yes: json.dumps({"loggedIn": yes, "email": EMAIL, "orgName": ORG, "token": TOKEN}, indent=2)  # noqa: E731
TOP = "-C {install} rev-parse --show-toplevel"


@pytest.fixture
def pc(tmp_path, nexus_data, monkeypatch):
    """一台什么都装好了的「电脑」。plan 可以改；run() 运行 main()，返回退出码、{名称: (结果, 说明)} 和全部输出。"""
    home, install = tmp_path / "bin", tmp_path / "install"
    home.mkdir()
    (install / ".git").mkdir(parents=True)

    def program(name: str) -> str:
        path = home / (f"{name}.cmd" if os.name == "nt" else name)
        line = f'"{sys.executable}" -I "{FAKE}" "{home}" {name} '
        path.write_text(f"@{line}%*\n" if os.name == "nt" else f'#!/bin/sh\nexec {line}"$@"\n', encoding="mbcs" if os.name == "nt" else "utf-8")
        path.chmod(0o755)
        return str(path)

    paths = {name: program(name) for name in ("claude", "codex", "agy", "fakegit")}
    top = TOP.format(install=install)
    plan = {
        "fakegit": {"--version": [0, "git version 2.52.0.windows.1\n", ""], top: [0, install.as_posix() + "\n", ""]},
        "claude": {"--version": [0, "2.1.300 (Claude Code)\n", ""], "auth --help": [0, CLAUDE_HELP, ""], "auth status": [0, CLAUDE(True), ""]},
        "codex": {"--version": [0, "codex-cli 0.180.0\n", ""], "login --help": [0, CODEX_HELP, ""],
                  "login status": [0, "", f"Logged in using ChatGPT {EMAIL} {TOKEN}\n"]},
        "agy": {"--version": [0, "1.5.23\n", ""], "--help": [0, AGY_HELP, ""]},
    }
    with socket.create_server(("127.0.0.1", 0)) as s:
        free = s.getsockname()[1]
    monkeypatch.setenv(exe.NO_CWD, "")  # 登记原值，测试结束时还原
    monkeypatch.setenv("PATH", str(home))
    monkeypatch.setenv("NEXUS_WEB_PORT", str(free))
    monkeypatch.setattr(exe, "GIT", "fakegit")
    monkeypatch.setattr(doctor, "INSTALL", install)
    monkeypatch.setattr(doctor, "windows", lambda: (OK, "版本 10.0"))
    monkeypatch.setattr(doctor, "python", lambda: (OK, "版本 3.12"))

    def save():
        (home / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def run(capsys):
        save()
        code = doctor.main()
        out, err = capsys.readouterr()
        rows = {}
        for line in out.splitlines():
            if line.startswith("["):
                state, _, rest = line[1:].partition("] ")
                name, _, text = rest.partition("：")
                rows[name] = (state, text)
        assert not err and "Traceback" not in out and "Error:" not in out, out + err
        assert len(rows) == 13 and all(state == OK or "请" in text for state, text in rows.values()), out  # 没通过的都写了处理办法
        return code, rows, out

    def calls(name):
        log = home / f"{name}.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    return SimpleNamespace(home=home, install=install, plan=plan, paths=paths, port=free, top=top, save=save, run=run, calls=calls)


def tool(key: str) -> doctor.Tool:
    return next(t for t in doctor.TOOLS if t.key == key)


# ---------- 整体 ----------

def test_all_good(pc, capsys):
    code, rows, out = pc.run(capsys)
    assert code == 0 and "结论：可以用 RelayTern" in out
    states = {name: state for name, (state, _) in rows.items()}
    assert states.pop("Antigravity CLI 登录") == UNKNOWN and set(states.values()) == {OK}  # 假 agy 的 --help 里没有查询命令
    assert "2.1.300" in rows["Claude Code"][1] and "0.180.0" in rows["Codex CLI"][1] and "1.5.23" in rows["Antigravity CLI"][1]
    assert "3 家" in rows[doctor.PAIR][1] and "登录状态无法确认" in rows[doctor.PAIR][1]
    # 只运行这几条命令：都不调用模型，也不改配置
    assert pc.calls("claude") == ["--version", "auth --help", "auth status"]
    assert pc.calls("codex") == ["--version", "login --help", "login status"]
    assert pc.calls("agy") == ["--version", "--help"] and pc.calls("fakegit") == ["--version", pc.top]


def test_no_account_email_or_token_in_output(pc, capsys, monkeypatch):
    """程序的输出里到处是邮箱和令牌，正常、失败、认不出三种情况都不显示；路径里的用户目录也换掉。"""
    leak = f"{EMAIL} {TOKEN} {ORG}"
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(pc.home.parent))
    for plan in ({}, {"claude": {"--version": [1, leak, leak]}, "codex": {"--version": [0, leak, leak]}, "fakegit": {"--version": [1, leak, leak]}},
                 {"claude": {**pc.plan["claude"], "auth status": [3, leak, leak]}, "codex": {**pc.plan["codex"], "login status": [1, leak, leak]}},
                 {"fakegit": {**pc.plan["fakegit"], pc.top: [0, TOKEN, ""]}, "agy": {**pc.plan["agy"], "--help": [0, leak, leak]}},
                 {"fakegit": {**pc.plan["fakegit"], pc.top: [0, f"C:/{leak}\n", leak]}, "agy": {**pc.plan["agy"], "--help": [1, leak, leak]}},
                 {"fakegit": {**pc.plan["fakegit"], pc.top: [128, leak, leak]}}):
        pc.plan.update(plan)
        _, _, out = pc.run(capsys)
        assert not [x for x in (EMAIL, "someone", TOKEN, ORG, str(pc.home.parent)) if x.lower() in out.lower()], out
        assert "%USERPROFILE%" in out


def test_shown_hides_account_names(monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: "C:\\Users\\wang")
    assert doctor.shown("位置 c:/users/WANG/bin/x.exe") == "位置 %USERPROFILE%/bin/x.exe"
    assert doctor.shown("C:\\Users\\wangwu\\x 和 C:\\Users\\WANGWU~1\\y") == "C:\\Users\\***\\x 和 C:\\Users\\***\\y"
    assert doctor.shown("C:\\Users\\Public\\x，D:\\apps\\y") == "C:\\Users\\Public\\x，D:\\apps\\y"
    assert doctor.shown(f"联系 {EMAIL}。") == "联系 ***。"


def test_one_tool_broken_others_still_checked(pc, capsys, monkeypatch):
    """找不到、超时、退出码不为 0 同时出现：其他项照常检查。"""
    monkeypatch.setattr(doctor, "TIMEOUT", 8)
    Path(pc.paths["agy"]).unlink()
    pc.plan["codex"]["--version"] = "slow"
    pc.plan["fakegit"][pc.top] = [128, "", "fatal: detected dubious ownership"]
    code, rows, out = pc.run(capsys)
    assert code == 1 and rows["Claude Code"][0] == rows["Claude Code 登录"][0] == rows[doctor.GIT][0] == rows[doctor.PORT][0] == OK
    assert rows["Antigravity CLI"][0] == BAD and "找不到 agy" in rows["Antigravity CLI"][1]
    assert rows["Codex CLI"][0] == UNKNOWN and "超过 8 秒" in rows["Codex CLI"][1] and rows["Codex CLI 登录"][0] == UNKNOWN
    assert rows["安装目录"][0] == BAD and "fatal" not in out
    assert rows[doctor.PAIR][0] == UNKNOWN and "两家" in rows[doctor.PAIR][1]  # 超时的那家可能能用，但没有确认
    assert "原因见上面这几项：安装目录、跨厂商评审" in out


def test_unexpected_error_only_affects_its_own_item(pc, capsys, monkeypatch):
    def broken(*args):
        raise ValueError(f"private {EMAIL}")
    monkeypatch.setattr(doctor, "data_dir", broken)
    code, rows, out = pc.run(capsys)
    assert code == 0 and rows[doctor.DATA][0] == UNKNOWN and "private" not in out and "另外请看一下这几项：数据目录" in out


# ---------- 退出码 ----------

@pytest.mark.parametrize("missing, code", [(["agy"], 0), (["claude", "agy"], 1), (["claude", "codex", "agy"], 1)])
def test_needs_two_vendors(pc, capsys, missing, code):
    for name in missing:
        Path(pc.paths[name]).unlink()
    got, rows, out = pc.run(capsys)
    assert got == code and rows[doctor.PAIR][0] == (BAD if code else OK)
    assert not code or ("至少要两家" in rows[doctor.PAIR][1] and "现在还不能用 RelayTern" in out)


def test_tool_without_login_is_not_usable(pc, capsys):
    Path(pc.paths["agy"]).unlink()
    pc.plan["claude"]["auth status"] = [1, CLAUDE(False), ""]
    code, rows, _ = pc.run(capsys)
    assert code == 1 and rows["Claude Code 登录"][0] == BAD and "1 家（Codex CLI）" in rows[doctor.PAIR][1]


def test_exit_code_without_git(pc, capsys):
    Path(pc.paths["fakegit"]).unlink()
    code, rows, out = pc.run(capsys)
    assert code == 1 and rows[doctor.GIT][0] == BAD and "安装 Git for Windows" in rows[doctor.GIT][1]
    assert rows["安装目录"][0] == UNKNOWN and rows["Claude Code"][0] == OK and "Git 命令、安装目录" in out


def test_exit_code_for_zip_download(pc, capsys):
    (pc.install / ".git").rmdir()
    code, rows, _ = pc.run(capsys)
    assert code == 1 and rows["安装目录"][0] == BAD and "ZIP" in rows["安装目录"][1] and "git clone" in rows["安装目录"][1]


# ---------- 每一项的三种结果 ----------

def test_windows():
    make = lambda major: lambda: SimpleNamespace(major=major, minor=0, build=26300)  # noqa: E731
    check = REAL_WINDOWS
    assert check("nt", make(10)) == (OK, "版本 10.0.26300")
    assert check("posix", None)[0] == BAD and check("nt", make(6))[0] == BAD
    assert doctor.checked("Windows", check, "nt", None)[1] == UNKNOWN


def test_python(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "INSTALL", tmp_path)
    check, venv = REAL_PYTHON, str(tmp_path / ".venv")
    assert check((3, 12, 0), venv) == (OK, "版本 3.12.0") and check((3, 14, 1), venv)[0] == OK
    assert check((3, 11, 9), venv)[0] == BAD and "3.12" in check((3, 11, 9), venv)[1]
    state, text = check((3, 13, 0), str(tmp_path / "other"))
    assert state == UNKNOWN and ".venv" in text


def test_git(pc, monkeypatch):
    def answer(value):
        pc.plan["fakegit"]["--version"] = value
        pc.save()
        return doctor.git()
    assert answer([0, "git version 2.52.0.windows.1", ""])[0] == OK
    state, text = answer([3, "", "boom"])
    assert state == BAD and "退出码 3" in text and "boom" not in text
    assert answer([0, "hello", ""])[0] == UNKNOWN
    broken = pc.home / "broken.exe"
    broken.write_bytes(b"not a program")
    broken.chmod(0o755)
    monkeypatch.setattr(exe, "GIT", "broken.exe")
    assert doctor.git()[0] == BAD and "启动不了" in doctor.git()[1]


BROKEN = """
import ctypes, sys, time
ctypes.windll.kernel32.SetErrorMode(0)
from nexus import doctor, exe
exe.GIT, start = "broken.exe", time.monotonic()
state, text = doctor.git()
print(ascii([state, "启动不了" in text, time.monotonic() - start, ctypes.windll.kernel32.GetErrorMode()]))
"""


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 会弹窗口")
def test_broken_program_does_not_pop_up(tmp_path):
    """从后台启动时错误模式是 0：没有关掉弹窗的话，启动内容无效的程序会弹窗口，一直不返回，TIMEOUT 也管不到。"""
    (tmp_path / "broken.exe").write_bytes(b"not a program")
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", BROKEN], cwd=FAKE.parents[1], env=os.environ | {"PATH": str(tmp_path)},
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)  # 卡住时由它结束子进程，窗口随之消失
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    state, reason, seconds, mode = ast.literal_eval(p.stdout.decode())
    assert state == BAD and reason and seconds < 10 and mode & exe.NO_POPUP == exe.NO_POPUP


def test_repository(pc):
    def answer(value):
        pc.plan["fakegit"][pc.top] = value
        pc.save()
        return doctor.checked("安装目录", doctor.repository)[1:]
    assert answer([0, pc.install.as_posix() + "\n", ""])[0] == OK
    state, text = answer([0, pc.home.as_posix() + "\n", ""])
    assert state == BAD and "不是仓库根目录" in text and "请" in text and pc.home.as_posix() not in text.replace("\\", "/")
    state, text = answer([0, TOKEN, ""])  # Git 返回的内容不管是什么，都不显示
    assert state == BAD and "不是仓库根目录" in text and TOKEN not in text
    assert answer([128, "", "fatal"])[0] == BAD
    assert answer([0, "", ""])[0] == UNKNOWN


def test_data_dir(tmp_path, monkeypatch):
    def answer(value):
        monkeypatch.setenv("NEXUS_DATA_DIR", str(value))
        return doctor.checked("数据目录", doctor.data_dir)[1:]
    assert answer(tmp_path / "data")[0] == OK and not (tmp_path / "data").exists()  # 只检查，不建目录
    for bad in (tmp_path / "my data", tmp_path / "数据", "relative"):
        state, text = answer(bad)
        assert state == BAD and "NEXUS_DATA_DIR" in text, bad
    monkeypatch.setattr(doctor, "INSTALL", tmp_path / "安装" / "Nexus")
    assert answer("")[0] == BAD  # 没设时是安装目录旁边的 NexusData
    monkeypatch.setattr(Path, "resolve", lambda *a, **kw: (_ for _ in ()).throw(OSError("loop")))
    assert answer("C:/data" if os.name == "nt" else "/data")[0] == UNKNOWN


def test_port(pc, monkeypatch):
    assert doctor.port() == (OK, f"{pc.port} 空闲")
    with socket.create_server(("127.0.0.1", 0)) as server:
        taken = server.getsockname()[1]
        monkeypatch.setenv("NEXUS_WEB_PORT", str(taken))
        monkeypatch.setattr(launch, "answers", lambda project, port: False)
        state, text = doctor.port()
        assert state == BAD and f"{taken} 被别的程序占用" in text
        monkeypatch.setattr(launch, "answers", lambda project, port: (project, port) == (pc.install, taken))
        assert doctor.port()[0] == OK and "正在使用" in doctor.port()[1]
    monkeypatch.setattr(launch, "answers", lambda project, port: False)

    def refuse(address):
        assert address == ("127.0.0.1", 8765)
        raise OSError(errno.EINVAL, "private")
    monkeypatch.setattr(socket, "create_server", refuse)
    monkeypatch.delenv("NEXUS_WEB_PORT")
    state, text = doctor.port()
    assert state == UNKNOWN and "8765" in text and "private" not in text
    for bad in ("abc", "0", "70000", "-1"):
        monkeypatch.setenv("NEXUS_WEB_PORT", bad)
        assert doctor.port()[0] == BAD


@pytest.mark.parametrize("key", ["claude", "codex", "agy"])
def test_installed(pc, monkeypatch, key):
    def answer(value):
        pc.plan[key]["--version"] = value
        pc.save()
        return doctor.installed(tool(key))
    state, text = answer([0, "x 1.2.3 y", ""])
    assert state == OK and text == f"版本 1.2.3，位置 {agents.locate(key)[0]}"
    assert answer([7, "", ""])[0] == BAD and answer([0, "unknown", ""])[0] == UNKNOWN
    monkeypatch.setattr(exe, "INSTALL", pc.home)  # 安装目录里的同名程序不可信
    assert doctor.installed(tool(key))[0] == BAD and pc.calls(key) == ["--version"] * 3
    monkeypatch.setenv("PATH", "")
    assert doctor.installed(tool(key))[0] == BAD


@pytest.mark.parametrize("key, status, yes, no", [
    ("claude", "auth status", [0, CLAUDE(True), ""], [1, CLAUDE(False), ""]),
    ("codex", "login status", [0, "", "Logged in using ChatGPT\n"], [1, "", "Not logged in\n"])])
def test_logged_in(pc, key, status, yes, no):
    group = status.split()[0]

    def answer(value, args=status):
        pc.plan[key][args] = value
        pc.save()
        return doctor.logged_in(tool(key))
    assert answer(yes) == (OK, "已登录")
    state, text = answer(no)
    assert state == BAD and tool(key).login in text
    for odd in ([1, yes[1], yes[2]], [0, "", ""], [2, "", "boom"]):  # 说已登录但退出码不对、没有输出、出错
        state, text = answer(odd)
        assert state == UNKNOWN and tool(key).login in text and "boom" not in text
    # --help 里没有这个命令：不运行它（旧版本可能把参数当成提示词，去调用模型）
    before = pc.calls(key).count(status)
    for old in ([0, f"Usage: {key} [options] [command] [prompt]\n\nCommands:\n  status  x\n", ""],
                [0, f"Usage: {key} {group} [options]\n", ""], [2, "", "unknown command"]):
        state, text = answer(old, f"{group} --help")
        assert state == UNKNOWN and tool(key).login in text
    assert pc.calls(key).count(status) == before


def test_login_timeout_tells_how_to_log_in(pc, monkeypatch):
    monkeypatch.setattr(doctor, "run", lambda argv: (0, "1.0") if "--version" in argv else (_ for _ in ()).throw(
        doctor.subprocess.TimeoutExpired(argv, 60)))
    first, second = doctor.both(tool("codex"))
    assert first[1] == OK and second[1] == UNKNOWN and "超过" in second[2] and "codex login" in second[2]


def agy_login(pc, **plan):
    """按 plan（下划线代表空格，help 代表 --help）回答，返回（结果，说明，这次运行过的命令）。"""
    before = len(pc.calls("agy"))
    pc.plan["agy"] = {key.replace("_", " ").replace("help", "--help"): value for key, value in plan.items()}
    pc.save()
    return *doctor.logged_in(tool("agy")), pc.calls("agy")[before:]


@pytest.mark.parametrize("top", [
    [0, AGY_HELP, ""], [2, AGY_HELP_AUTH, ""], [0, "", ""],
    [0, "Usage: agy [prompt]\n\n  auth  is described elsewhere\n", ""],  # 不在命令清单里
    [0, "Commands:\n  authors  List authors\n  models   Run auth status first\n", ""]])
def test_agy_without_login_query_in_help(pc, top):
    """--help 没有列出查询命令，或者没法确认：只运行 --help，不试别的命令。"""
    state, text, calls = agy_login(pc, help=top)
    assert state == UNKNOWN and "终端登录：agy" in text and calls == ["--help"]


@pytest.mark.parametrize("group_help", [
    [0, "Usage:\n  agy auth [command]\n\nAvailable Commands:\n  login    Sign in\n", ""],  # 没有 status
    [0, "Usage:\n  agy auth [command]\n\nAvailable Commands:\n  status   Set the status line\n", ""],  # 说明不是查看登录状态
    [0, AGY_HELP_AUTH + "  status   Show login status\n", ""],  # 显示的是总的帮助，不是 auth 的
    [1, AGY_AUTH_HELP, ""]])
def test_agy_group_help_does_not_confirm_query(pc, group_help):
    state, text, calls = agy_login(pc, help=[0, AGY_HELP_AUTH, ""], auth_help=group_help)
    assert state == UNKNOWN and "终端登录：agy" in text and calls == ["--help", "auth --help"]


@pytest.mark.parametrize("answer, state", [
    ([0, f"Logged in as {EMAIL}\n", ""], OK), ([0, "", "You are signed in\r\n"], OK),
    ([1, "", "Not logged in\n"], BAD), ([0, "You are not signed in.\n", ""], BAD),
    ([1, "Logged in\n", ""], UNKNOWN), ([0, "Logged in: false\n", ""], UNKNOWN), ([0, f"{TOKEN}\n", ""], UNKNOWN)])
def test_agy_login_query_confirmed_by_help(pc, answer, state):
    crlf = AGY_HELP_AUTH.replace("\n", "\r\n")
    got, text, calls = agy_login(pc, help=[0, crlf, ""], auth_help=[0, AGY_AUTH_HELP, ""], auth_status=answer)
    assert got == state and calls == ["--help", "auth --help", "auth status"]
    assert (state == OK or "终端登录：agy" in text) and EMAIL not in text and TOKEN not in text


def test_agy_query_in_second_listed_group(pc):
    """login 和 auth 都列出时，逐个看帮助，用确认了的那个。"""
    both = "Usage: agy [command]\n\nCommands:\n  login   Sign in\n  auth    Manage authentication\n"
    got, _, calls = agy_login(pc, help=[0, both, ""], login_help=[0, "Usage: agy login [options]\n", ""],
                              auth_help=[0, AGY_AUTH_HELP, ""], auth_status=[0, "Logged in\n", ""])
    assert got == OK and calls == ["--help", "login --help", "auth --help", "auth status"]


def test_pair():
    row = lambda name, a, b: [(name, a, ""), (f"{name} 登录", b, "")]  # noqa: E731
    good, out, slow, gone = row("甲", OK, OK), row("乙", OK, BAD), row("丙", UNKNOWN, UNKNOWN), row("丁", BAD, UNKNOWN)
    assert doctor.pair([good, row("戊", OK, UNKNOWN), gone])[0] == OK
    assert doctor.pair([good, out, gone])[0] == BAD and doctor.pair([out, slow, gone])[0] == BAD
    assert doctor.pair([good, slow, gone])[0] == UNKNOWN


def test_code_budget():
    """行数预算见 CONFIRMED.md「安装和首次使用向导」（2026-12-29）：nexus/doctor.py 不超过 230 行，单独计算。"""
    assert len(Path(doctor.__file__).read_text(encoding="utf-8").splitlines()) <= 230


REAL_WINDOWS, REAL_PYTHON = doctor.windows, doctor.python
