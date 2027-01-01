"""T-145：install.bat。git、py、python 用 tests/fake_installer.py 代替；.venv 是真的，里面的 pip 和 nexus.doctor 是假模块，不联网。"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import ROOT, run_tree

FAKE, BAT, TEXTS = Path(__file__).with_name("fake_installer.py"), ROOT / "install.bat", ROOT / "templates" / "install"
ENGLISH = TEXTS.with_name("install-en")  # T-152
windows = pytest.mark.skipif(os.name != "nt", reason="install.bat 只在 Windows 上运行")
FRESH = ["git --version", "py -c", "py -3 --version", "py -3 -m venv .venv"]
PIP, DOCTOR = "pip install --disable-pip-version-check -e .", "doctor"
MODULE = """import json, sys
from pathlib import Path
home = Path({home!r})
if __name__ == "__main__":
    with open(home / "calls.log", "a", encoding="utf-8") as f:
        f.write(" ".join([{name!r}, *sys.argv[1:]]) + "\\n")
    sys.exit(json.loads((home / "plan.json").read_text(encoding="utf-8"))[{name!r}])
"""
OLD_VENV = "import sys\nif sys.prefix != sys.base_prefix and 'install' in sys.prefix:\n    sys.version_info = (3, 11, 9)\n"


@pytest.fixture
def pc(tmp_path):
    """一台只有 Git 和新版 Python 的「电脑」，和刚下载好的安装目录。plan 可以改；run() 双击 install.bat，返回退出码和窗口里的文字。"""
    home, install, modules = tmp_path / "bin", tmp_path / "my 安装 install", tmp_path / "modules"
    for folder in (home, install, modules / "nexus"):
        folder.mkdir(parents=True)
    shutil.copy(BAT, install)
    for texts in (TEXTS, ENGLISH):
        shutil.copytree(texts, install / "templates" / texts.name)
    (install / "start-nexus.bat").write_bytes(b"@echo started> started\r\n")
    (modules / "pip.py").write_text(MODULE.format(home=str(home), name="pip"), encoding="utf-8")
    (modules / "nexus" / "__init__.py").touch()
    (modules / "nexus" / "doctor.py").write_text(MODULE.format(home=str(home), name="doctor"), encoding="utf-8")

    def program(name: str, folder: Path = home) -> None:
        (folder / f"{name}.cmd").write_text(f'@"{sys.executable}" -I "{FAKE}" "{home}" {name} %*\n', encoding="mbcs")
    for name in ("git", "py", "python"):
        program(name)
    plan = {"git": 0, "py": [3, 13, 1], "python": [3, 13, 1], "venv": 0, "pip": 0, "doctor": 0}

    def run(answer: bytes = b"", **more: str) -> tuple[int, str]:
        (home / "calls.log").unlink(missing_ok=True)
        (home / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        system = Path(os.environ["SYSTEMROOT"]) / "System32"  # 里面没有 git 和 python
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "PY_", "PYLAUNCHER"))}
        env |= {"PATH": f"{home};{system}", "PATHEXT": ".COM;.EXE;.BAT;.CMD", "PYTHONPATH": str(modules)}
        env.pop("NoDefaultCurrentDirectoryInExePath".upper(), None)
        env |= more
        stdin, write = os.pipe()  # 不用文件：cmd 的标准输入是文件时，运行过别的程序以后 set /p 读不到内容
        os.write(write, answer)
        os.close(write)
        with open(stdin, "rb") as stdin:
            p = run_tree(["cmd", "/d", "/c", str(install / "install.bat")], 90, cwd=tmp_path, env=env, stdin=stdin,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, p.stdout.decode("utf-8", "replace")

    def calls() -> list[str]:
        log = home / "calls.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return SimpleNamespace(home=home, install=install, modules=modules, plan=plan, program=program, run=run, calls=calls,
                           python=install / ".venv" / "Scripts" / "python.exe")


def said(out: str, why: str, texts: Path = TEXTS) -> bool:
    """窗口里最后有 templates/install/<why>.txt 的全部内容。"""
    return (texts / f"{why}.txt").read_text(encoding="utf-8").strip() in out.replace("\r\n", "\n")


def snapshot(folder: Path) -> dict:
    return {str(p.relative_to(folder)): (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.rglob("*") if p.is_file()}


@windows
def test_fresh_install_runs_every_step_and_does_not_start_the_board(pc):
    code, out = pc.run()
    assert code == 0 and said(out, "done"), out
    assert pc.calls() == [*FRESH, PIP, DOCTOR]  # 依赖不带 [dev]
    assert pc.python.is_file() and not (pc.install / "started").exists()


@windows
@pytest.mark.parametrize("answer, started", [(b"y\r\n", True), (b"Yes\r\n", True), (b"\r\n", False), (b"n\r\n", False)])
def test_board_starts_only_when_asked(pc, answer, started):
    code, out = pc.run(answer)
    assert code == 0 and said(out, "done") and (pc.install / "started").exists() is started, out


@windows
@pytest.mark.parametrize("why, change, calls", [
    ("git", lambda pc: (pc.home / "git.cmd").unlink(), []),
    ("git", lambda pc: pc.plan.update(git=1), FRESH[:1]),
    ("python", lambda pc: [(pc.home / f"{name}.cmd").unlink() for name in ("py", "python")], FRESH[:1]),
    ("python-old", lambda pc: pc.plan.update(py=[3, 11, 9], python=[3, 10, 2]), [*FRESH[:2], "python -c", "python --version"]),
    ("venv", lambda pc: pc.plan.update(venv=1), FRESH),
    ("pip", lambda pc: pc.plan.update(pip=1), [*FRESH, PIP]),
    ("doctor", lambda pc: pc.plan.update(doctor=1), [*FRESH, PIP, DOCTOR]),
], ids=["no-git", "broken-git", "no-python", "old-python", "venv", "pip", "doctor"])
def test_failed_step_stops_with_reason(pc, why, change, calls):
    """每一步失败都停在那里，写明原因和办法，后面的步骤不运行，也不启动看板。"""
    change(pc)
    code, out = pc.run(b"y\r\n")
    assert code == 1 and said(out, why), out
    assert pc.calls() == calls and not (pc.install / "started").exists()
    assert not said(out, "done") and (why != "python-old" or "3.10.2" in out)


@windows
def test_falls_back_to_python_when_py_is_missing_or_old(pc):
    pc.plan["py"] = [3, 11, 9]
    assert pc.run()[0] == 0 and pc.calls()[-3:] == ["python -m venv .venv", PIP, DOCTOR]
    shutil.rmtree(pc.install / ".venv")
    (pc.home / "py.cmd").unlink()
    assert pc.run()[0] == 0 and pc.calls()[1:4] == ["python -c", "python --version", "python -m venv .venv"]


@windows
def test_programs_in_the_current_directory_are_not_used(pc, tmp_path):
    for name in ("git", "py", "python"):
        (pc.home / f"{name}.cmd").unlink()
        for folder in (pc.install, tmp_path):
            pc.program(name, folder)
    code, out = pc.run()
    assert code == 1 and said(out, "git") and pc.calls() == [], out


@windows
@pytest.mark.parametrize("failed", [None, "pip", "doctor"])
def test_running_again_keeps_the_installation_working(pc, failed):
    """已经装好时再运行：.venv 里原来的文件一个都不变，照样能用，也不再去找电脑上的 Python。第二次中途失败也一样。"""
    assert pc.run()[0] == 0
    (pc.install / ".venv" / "Lib" / "site-packages" / "mine.py").write_text("VALUE = 145\n", encoding="utf-8")
    before = snapshot(pc.install / ".venv")
    for name in ("py", "python"):
        (pc.home / f"{name}.cmd").unlink()
    if failed:
        pc.plan[failed] = 1
    code, out = pc.run()
    assert code == (1 if failed else 0) and said(out, failed or "done"), out
    assert pc.calls() == ["git --version", PIP, DOCTOR][:2 if failed == "pip" else 3]
    assert snapshot(pc.install / ".venv") == before
    p = subprocess.run([str(pc.python), "-I", "-B", "-c", "import mine; print(mine.VALUE)"], capture_output=True, timeout=30)
    assert p.returncode == 0 and p.stdout.split() == [b"145"]


@windows
@pytest.mark.parametrize("breaks", ["program", "pip", "old"])
def test_broken_venv_is_reported_and_left_alone(pc, breaks):
    assert pc.run()[0] == 0
    if breaks == "program":  # 能启动，但不是能用的 Python
        shutil.copy(Path(os.environ["SYSTEMROOT"]) / "System32" / "where.exe", pc.python)
    elif breaks == "pip":  # 上次没有装完
        (pc.modules / "pip.py").unlink()
    else:
        (pc.modules / "sitecustomize.py").write_text(OLD_VENV, encoding="utf-8")
    before = snapshot(pc.install / ".venv")
    code, out = pc.run()
    assert code == 1 and said(out, "venv-broken") and pc.calls() == ["git --version"], out
    assert snapshot(pc.install / ".venv") == before


PREFERRED, CACHED, INSTALLED = "PreferredUILanguages", "MachinePreferredUILanguages", "InstallLanguage"


@windows
@pytest.mark.parametrize("chosen, registry, english", [
    ("en", {PREFERRED: "zh-CN"}, True), ("ZH", {PREFERRED: "en-US"}, False),  # NEXUS_LANG 优先
    ("", {PREFERRED: "zh-CN", INSTALLED: "0409"}, False), ("", {PREFERRED: r"en-US\0zh-CN", CACHED: "zh-CN", INSTALLED: "0804"}, True),
    ("fr", {CACHED: "zh-Hant-TW", INSTALLED: "0409"}, False), ("", {CACHED: "de-DE", INSTALLED: "0804"}, True),
    ("", {INSTALLED: "0804"}, False), ("", {INSTALLED: "0404"}, False), ("", {INSTALLED: "0409"}, True), ("", {}, True)])
def test_messages_follow_the_display_language(pc, chosen, registry, english):
    """T-152：Windows 的显示语言是中文时用中文，其他用英文。注册表用假的 reg 代替；环境检查和看板得到同样的选择。"""
    lines = [f'@if "%4"=="{name}" echo     {name}    REG_SZ    {value}\n' for name, value in registry.items()]
    (pc.home / "reg.cmd").write_text("@echo.\n@echo HKEY_CURRENT_USER\\Control Panel\\Desktop\n" + "".join(lines), encoding="ascii")
    (pc.install / "start-nexus.bat").write_bytes(b"@echo %NEXUS_LANG%> started\r\n")
    code, out = pc.run(b"y\r\n", NEXUS_LANG=chosen)
    assert code == 0 and said(out, "done", ENGLISH) is english and said(out, "done") is not english, out
    assert (pc.install / "started").read_text().strip().lower() == ("en" if english else "zh")
    pc.plan["pip"] = 1
    code, out = pc.run(NEXUS_LANG=chosen)
    assert code == 1 and said(out, "pip", ENGLISH if english else TEXTS), out


def test_script_is_ascii_and_every_message_exists():
    raw = BAT.read_bytes()
    assert raw.isascii() and raw.count(b"\n") == raw.count(b"\r\n")  # cmd 读别的编码可能出错
    text = raw.decode()
    used = set(re.findall(r'"WHY=([\w-]+)"', text)) | {"done"}
    assert used == {p.stem for p in TEXTS.iterdir()}
    assert used == {p.stem for p in ENGLISH.iterdir()} and all(p.read_bytes().isascii() for p in ENGLISH.iterdir())
    for path in (*TEXTS.iterdir(), *ENGLISH.iterdir()):
        message = path.read_bytes()
        assert not message.startswith(b"\xef\xbb\xbf") and message.decode("utf-8").endswith("\n")
    assert "[dev]" not in text and not re.search(r"winget|curl|powershell|runas|msiexec|ensurepip", text, re.I)  # 不下载安装程序，不要管理员权限
    for line in ('set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"', 'set "PYLAUNCHER_ALLOW_INSTALL="', 'set "PYLAUNCHER_ALWAYS_INSTALL="'):
        assert line in text  # py 找不到 Python 时不会自己去下载
