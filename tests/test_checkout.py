"""T-098：测试只测当前这份代码。可编辑安装指向主目录，在别的工作目录里运行测试时，测试进程和它启动的子进程都不能加载主目录的代码。"""

import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from .conftest import ROOT, run_tree

# 在复制出来的代码里运行的真实测试，覆盖各种启动 nexus 子进程的方式：
CHILDREN = [
    "tests/test_checkout.py::test_children_started_elsewhere_load_this_code",
    "tests/test_hook_guard.py::test_allow_when_not_reviewing",  # hook 1 次
    "tests/test_mcp_tools.py::test_full_flow_over_stdio",  # MCP 3 次
    "tests/test_chat.py::test_chat_cli_gets_nexus_chat_and_nexus_mcp_refuses_claim",  # 群聊的假 CLI 启动 MCP 2 次
    "tests/test_auto.py::test_real_mcp_tools_bind_identity_without_nexus_chat",  # 自动流转的假 CLI 启动 MCP 1 次：领取和提交在同一个会话里（T-137）
    "tests/test_attach.py::test_generated_mcp_servers_ignore_project_modules",  # 从项目目录启动 MCP 3 次
    "tests/test_attach.py::test_generated_hook_ignores_project_modules",  # 从项目目录启动 hook 1 次
    "tests/test_attach.py::test_generated_launcher_ignores_project_modules",  # 看板 1 次，只在 Windows 上运行
    "tests/test_hub.py::test_default_command_ignores_modules_in_working_directory",  # 看板 1 次
]
STARTED = {"nexus.hook_guard": 2, "nexus.mcp_server": 9, "nexus.web": 2 if os.name == "nt" else 1}
# 复制的 nexus/__init__.py 末尾加上这一段：每个加载它的进程记下自己是用 -m 启动的哪个模块
RECORD = """
import sys
from pathlib import Path
with open(Path(__file__).with_name("loaded.txt"), "a", encoding="utf-8") as f:
    f.write((sys.orig_argv[sys.orig_argv.index("-m") + 1] if "-m" in sys.orig_argv else "-") + "\\n")
"""


def run_pytest(root: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    """在 root 里另外运行一次 pytest。环境里去掉 PYTHONPATH 和外层 pytest 的变量，和人从命令行启动时一样。"""
    clean = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("PYTEST_")}
    return run_tree([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={root.parent / 'bt'}", *args], 240,
                    cwd=root, env={**clean, "PYTHONIOENCODING": "utf-8", **env}, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")


@pytest.mark.parametrize("flags", [[], ["-P"]])
def test_children_started_elsewhere_load_this_code(tmp_path, flags):
    code = "import nexus, nexus.db; print(ascii([nexus.__file__, nexus.db.__file__]))"
    p = subprocess.run([sys.executable, *flags, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == ascii([str(ROOT / "nexus" / name) for name in ("__init__.py", "db.py")])


def test_children_load_the_copy_when_tests_run_in_another_directory(tmp_path_factory):
    """把代码复制到别处（相当于任务的工作目录），在那里运行真实的测试：启动的每个 nexus 子进程加载的都是复制的那份。"""
    copy = tmp_path_factory.mktemp("co") / "T-091"  # 路径短一些：Windows 路径有长度限制
    skip = shutil.ignore_patterns("__pycache__", ".*")  # 各种缓存（.pytest_cache 里可能有读不了的目录）
    for name in ("nexus", "tests", "templates"):
        shutil.copytree(ROOT / name, copy / name, ignore=skip)
    shutil.copyfile(ROOT / "pyproject.toml", copy / "pyproject.toml")  # 不带 .claude/：接入工具不依赖它（T-124）
    with (copy / "nexus" / "__init__.py").open("a", encoding="utf-8") as f:
        f.write(RECORD)
    p = run_pytest(copy, *CHILDREN)
    assert p.returncode == 0, p.stdout[-6000:]
    loaded = Counter((copy / "nexus" / "loaded.txt").read_text(encoding="utf-8").split())
    assert {m: n for m, n in loaded.items() if m.startswith("nexus.")} == STARTED


@pytest.mark.parametrize("init", [True, False])  # False：别处的 nexus 目录没有 __init__.py
def test_conftest_stops_when_nexus_comes_from_elsewhere(tmp_path_factory, init):
    """导入的 nexus 在别处：一个测试都不运行，写明实际路径。退出码 4 不是测试失败，自动测试会暂停，不会退回返工。"""
    base = tmp_path_factory.mktemp("co")
    root, other = base / "T-091", base / "main"
    (root / "tests").mkdir(parents=True)
    for name in ("__init__.py", "conftest.py"):
        shutil.copyfile(ROOT / "tests" / name, root / "tests" / name)
    (root / "tests" / "test_x.py").write_text("def test_x():\n    open('ran.txt', 'w').close()\n", encoding="utf-8")
    (other / "nexus").mkdir(parents=True)
    if init:
        (other / "nexus" / "__init__.py").write_text("", encoding="utf-8")
    p = run_pytest(root, PYTHONPATH=str(other))
    assert p.returncode == 4 and not (root / "ran.txt").exists(), p.stdout
    assert "导入的 nexus 不是当前这份代码" in p.stdout
    if init:  # 没有 __init__.py 时，装了可编辑安装就会找到那一份，路径随环境而定
        assert str((other / "nexus" / "__init__.py").resolve()) in p.stdout
    assert str(root.resolve() / "nexus" / "__init__.py") in p.stdout
