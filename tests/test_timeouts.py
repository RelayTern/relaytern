"""T-129：测试卡住时能看出是哪一个；测试里的等待都有上限（conftest.py 的 together、first_line、run_tree）。"""

import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib

import pytest

from .conftest import ROOT, commit_all, first_line, run_tree, together
from .test_auto import fake_clis, make, project, status, to_review  # noqa: F401
from .test_checks import REVIEW, TEST, enable_tests, paused, real_test_process, result  # noqa: F401

SILENT = [sys.executable, "-c", "import time; time.sleep(60)"]
# 上限临时设成 2 秒。卡住的测试 5 秒后自己结束，不用等整个运行超时；另一个进程里的晚 1 秒开始，两段输出不会混在一起
STUCK = "import time\n\n\ndef test_stuck_one():\n    time.sleep(5)  # 停在第 5 行\n"
LATER = "import time\n\n\ndef test_quick():\n    time.sleep(1)\n\n\ndef test_stuck_two():\n    time.sleep(5)  # 停在第 9 行\n"


def test_stuck_tests_are_named_in_full_test_log(make, project, dbp):  # noqa: F811
    """用这份 pyproject.toml 和 -n 2 真的运行一次：两个测试进程里卡住的测试，名字和停住的位置都在 Nexus 全量测试日志的标准错误里。"""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["pytest"]["ini_options"]["faulthandler_timeout"] == 300
    command = [sys.executable, "-m", "pytest", "-q", "-n", "2", "--dist", "loadfile", "-o", "faulthandler_timeout=2"]
    enable_tests(project, command=command, timeout=240)  # 平时约 10 秒，偶尔慢得多（整条测试见过 46 秒），默认的 60 秒余量不够；比 300 小，真卡住时先在这里失败
    shutil.copyfile(ROOT / "pyproject.toml", project / "pyproject.toml")
    (project / "tests").mkdir()
    (project / "tests" / "test_one.py").write_text(STUCK, encoding="utf-8")
    (project / "tests" / "test_two.py").write_text(LATER, encoding="utf-8")
    commit_all(project, "tests")
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "approve", paused(auto)
    r, text = result(auto), auto.read_log("T-001", "1-tests.log")
    assert (r["code"], r["passed"]) == (0, 3), f"{r['reason']}，用时 {r['seconds']} 秒，日志末尾：\n{text[-3000:]}"  # 只写出位置，不影响测试结果
    stderr = text.split("----- stderr\n")[1]
    assert stderr.count("Timeout (0:00:02)!") == 2, stderr
    for file, line, name in (("test_one.py", 5, "test_stuck_one"), ("test_two.py", 9, "test_stuck_two")):
        assert re.search(rf'{re.escape(file)}", line {line} in {name}\b', stderr), stderr
    assert "test_quick" not in stderr


def test_together_returns_in_order_raises_and_gives_up():
    assert together(lambda: time.sleep(0.2) or 1, lambda: 2) == [1, 2]
    with pytest.raises(ZeroDivisionError):
        together(lambda: 1, lambda: 1 / 0)
    release, started = threading.Event(), time.monotonic()
    with pytest.raises(AssertionError, match=r"0.5 秒内没有全部结束，只完成了第 \[0\] 个"):
        together(lambda: 1, lambda: release.wait(30), timeout=0.5)
    release.set()
    assert time.monotonic() - started < 10


def test_first_line_ends_a_silent_process():
    p = subprocess.Popen(SILENT, stdout=subprocess.PIPE)
    try:
        with pytest.raises(AssertionError, match="1 秒内没有输出一行"):
            first_line(p, 1)
        assert p.wait(10) != 0
    finally:
        p.kill()
        p.communicate(timeout=10)


@pytest.mark.host  # 靠 taskkill 结束进程树，它和 tasklist 一样在沙箱里总是报错，孙进程没有结束，只是等到时间而误通过
def test_run_tree_times_out_even_if_a_grandchild_holds_the_pipe():
    """孙进程继承了输出管道、60 秒后才退出：到时间连它一起结束，不等它。"""
    code = f"import subprocess; subprocess.run({SILENT!r})"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_tree([sys.executable, "-c", code], 2, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert time.monotonic() - started < 30
    done = run_tree([sys.executable, "-c", "print('ok')"], 30, stdout=subprocess.PIPE, encoding="utf-8")
    assert (done.returncode, done.stdout.strip()) == (0, "ok")
